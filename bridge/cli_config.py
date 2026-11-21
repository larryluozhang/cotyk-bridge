"""CLI 配置图形化（联邦 P1）：codex config.toml 的 GET 脱敏 / PATCH 白名单 / 密钥独立端点。

设计铁律（Owner 定案，勿重开）：
- 不做整文件 PUT——GET 脱敏后返回的字段不可原样写回；
- PATCH 只接受纯行为字段白名单（model/sandbox/approval 策略类），
  任何含 key/token/secret 的路径一律拒绝；
- 密钥走独立端点（api_misc 路由层），只回 {configured:true}，永不回读明文；
- 写后 busy 会话不杀，运行时缓存标 restart_pending 等空闲生效。
"""
from __future__ import annotations

import re
import threading
import time
from .toml_compat import tomllib  # py<3.11 兼容
from pathlib import Path

try:
    import tomli_w
except ImportError:  # py<3.11 环境缺 tomli_w：PATCH 序列化不可用，读取/GET 不受影响
    tomli_w = None

from .config import DATA_DIR, ensure_dirs

# 测试可注入：指向临时 config.toml
CODEX_CONFIG_PATH = Path.home() / ".codex" / "config.toml"

# PATCH 白名单：纯行为字段（顶层键）。嵌套路径一律拒绝，避免误开敏感面。
PATCH_WHITELIST = {
    "model": str,
    "model_provider": str,
    "sandbox_mode": str,
    "approval_policy": str,
    "model_context_window": int,
}

_SECRET_MARKERS = ("key", "token", "secret", "password")
# 形似 api key 的值（sk- 开头或长无空格随机串）也掩码
_KEY_VALUE_RE = re.compile(r"^(sk-[A-Za-z0-9_-]{8,}|[A-Za-z0-9_-]{32,})$")

# 密钥持久化文件（0600）：key=value 行，launcher/进程启动时注入
SECRETS_FILE = DATA_DIR / "secrets.env"

_env_lock = threading.Lock()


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


def _load_config() -> dict:
    try:
        return tomllib.loads(CODEX_CONFIG_PATH.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def get_masked() -> dict:
    """解析 ~/.codex/config.toml 为字段树，敏感字段掩码。解析失败回空树不报错。"""
    return _mask_value("top", _load_config())


def _path_sensitive(path: str) -> bool:
    return any(m in path.lower() for m in _SECRET_MARKERS)


def patch(updates: dict) -> tuple[dict, str]:
    """白名单 PATCH：写前备份 data/config.codex.bak.<ts>，原子替换；
    序列化结果必须可被 tomllib 解析，否则不落盘（由路由层回 400）。

    返回 (脱敏后的新配置, 错误信息)。错误码约定由路由层映射：
    - "sensitive:..." / "not_allowed:..." → 403
    - "bad_type:..." → 400
    """
    if not updates:
        return {}, "empty_update"
    bad = [k for k in updates if k not in PATCH_WHITELIST]
    if bad:
        return {}, "not_allowed:" + ",".join(sorted(bad))
    sensitive = [k for k in updates if _path_sensitive(k)]
    if sensitive:
        return {}, "sensitive:" + ",".join(sorted(sensitive))
    for k, v in updates.items():
        if not isinstance(v, PATCH_WHITELIST[k]):
            return {}, f"bad_type:{k}"

    if tomli_w is None:
        return {}, "serialize_failed"
    current = _load_config()
    current.update(updates)
    serialized = tomli_w.dumps(current)
    try:
        tomllib.loads(serialized)
    except tomllib.TOMLDecodeError:
        return {}, "serialize_failed"

    ensure_dirs()
    backup = DATA_DIR / f"config.codex.bak.{int(time.time())}"
    if CODEX_CONFIG_PATH.exists():
        backup.write_text(CODEX_CONFIG_PATH.read_text())
    tmp = CODEX_CONFIG_PATH.with_suffix(".toml.tmp")
    tmp.write_text(serialized)
    tmp.replace(CODEX_CONFIG_PATH)  # 原子替换（同目录）
    return _mask_value("top", current), ""


def rollback_from_latest_backup() -> bool:
    """解析失败回滚：TOML 落盘前已校验，正常不会触发；兜底恢复最近备份。"""
    backups = sorted(DATA_DIR.glob("config.codex.bak.*"))
    if not backups:
        return False
    CODEX_CONFIG_PATH.write_text(backups[-1].read_text())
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
