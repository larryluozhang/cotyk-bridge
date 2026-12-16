"""CLI 配置读写（按后端分派，E2-B1）。

配置事实源不再硬编码 codex：路径由 `bridge/provider/` 的 provider 给出
（`config_path()` / `config_supported()`），本模块只负责读、掩码、白名单
PATCH、备份、原子写、写后可解析校验。

写安全面与既有 codex 语义完全一致，不做放宽：
- PATCH 只收顶层行为字段白名单，嵌套路径一律拒绝；
- 字段名含 key/token/secret/password 一律 sensitive（403）；
- 写前备份 data/config.<backend>.bak.<ts>，tmp + replace 原子替换；
- 序列化结果必须可被重新解析，否则不落盘（路由层回 400）。

各后端格式差异：
- codex / kimi：TOML。kimi 额外走「仅目标键的文本级定点替换」，保留用户
  手写段与注释；替换失败才回落整体序列化，并在结果里标 fallback_rewrite。
- claude：settings.json，只允许 PATCH env 下的 ANTHROPIC_MODEL /
  ANTHROPIC_BASE_URL，其余结构原样保留。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

try:
    import tomli_w
except ImportError:  # py<3.11 环境缺 tomli_w：PATCH 序列化不可用，读取/GET 不受影响
    tomli_w = None

from .config import CLAUDE_SETTINGS, DATA_DIR, ensure_dirs
from .toml_compat import tomllib

# 测试可注入：指向临时 config.toml（codex 后端沿用该名，保持既有测试不改）
CODEX_CONFIG_PATH = Path.home() / ".codex" / "config.toml"


def codex_config_path() -> Path:
    """codex CLI 配置文件定位：CODEX_HOME 优先，缺省 ~/.codex。

    146 的 codex 桥 systemd 设 CODEX_HOME=/mnt/存储/codex/home，cred_sync
    此前硬编码 ~/.codex/config.toml 写到错误位置（2026-12-16 实证）。
    测试仍可 monkeypatch 模块级 CODEX_CONFIG_PATH 覆盖（callers 用本函数）。"""
    override = os.environ.get("CODEX_HOME", "").strip()
    if override:
        return Path(override).expanduser() / "config.toml"
    return CODEX_CONFIG_PATH

# PATCH 白名单：纯行为字段（顶层键）。嵌套路径一律拒绝，避免误开敏感面。
PATCH_WHITELIST = {
    "model": str,
    "model_provider": str,
    "sandbox_mode": str,
    "approval_policy": str,
    "model_context_window": int,
}

# 按后端裁剪：sandbox_mode / approval_policy 是 codex 专有项，其它后端
# 出现即 403 not_allowed（防客户端把 codex 字段误写到别的后端）。
_CODEX_ONLY_FIELDS = {"sandbox_mode", "approval_policy"}
_KIMI_WHITELIST = {k: v for k, v in PATCH_WHITELIST.items()
                   if k not in _CODEX_ONLY_FIELDS}
# claude 的 settings.json：CLI 只认这两个 env 键（密钥走独立端点）
_CLAUDE_ENV_KEYS = {
    "model": "ANTHROPIC_MODEL",
    "model_provider": "ANTHROPIC_BASE_URL",
}

_SECRET_MARKERS = ("key", "token", "secret", "password")
# 形似 api key 的值（sk- 开头或长无空格随机串）也掩码
_KEY_VALUE_RE = re.compile(r"^(sk-[A-Za-z0-9_-]{8,}|[A-Za-z0-9_-]{32,})$")

# 密钥持久化文件（0600）：key=value 行，launcher/进程启动时注入
SECRETS_FILE = DATA_DIR / "secrets.env"

_env_lock = threading.Lock()


# ---------- 后端解析 ----------

def resolve_backend(backend: str | None, backend_name: str | None) -> tuple[str, str]:
    """归一 `backend` / `backend_name` 两个别名。

    返回 (后端名, 错误信息)。两者都给且不一致 → 错误（绝不静默取其一）。
    """
    b = (backend or "").strip().lower()
    bn = (backend_name or "").strip().lower()
    if b and bn and b != bn:
        return "", (f"conflicting backend params: backend={b} "
                    f"backend_name={bn}")
    if b or bn:
        return (b or bn), ""
    # 未指定后端 = 跟随本桥实际后端。此前默认 codex，146:claude 桥不带参数
    # 请求会拿到 codex 字段树（跨后端串台）；现在默认即本桥自己那条。
    from .backend import BACKEND
    return BACKEND, ""


def _provider_for(backend_name: str):
    """取 provider 实例；未知后端返回 None（调用方明确报错，不回落 codex）。"""
    # 显式导入三个 provider 模块以触发 register（backend.py 只在 provider_cls()
    # 内导入，直接 import backend 不会完成注册）
    from .provider import claude as _pcl  # noqa: F401  注册 'claude'
    from .provider import codex as _pcx  # noqa: F401  注册 'codex'
    from .provider import kimi as _pkm  # noqa: F401  注册 'kimi'
    from .provider import base as provider_base
    name = (backend_name or "").strip().lower()
    try:
        cls = provider_base.get(name)
    except KeyError:
        return None
    if not getattr(cls.capabilities, "cli_config", False):
        return None
    return cls()

def _registry_names() -> set[str]:
    """注册表里已知的后端名（导入 provider 模块触发注册）。"""
    from .provider import claude as _pcl  # noqa: F401
    from .provider import codex as _pcx  # noqa: F401
    from .provider import kimi as _pkm  # noqa: F401
    from .provider import base as provider_base
    return set(provider_base.all())


def _backend_whitelist(backend_name: str) -> dict:
    """按后端裁剪可写字段：codex 全量；kimi/claude 去掉 codex 专有项。"""
    if backend_name == "claude":
        # 只有 ANTHROPIC_* 两个模型键，且都必须是字符串
        return {k: str for k in _CLAUDE_ENV_KEYS}
    if backend_name == "kimi":
        return _KIMI_WHITELIST
    return PATCH_WHITELIST


def config_path_for(backend_name: str) -> Path | None:
    """该后端的配置文件路径（provider 给出）；未知/不支持后端返回 None。"""
    p = _provider_for(backend_name)
    return Path(p.config_path()) if p is not None else None


def supported(backend_name: str) -> bool:
    p = _provider_for(backend_name)
    return bool(p is not None and p.config_supported())


# ---------- 掩码 ----------

def _mask_value(key: str, value):
    """递归掩码：字段名含敏感标记、或形似 api key 的字符串值只回掩码。"""
    if isinstance(value, dict):
        return {k: _mask_value(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_value(key, v) for v in value]
    if not isinstance(value, str) or not value:
        return value
    if any(m in key.lower() for m in _SECRET_MARKERS) or _KEY_VALUE_RE.match(value):
        if len(value) <= 4:
            return "*" * len(value)
        return value[:2] + "*" * (len(value) - 4) + value[-2:]
    return value


def _path_sensitive(path: str) -> bool:
    return any(m in path.lower() for m in _SECRET_MARKERS)


# ---------- 读 ----------

def _load_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text()) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _load_config(backend_name: str = "codex") -> dict:
    path = config_path_for(backend_name)
    if path is None:
        return {}
    if backend_name == "claude":
        return _load_json(path)
    return _load_toml(path)


def _project(backend_name: str, tree: dict) -> dict:
    """把原始配置投影成该后端的可见字段（claude 只暴露 env 里两个模型键）。"""
    if backend_name != "claude":
        return tree
    env = tree.get("env") or {}
    view = {}
    for field, env_key in _CLAUDE_ENV_KEYS.items():
        if env.get(env_key):
            view[field] = env[env_key]
    return view


def get_masked(backend_name: str = "codex") -> dict:
    """该后端配置字段树（脱敏）。解析失败回空树不报错。"""
    return _mask_value("top", _project(backend_name,
                                      _load_config(backend_name)))


# ---------- TOML 定点替换（保留注释与手写段） ----------

def _toml_scalar(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _has_comments(raw: str) -> bool:
    """文件里是否有注释行（只有这时才值得冒定点替换的风险）。"""
    return any(line.lstrip().startswith("#") for line in raw.splitlines())


def _patch_toml_text(raw: str, updates: dict) -> str | None:
    """只替换顶层目标键，其余文本原样保留。返回 None 表示无法安全定点替换。

    限定为顶层标量键（本模块白名单全部是顶层标量）：命中的行必须位于
    第一个 `[table]` 之前，否则说明该键属于某个表，交回整体序列化。
    """
    lines = raw.splitlines(keepends=True)
    first_table = len(lines)
    for i, line in enumerate(lines):
        if line.lstrip().startswith("["):
            first_table = i
            break

    for key, value in updates.items():
        pat = re.compile(rf"^(\s*){re.escape(key)}\s*=")
        hit = None
        for i in range(first_table):
            if pat.match(lines[i]):
                hit = i
                break
        new_line = f"{key} = {_toml_scalar(value)}\n"
        if hit is None:
            # 顶层没有该键：类型混排时插在末尾可能落进某个表，交回整体序列化
            return None
        lines[hit] = new_line
    return "".join(lines)


# ---------- 写 ----------

def _backup(path: Path, backend_name: str) -> None:
    ensure_dirs()
    if path.exists():
        (DATA_DIR / f"config.{backend_name}.bak.{int(time.time())}"
         ).write_text(path.read_text())


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)  # 原子替换（同目录）


def patch(updates: dict, backend_name: str = "codex") -> tuple[dict, str]:
    """白名单 PATCH 当前后端配置。

    返回 (脱敏后的新配置, 错误信息)。错误码约定由路由层映射：
    - "sensitive:..." / "not_allowed:..." → 403
    - "bad_type:..." → 400
    响应附 `fallback_rewrite: true` 表示定点替换失败、已整体重写（注释可能丢失）。
    """
    from .provider import base as provider_base
    if backend_name not in _registry_names():
        return {}, "not_allowed:unknown_backend"
    if not supported(backend_name):
        return {}, "not_allowed:config_unsupported"
    if not updates:
        return {}, "empty_update"

    whitelist = _backend_whitelist(backend_name)
    bad = [k for k in updates if k not in whitelist]
    if bad:
        return {}, "not_allowed:" + ",".join(sorted(bad))
    sensitive = [k for k in updates if _path_sensitive(k)]
    if sensitive:
        return {}, "sensitive:" + ",".join(sorted(sensitive))
    for k, v in updates.items():
        if not isinstance(v, whitelist[k]):
            return {}, f"bad_type:{k}"

    path = config_path_for(backend_name)
    if path is None:
        return {}, "not_allowed:config_unsupported"
    if backend_name == "claude":
        return _patch_claude(path, updates)
    return _patch_toml(path, updates, backend_name)


def _patch_toml(path: Path, updates: dict, backend_name: str) -> tuple[dict, str]:
    if tomli_w is None:
        return {}, "serialize_failed"
    raw = ""
    try:
        raw = path.read_text()
    except OSError:
        raw = ""

    current = _load_toml(path)
    current.update(updates)

    text = None
    # 有注释才值得定点替换（目的就是保住用户手写注释/分段）；无注释时沿用
    # 既有整体序列化路径——语义与旧版逐字节一致，也保住"序列化坏则不落盘"。
    if _has_comments(raw):
        text = _patch_toml_text(raw, updates)
    fallback = text is None
    if fallback:
        text = tomli_w.dumps(current)
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}, "serialize_failed"
    if any(parsed.get(k) != v for k, v in updates.items()):
        return {}, "serialize_failed"

    _backup(path, backend_name)
    _atomic_write(path, text)
    result = _mask_value("top", parsed)
    if fallback:
        result["fallback_rewrite"] = True
    return result, ""


def _patch_claude(path: Path, updates: dict) -> tuple[dict, str]:
    data = _load_json(path)
    env = dict(data.get("env") or {})
    for field, value in updates.items():
        env[_CLAUDE_ENV_KEYS[field]] = value
    data["env"] = env
    text = json.dumps(data, ensure_ascii=False, indent=1)
    try:
        json.loads(text)
    except json.JSONDecodeError:
        return {}, "serialize_failed"

    _backup(path, "claude")
    _atomic_write(path, text)
    return _mask_value("top", _project("claude", data)), ""


def rollback_from_latest_backup(backend_name: str = "codex") -> bool:
    """解析失败回滚：正常不触发；兜底恢复最近备份。"""
    backups = sorted(DATA_DIR.glob(f"config.{backend_name}.bak.*"))
    if not backups:
        return False
    path = config_path_for(backend_name)
    if path is None:
        return False
    path.write_text(backups[-1].read_text())
    return True


def set_secret(key: str, value: str) -> None:
    """写密钥到 data/secrets.env（0600）+ 当前进程 env（codex 子进程继承）。
    永不回读明文；路由层只回 {configured:true}。"""
    if not re.match(r"^[A-Z][A-Z0-9_]*$", key):
        raise ValueError("invalid secret key name")
    with _env_lock:
        lines = []
        if SECRETS_FILE.exists():
            for line in SECRETS_FILE.read_text().splitlines():
                if line and not line.startswith(f"{key}="):
                    lines.append(line)
        lines.append(f"{key}={value}")
        SECRETS_FILE.write_text("\n".join(lines) + "\n")
        SECRETS_FILE.chmod(0o600)
    import os
    os.environ[key] = value


def load_secrets_env() -> int:
    """把 data/secrets.env（0600）载回当前进程 env，返回载入条数。

    Fix 5：桥重启后 secrets.env 里 codex/claude 凭证 key 需重新落回进程环境，
    否则子进程 spawn（走 spawn_cli_env，scrub 后再回注 secrets.env 内容）拿不到
    桥管理的凭证 token。startup 与首次 spawn 前调用（幂等）。"""
    import os
    if not SECRETS_FILE.exists():
        return 0
    count = 0
    try:
        for line in SECRETS_FILE.read_text().splitlines():
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if key and value and not os.environ.get(key):
                os.environ[key] = value
                count += 1
    except OSError:
        return count
    return count
