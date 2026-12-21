"""凭证控制面 B 期 · 桥侧（2026-12-04 owner 立项）：账本授权凭证 → CLI 配置落地。

依赖 ledger-cred-store 的 GET /api/v1/bridges/{route}/llm-credentials
（桥短期 capability token + scope cred.read；bridge_ledger_token.ledger_headers
 持 token，本模块只发请求不碰凭证内容）。

sync_once()：拉取 → 与本地已应用集合比对（cred_id → digest(cred_id+
updated_at+落地参数)）→ 幂等应用：

- codex：$CODEX_HOME/config.toml（cli_config.CODEX_CONFIG_PATH，本就是桥
  专用）的 [model_providers.<provider_key>]（base_url/env_key/wire_api，
  extra 键值可覆盖）+ token 写 data/secrets.env（复用 cli_config.set_secret，
  0600）。只增量合并本桥授到的 cred，用户已有其他 provider 与顶层字段
  一律原样保留。
- kimi：只写桥自有 share config.toml（kimi_sdk_config 生成的那份）的
  [providers.X] 与 [models."X/<model>"]；绝不写用户 ~/.kimi-code 原件。
- claude：CLI 只认一份全局 settings，故不改用户 ~/.claude/settings.json，
  只把 base_url/token 收进 cli_env_overrides()，spawn 点叠加（配置值优先
  于父进程）；多 claude 凭证按首个 enabled 生效并在日志明示（CLI 限制）。

失败只告警不崩（沿用 model_pool_cache 的日志限流）；变更后 busy 会话不杀，
标 restart_pending 等空闲生效。token 永不落日志/审计/状态文件。

后台线程由 main.startup 调 start_background()（沿用 model_pool_cache 模式）：
启动即 sync，之后每 SYNC_INTERVAL 秒一次。

spawn 注入（合同第 3 条，T3 mergeProviderInstanceEnvironment 思路）：
spawn_cli_env() = scrub_credentials_env() + cli_env_overrides()，配置值优先于
父进程；scrub 之后按 CLI_KEY_ALLOWLIST 从**当前进程 os.environ** 重取 CLI 自身
依赖的 key，~/.zshrc 兜底保留。

Rev2 边界（owner 2026-12-05，本单合同 allowed_paths 不含 ledger_token.py /
codex_rpc.py / claude_proc.py）：ledger_token.scrub_credentials_env() 按名字
模糊剔除 *API_KEY*，2026-12-04 146 实证连 codex 自身依赖的
FREELLMAPI_API_KEY 一起剔掉（key 只在 systemd unit 环境、不在 ~/.zshrc），
codex 子进程报 "Missing environment variable: FREELLMAPI_API_KEY"。本模块提供
cli_key_allowlist() / reinject_cli_keys() 作为收敛点：桥自身 spawn 点一律走
spawn_cli_env()，回注名单集中在这里一处；ledger_token 侧的彻底根治需在该文件
获授权后跟进（见交付报告"越界残留"一节）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import tomli_w
except ImportError:  # py<3.11 环境缺 tomli_w：序列化不可用，读取不受影响
    tomli_w = None

from . import audit
from . import cli_config
from .config import DATA_DIR, ensure_dirs
from .toml_compat import tomllib

_log = logging.getLogger("uvicorn")

SYNC_INTERVAL = 300.0   # 定期刷新（凭证变更自动生效）
FETCH_TIMEOUT = 10.0

APPLIED_FILE = DATA_DIR / "cred_applied.json"

# 已应用摘要：cred_id -> digest(cred_id + updated_at + 落地参数)。
# digest 未变 = 跳过（幂等）；状态文件只存 cred_id/digest，绝不存 token。
_APPLIED: dict[str, str] = {}
_APPLIED_LOCK = threading.Lock()

# claude spawn env 注入（ANTHROPIC_BASE_URL/ANTHROPIC_API_KEY 等）；
# spawn 点读取叠加（配置值优先于父进程），空 dict = 不注入。
_CLAUDE_ENV: dict[str, str] = {}

_THREAD: threading.Thread | None = None
_THREAD_LOCK = threading.Lock()
_STOP = threading.Event()

# 拉取失败日志限流：前几次逐条打，之后每小时至多一条（沿用 model_pool_cache）
_FAILURES = 0
_LAST_FAIL_LOG = 0.0
FAIL_LOG_FIRST = 3
FAIL_LOG_INTERVAL = 3600.0

# 账本明文键 auth_token（GET /bridges/{route}/llm-credentials 的 items 键），
# 历史/测试形状兼容 token。统一经 _cred_token() 取，绝不散落直接读键。
def _cred_token(cred: dict) -> str:
    return str(cred.get("auth_token") or cred.get("token") or "")


def _cred_env_key(cred: dict) -> str:
    """确定性 env_key：账本不下发 env_key（2026-12-16 实证）时按
    cred_id 生成 `CRED_<BACKEND大写>_<cred_id 去非字母数字前8位大写>_API_KEY`。
    账本显式给了就用原文；否则生成（幂等：同 cred_id 恒同 key）。"""
    env_key = cred.get("env_key") or ""
    if env_key:
        return str(env_key)
    backend = str(cred.get("backend") or "CRED").upper()
    cred_id = str(cred.get("cred_id") or "")
    core = re.sub(r"[^A-Za-z0-9]", "", cred_id)[:8].upper()
    return f"CRED_{backend}_{core}_API_KEY"


# ---------- Rev2：CLI 自身 key 回注（146 实证必修） ----------
# scrub 按名字剔除 TOKEN/SECRET/API_KEY 类（桥凭证不出桥），但 codex/claude
# 子进程还需要 CLI 自身的 provider key。Linux/systemd 主机上这些 key 只在
# unit 环境里、不在 ~/.zshrc，2026-12-04 146 因此两个任务全灭。回注来源
# 优先当前进程 os.environ，其次 ~/.zshrc 兜底；两者都无则不注入（不崩桥，
# 由 CLI 自己报错），并限流告警一次。

CLI_KEY_ALLOWLIST = ("FREELLMAPI_API_KEY", "ANTHROPIC_API_KEY",
                     "OPENAI_API_KEY", "GOOGLE_AI_API_KEY",
                     "ZCODE_CREDENTIAL_SECRET")
SHELL_RC_PATH = "~/.zshrc"
_MISSING_KEY_LOG_INTERVAL = 3600.0
_last_missing_key_log = 0.0


def cli_key_allowlist() -> tuple[str, ...]:
    """CLI 自身依赖的 key 名单（集中一处，spawn 点与测试共用）。"""
    return CLI_KEY_ALLOWLIST


def shell_rc_export(name: str, path: str = "") -> str:
    """从 shell rc 的 `export NAME=value` 行取值；读不到返回空串。"""
    rc = path or os.environ.get("CRED_SYNC_SHELL_RC_PATH", "") or SHELL_RC_PATH
    try:
        with open(os.path.expanduser(rc), encoding="utf-8",
                  errors="replace") as handle:
            for line in handle:
                match = re.match(rf"^export\s+{re.escape(name)}=(.+)$",
                                 line.strip())
                if match:
                    return (match.group(1).strip().strip('"').strip("'"))
    except OSError:
        pass
    return ""


def reinject_cli_keys(env: dict, base: dict | None = None,
                      rc_path: str = "") -> dict:
    """就地按 CLI_KEY_ALLOWLIST 回注 CLI 自身 key，返回同一 dict。

    base 为进程环境来源（缺省 os.environ）；env 已有的值不覆盖
    （codex_env 的 secrets.env 注入 / claude_proc 的 config 值优先）。"""
    global _last_missing_key_log
    source = dict(os.environ if base is None else base)
    missing = []
    for name in CLI_KEY_ALLOWLIST:
        if env.get(name):
            continue
        value = source.get(name) or shell_rc_export(name, rc_path)
        if value:
            env[name] = value
        else:
            missing.append(name)
    if missing:
        now = time.time()
        if now - _last_missing_key_log >= _MISSING_KEY_LOG_INTERVAL:
            _last_missing_key_log = now
            _log.warning("cred sync: CLI 凭证 key 缺失（进程环境与 shell rc "
                         "均无）: %s", ", ".join(missing))
    return env


def spawn_cli_env(base: dict | None = None, rc_path: str = "") -> dict:
    """桥 spawn CLI 的统一环境：scrub 桥凭证 → 回注 CLI key → 回注
    secrets.env（桥管理的凭证 token，codex 按 provider env_key 读）
    → 叠加凭证覆盖。顺序即优先级：凭证配置值 > secrets.env/进程环境 >
    shell rc 兜底。"""
    from .ledger_token import scrub_credentials_env
    env = scrub_credentials_env(base)
    reinject_cli_keys(env, base=base, rc_path=rc_path)
    # secrets.env 里桥管理的凭证 key（CRED_*/POOL* 等）在 scrub 时被剔除，
    # 这里回注，保证重启后 codex/claude 凭证仍在子进程环境可用。
    _reinject_secrets(env, base=base)
    env.update(cli_env_overrides())
    return env


def _reinject_secrets(env: dict, base: dict | None = None) -> dict:
    """回注 data/secrets.env 里桥管理的凭证 key（scrub 已剔除）。"""
    try:
        lines = cli_config.SECRETS_FILE.read_text().splitlines()
    except OSError:
        return env
    for line in lines:
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key and value and not env.get(key):
            env[key] = value
    return env


# ---------- 拉取 ----------

def ledger_url() -> str:
    """账本基址：env 优先（部署面真源），缺省回落 ledger_token 管理器。"""
    base = os.environ.get("COTYK_LEDGER_URL", "").strip()
    if base:
        return base
    from . import ledger_token
    return ledger_token.ledger_url()


def bridge_route() -> str:
    """桥在账本 bridge_registry 的路由名：env 优先，回落 bridge_id 文件。"""
    route = os.environ.get("COTYK_LEDGER_BRIDGE_ROUTE", "").strip()
    if route:
        return route
    try:
        from .config import BRIDGE_ID_FILE
        return BRIDGE_ID_FILE.read_text().strip()
    except OSError:
        return ""


def _ledger_headers() -> dict:
    """Authorization 头：有账本配置就用 ledger_token（短期 capability
    token，scope cred.read）；不可用时回空（账本侧 401，本模块只告警）。

    凭证形态：ledger_token 的 bootstrap 回落读 config.json 的
    ledger_bootstrap_token（管理台登记的桥凭证原文）。"""
    try:
        from . import ledger_token
        headers = dict(ledger_token.ledger_headers())
        if headers.get("Authorization"):
            return headers
    except Exception:
        pass
    bootstrap = os.environ.get("COTYK_LEDGER_BOOTSTRAP_TOKEN", "").strip()
    if not bootstrap:
        try:
            from .runtime_config import _load_unlocked
            bootstrap = str(_load_unlocked().get(
                "ledger_bootstrap_token") or "").strip()
        except Exception:
            bootstrap = ""
    return {"Authorization": f"Bearer {bootstrap}"} if bootstrap else {}


def _fetch_url(route: str) -> str:
    return (ledger_url().rstrip("/") + "/api/v1/bridges/"
            + urllib.parse.quote(route, safe="") + "/llm-credentials")


def _fetch_credentials(timeout: float = FETCH_TIMEOUT) -> list[dict] | None:
    """拉本桥授权凭证；失败/未配置返回 None（上层沿用旧配置，不抛不崩）。"""
    base = ledger_url()
    route = bridge_route()
    if not base or not route:
        _log.warning("cred sync: 账本地址或桥 route 未配置，跳过")
        return None
    url = _fetch_url(route)
    try:
        req = urllib.request.Request(url, headers=_ledger_headers())
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except (urllib.error.HTTPError, urllib.error.URLError, OSError,
            TypeError, ValueError) as exc:
        # 只记异常类型：HTTPError 文本可能带响应体（token 绝不进日志）
        _note_failure(f"拉取失败（沿用旧配置）: {type(exc).__name__}")
        return None
    try:
        # 账本端点直接回 {"items": [...], "count": N}（无 envelope 包裹，
        # 见 ledger/llm_credentials_api.py:312）；旧版/代理可能包一层 data。
        body = data.get("data") if isinstance(data, dict) and "data" in data else data
        body = body or {}
    except AttributeError:
        _note_failure("llm-credentials 响应非法（沿用旧配置）")
        return None
    # 账本 GET /bridges/{route}/llm-credentials 实际返回 {"items": [...],
    # "count": N}（ledger/llm_credentials_api.py:312），本模块此前只读
    # "credentials" → 每次同步都判"响应形状非法"、凭证从未落地（146 三桥
    # 启动日志实证）。两种形状都接：items（现行）优先，credentials 兼容旧版。
    creds = None
    if isinstance(body, dict):
        for key in ("items", "credentials"):
            value = body.get(key)
            if isinstance(value, list):
                creds = value
                break
    if not isinstance(creds, list):
        _note_failure("llm-credentials 响应形状非法（沿用旧配置）")
        return None
    return [item for item in creds if isinstance(item, dict)]


# ---------- digest 与幂等状态 ----------

def _digest(cred: dict) -> str:
    """cred_id + updated_at + 落地参数 + token 指纹摘要。

    账本不下发 updated_at（2026-12-16 实证字段缺失=None），且环境变量形状
    的凭证轮换可能不更新 updated_at——只靠 updated_at 比对会漏掉轮换重落地。
    故把 token 的 sha256 摘要（绝不存原文，只存指纹）纳入摘要；token 变化
    （auth_token 轮换）必然触发重新落地。摘要与指纹都不进日志/审计。"""
    token = _cred_token(cred)
    token_fingerprint = hashlib.sha256(token.encode()).hexdigest() if token else ""
    payload = {
        "cred_id": cred.get("cred_id"),
        "updated_at": cred.get("updated_at"),
        "backend": cred.get("backend"),
        "base_url": cred.get("base_url"),
        "provider_key": cred.get("provider_key"),
        "env_key": _cred_env_key(cred),
        "wire_api": cred.get("wire_api"),
        "model": cred.get("model"),
        "enabled": cred.get("enabled"),
        "extra": cred.get("extra"),
        "token_sha": token_fingerprint,
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


def _load_applied() -> None:
    global _APPLIED
    try:
        data = json.loads(APPLIED_FILE.read_text())
        _APPLIED = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        _APPLIED = {}


def _save_applied() -> None:
    ensure_dirs()
    tmp = APPLIED_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(_APPLIED, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    os.replace(tmp, APPLIED_FILE)


# ---------- 落地：codex ----------

def _codex_provider_fields(cred: dict) -> dict:
    """[model_providers.<key>] 字段集；extra 键值可覆盖基础字段。"""
    fields = {
        "base_url": cred.get("base_url") or "",
        "env_key": cred.get("env_key") or "",
        "wire_api": cred.get("wire_api") or "responses",
    }
    extra = cred.get("extra")
    if isinstance(extra, dict):
        for key, value in extra.items():
            fields[str(key)] = value
    return fields


def _atomic_write(path: Path, text: str, backup_name: str) -> None:
    """先备份再原子替换（同目录 .tmp + os.replace）。"""
    ensure_dirs()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = DATA_DIR / backup_name
        backup.write_text(path.read_text())
        os.chmod(backup, 0o600)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _apply_codex(cred: dict) -> str:
    if tomli_w is None:
        raise RuntimeError("tomli-w 不可用，codex provider 无法安全序列化")
    path = cli_config.codex_config_path()
    try:
        current = tomllib.loads(path.read_text()) if path.exists() else {}
        if not isinstance(current, dict):
            current = {}
    except (OSError, tomllib.TOMLDecodeError):
        current = {}
    providers = current.get("model_providers")
    if not isinstance(providers, dict):
        providers = {}
    pkey = cred.get("provider_key") or f"pool-{cred.get('cred_id')}"
    # 只写本 cred 的 provider 表：用户其他 provider / 顶层字段原样保留
    token = _cred_token(cred)
    env_key = _cred_env_key(cred)
    fields = _codex_provider_fields(cred)
    fields["env_key"] = env_key
    providers[pkey] = fields
    current["model_providers"] = providers
    serialized = tomli_w.dumps(current)
    tomllib.loads(serialized)  # 序列化自校验：不可解析绝不落盘
    _atomic_write(path, serialized,
                  f"config.codex.cred-{cred.get('cred_id')}.bak")
    # token → data/secrets.env（0600，env_key 名即 codex 读的环境变量名）。
    # env_key 缺省确定性生成（CRED_<BACKEND>_<cred_id 前8>_API_KEY）。
    if token and env_key:
        # set_secret 同时写 data/secrets.env（0600）与当前进程 env，
        # codex 子进程按 provider 的 env_key 读它
        cli_config.set_secret(env_key, token)
    return str(path)


# ---------- 落地：kimi ----------

def _kimi_config_path() -> Path:
    """桥自有 share config.toml（kimi_sdk_config 生成的那份）。
    绝不指向用户 ~/.kimi-code/config.toml。"""
    try:
        from . import kimi_sdk_config
        return Path(kimi_sdk_config.sdk_share_dir()) / "config.toml"
    except Exception:
        return DATA_DIR / "kimi-share" / "config.toml"


# ---------- kimi 凭证 overlay（Fix 3：ensure_sdk_share_dir 每会话重建覆盖） ----------

# kimi 凭证定义的 provider/model 落 overlay 清单（DATA_DIR/kimi_cred_overlay.json，
# 0600），kimi_sdk_config.build_sdk_config() 把 overlay 合并进 native 净化结果后
# 再生成 share config.toml——cred_sync 写入的 providers/models 不再被每次会话
# spawn 的 ensure_sdk_share_dir() 重建冲掉。
KIMI_OVERLAY_FILE = DATA_DIR / "kimi_cred_overlay.json"


def _kimi_overlay_path() -> Path:
    try:
        from . import kimi_sdk_config as _ksc
    except Exception:
        return KIMI_OVERLAY_FILE
    return _ksc.kimi_cred_overlay_file()


def _load_kimi_overlay() -> dict:
    path = _kimi_overlay_path()
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_kimi_overlay(data: dict) -> Path:
    path = _kimi_overlay_path()
    ensure_dirs()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def _kimi_provider_fields(cred: dict, pkey: str) -> dict:
    """SDK 1.45 ProviderType 合法字段（Fix 2a）：必填 type + api_key。
    只输出 SDK 认的键：type/base_url/api_key + extra 显式给出的
    custom_headers/env/reasoning_key。绝不写占位 env_key / wire_api。"""
    extra = cred.get("extra")
    extra = extra if isinstance(extra, dict) else {}
    wire_api = cred.get("wire_api") or ""
    ptype = (extra.get("type") or "").strip() or _kimi_provider_type(wire_api)
    fields: dict = {
        "type": ptype,
        "base_url": cred.get("base_url") or "",
        "api_key": _cred_token(cred),
    }
    for key in ("custom_headers", "env", "reasoning_key"):
        if extra.get(key) is not None:
            fields[key] = extra[key]
    return fields


def _kimi_provider_type(wire_api: str) -> str:
    """wire_api → SDK ProviderType Literal 映射（见 kimi_cli.config
    ProviderType：kimi/openai_legacy/openai_responses/anthropic/...）。
    缺省/chat 保守回落 openai_legacy（chat/completions 兼容面最大）。"""
    wa = (wire_api or "").lower()
    if wa == "responses":
        return "openai_responses"
    if wa in ("kimi", "moonshot"):
        return "kimi"
    if wa == "anthropic":
        return "anthropic"
    return "openai_legacy"


# SDK 1.45 LLMModel.capabilities 合法枚举（与 kimi_sdk_config.SDK_MODEL_CAPABILITIES 同源）
_KIMI_CAPS_ALLOWED = {"image_in", "video_in", "thinking", "always_thinking"}


def _kimi_model_fields(cred: dict, pkey: str, model_id: str) -> dict:
    """SDK 1.45 LLMModel 合法字段（Fix 2b）：必填 provider/model/
    max_context_size + capabilities（可空数组）；display_name 可选。
    绝不写 base_url 到 model 条目（LLMModel 不认）。"""
    extra = cred.get("extra")
    extra = extra if isinstance(extra, dict) else {}
    caps = extra.get("capabilities")
    if isinstance(caps, (list, tuple)):
        caps = [c for c in caps if c in _KIMI_CAPS_ALLOWED]
    else:
        caps = ["thinking"]
    mctx = extra.get("max_context_size")
    try:
        mctx = int(mctx) if mctx is not None else 1048576
    except (TypeError, ValueError):
        mctx = 1048576
    fields: dict = {
        "provider": pkey,
        "model": model_id,
        "max_context_size": mctx,
        "capabilities": caps,
    }
    if extra.get("display_name"):
        fields["display_name"] = str(extra["display_name"])
    return fields


def _kimi_model_ids(cred: dict) -> list[str]:
    """账本可用模型在 models[]（CLI 原生 id，可含 provider 前缀）；
    单模型场景也接受 legacy 的 model 字段。"""
    model_ids = [str(m) for m in (cred.get("models") or []) if str(m or "")]
    if not model_ids and cred.get("model"):
        model_ids = [str(cred["model"])]
    return model_ids


def _apply_kimi(cred: dict) -> str:
    """本 cred 的 provider/models 落 overlay（合并式：先清本 cred 旧 key 再写新）。
    返回 overlay 路径；share config.toml 由 kimi_sdk_config.ensure_sdk_share_dir()
    在 spawn/本文件 sync 收尾时按 native+overlay 重生成。"""
    cred_id = str(cred.get("cred_id") or "")
    pkey = cred.get("provider_key") or f"cred-{cred_id}"
    model_ids = _kimi_model_ids(cred)
    overlay = _load_kimi_overlay()
    providers = overlay.get("providers")
    if not isinstance(providers, dict):
        providers = {}
    models = overlay.get("models")
    if not isinstance(models, dict):
        models = {}
    by_cred = overlay.get("by_cred")
    if not isinstance(by_cred, dict):
        by_cred = {}
    # 移除本 cred 之前定义的 key（幂等：同 cred 重落地不残留旧 model）
    prior = by_cred.get(cred_id)
    if isinstance(prior, dict):
        providers.pop(prior.get("provider_key"), None)
        for mk in (prior.get("model_keys") or []):
            models.pop(mk, None)
    providers[pkey] = _kimi_provider_fields(cred, pkey)
    model_keys = []
    for model_id in model_ids:
        mkey = f"{pkey}/{model_id}"
        models[mkey] = _kimi_model_fields(cred, pkey, model_id)
        model_keys.append(mkey)
    by_cred[cred_id] = {"provider_key": pkey, "model_keys": model_keys}
    overlay["providers"] = providers
    overlay["models"] = models
    overlay["by_cred"] = by_cred
    return str(_save_kimi_overlay(overlay))


def _prune_kimi_overlay(kept_cred_ids: set[str]) -> None:
    """删除/取消授权后清理：移除不再授权的 cred 在 overlay 里的 provider/model。"""
    overlay = _load_kimi_overlay()
    by_cred = overlay.get("by_cred")
    if not isinstance(by_cred, dict):
        return
    providers = overlay.get("providers")
    models = overlay.get("models")
    if not isinstance(providers, dict):
        providers = {}
    if not isinstance(models, dict):
        models = {}
    removed = False
    for cred_id, prior in list(by_cred.items()):
        if cred_id in kept_cred_ids or not isinstance(prior, dict):
            continue
        providers.pop(prior.get("provider_key"), None)
        for mk in (prior.get("model_keys") or []):
            models.pop(mk, None)
        by_cred.pop(cred_id, None)
        removed = True
    if removed:
        overlay["providers"] = providers
        overlay["models"] = models
        overlay["by_cred"] = by_cred
        _save_kimi_overlay(overlay)


def _refresh_kimi_share() -> None:
    """sync 收尾：overlay 写定后重生成 share config.toml（native+overlay 合并）。"""
    try:
        from . import kimi_sdk_config
        kimi_sdk_config.ensure_sdk_share_dir()
    except Exception as exc:  # 不因 share 重生成失败崩 sync
        _log.warning("cred sync: kimi share config 重生成失败: %s", exc)

# ---------- 原生 kimi config.toml 同步（2026-12-21：授权模型闭环） ----------

# 本桥自动写入原生 ~/.kimi-code/config.toml 的受管键状态（DATA_DIR，0600）。
# 只记录键名与写入内容的摘要，不记录 token/base_url 等敏感原文；撤销授权
# 时只删「仍由本桥写入且内容未被用户改动」的表，用户手配同名键绝不覆盖。
_NATIVE_STATE_LOCK = threading.Lock()
_NATIVE_MANAGED_MARK = "# kimi-cred-sync:managed"

def _kimi_native_state_path() -> Path:
    return DATA_DIR / "kimi_native_sync.json"

def _native_sync_enabled() -> bool:
    return os.environ.get("KIMI_CRED_SYNC_NATIVE", "1").strip().lower() not in (
        "0", "false", "no", "off")

def _load_native_state() -> dict:
    try:
        data = json.loads(_kimi_native_state_path().read_text())
    except (OSError, ValueError):
        return {"managed": {"providers": {}, "models": {}}}
    if not isinstance(data, dict):
        return {"managed": {"providers": {}, "models": {}}}
    managed = data.get("managed")
    if not isinstance(managed, dict):
        managed = {}
        data["managed"] = managed
    for section in ("providers", "models"):
        if not isinstance(managed.get(section), dict):
            managed[section] = {}
    return data

def _save_native_state(state: dict) -> None:
    ensure_dirs()
    path = _kimi_native_state_path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, sort_keys=True, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)

def _native_digest(entry) -> str:
    blob = json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()

def _native_backup(path: Path) -> Path | None:
    """写前备份到同目录 config.toml.bak-credsync-<ts>（不覆盖旧备份）。"""
    if not path.exists():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    candidate = path.with_name(f"{path.name}.bak-credsync-{stamp}")
    serial = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak-credsync-{stamp}-{serial}")
        serial += 1
    candidate.write_bytes(path.read_bytes())
    os.chmod(candidate, 0o600)
    return candidate

def _native_atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)

def _native_provider_fields(entry: dict) -> dict:
    """overlay provider 条目 → 原生 config.toml provider 字段。

    overlay 由 SDK 序列化口径生成（openai_legacy），原生 CLI 认 openai；
    只保留原生 provider 表可能接受的键，绝不写桥内部字段。"""
    fields = {}
    for key, value in (entry or {}).items():
        if key in ("type", "base_url", "api_key", "custom_headers", "env",
                   "reasoning_key"):
            fields[str(key)] = value
    # SDK 口径的两种 openai 变体在原生 CLI 中统一为 openai
    if fields.get("type") in ("openai_legacy", "openai_responses"):
        fields["type"] = "openai"
    return fields

def _native_model_fields(entry: dict) -> dict:
    """overlay model 条目 → 原生 config.toml model 字段（已是 LLMModel 口径）。"""
    return {str(k): v for k, v in (entry or {}).items()}

def _toml_header_path(line: str) -> tuple[str, ...] | None:
    stripped = line.strip()
    if not stripped.startswith("[") or stripped.startswith("[["):
        return None
    try:
        data = tomllib.loads(stripped)
    except tomllib.TOMLDecodeError:
        return None
    path: list[str] = []
    while isinstance(data, dict) and len(data) == 1:
        key = next(iter(data))
        path.append(str(key))
        data = data[key]
    return tuple(path) if path else None

def _remove_toml_tables(text: str, paths: set[tuple[str, ...]]) -> str:
    """按 table 头精确删除本桥追加块（含 managed 标记行）。

    只删传入路径；用户其他 table/注释/顶层字段原样保留。"""
    if not paths:
        return text
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        path = _toml_header_path(lines[i])
        if path in paths:
            # 回退紧邻的空行 + managed 标记（本桥追加块专属）
            while out and out[-1].strip() == _NATIVE_MANAGED_MARK:
                out.pop()
            while out and out[-1].strip() == "":
                out.pop()
            i += 1
            while i < len(lines):
                nxt = _toml_header_path(lines[i])
                if nxt is not None:
                    break
                i += 1
            continue
        out.append(lines[i])
        i += 1
    result = "".join(out)
    if result and not result.endswith("\n"):
        result += "\n"
    return result

def _append_toml_block(text: str, section: str, key: str, fields: dict,
                       *, dumps_toml) -> str:
    """只追加具体 table 块（不含父表头，避免与本机已有 [providers]/[models] 重复）。"""
    rendered = dumps_toml({section: {key: fields}}).splitlines()
    while rendered and rendered[0].strip() in ("", f"[{section}]"):
        rendered.pop(0)
    block = "\n".join(rendered).rstrip() + "\n"
    prefix = text
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    if prefix.strip():
        prefix += "\n"
    return prefix + _NATIVE_MANAGED_MARK + "\n" + block

def _desired_native_tables(kept_cred_ids: set[str] | None
                           ) -> tuple[dict, dict]:
    """由 overlay by_cred 生成应同步到原生配置的 provider/model 表。"""
    overlay = _load_kimi_overlay()
    by_cred = overlay.get("by_cred")
    providers = overlay.get("providers")
    models = overlay.get("models")
    by_cred = by_cred if isinstance(by_cred, dict) else {}
    providers = providers if isinstance(providers, dict) else {}
    models = models if isinstance(models, dict) else {}
    want_providers: dict[str, dict] = {}
    want_models: dict[str, dict] = {}
    for cred_id, prior in by_cred.items():
        if kept_cred_ids is not None and cred_id not in kept_cred_ids:
            continue
        if not isinstance(prior, dict):
            continue
        pkey = str(prior.get("provider_key") or "")
        if pkey and isinstance(providers.get(pkey), dict):
            want_providers[pkey] = _native_provider_fields(providers[pkey])
        for mkey in (prior.get("model_keys") or []):
            mkey = str(mkey)
            if isinstance(models.get(mkey), dict):
                want_models[mkey] = _native_model_fields(models[mkey])
    return want_providers, want_models

def _sync_kimi_native_config(kept_cred_ids: set[str] | None = None) -> dict:
    """把本桥授权并启用的 kimi provider/model 增量合并进原生 config.toml。

    - 本机已有同名 [providers.*]/[models.*]（含手配或非本桥来源）绝不覆盖；
    - 本桥此前写入的键在授权撤销/凭证轮换时更新或删除，用户改写后放弃管理；
    - TOML 不可读时不写入（备份后跳过），绝不覆盖损坏文件；
    - 写前备份、tmp + os.replace 原子落盘、0600。"""
    if not _native_sync_enabled():
        return {"status": "disabled"}
    from . import kimi_sdk_config
    path = kimi_sdk_config.native_config_file()
    with _NATIVE_STATE_LOCK:
        state = _load_native_state()
        managed = state["managed"]
        managed_providers = managed["providers"]
        managed_models = managed["models"]
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        except OSError as exc:
            _log.warning("cred sync: native config 不可读（%s），跳过同步: %s",
                         path, exc)
            return {"status": "unreadable"}
        try:
            parsed = tomllib.loads(text) if text.strip() else {}
        except (tomllib.TOMLDecodeError, ValueError) as exc:
            backup = _native_backup(path)
            _log.warning("cred sync: native config 解析失败（%s，备份=%s），"
                         "跳过同步: %s", path, backup, exc)
            return {"status": "corrupt", "backup": str(backup or "")}
        if not isinstance(parsed, dict):
            parsed = {}
        current_providers = parsed.get("providers")
        current_models = parsed.get("models")
        current_providers = (current_providers
                             if isinstance(current_providers, dict) else {})
        current_models = current_models if isinstance(current_models, dict) else {}
        want_providers, want_models = _desired_native_tables(kept_cred_ids)
        remove_paths: set[tuple[str, ...]] = set()
        append_providers: dict[str, dict] = {}
        append_models: dict[str, dict] = {}

        def _plan(section: str, want: dict, current: dict,
                  managed_map: dict, append_to: dict) -> None:
            for key, old_digest in list(managed_map.items()):
                current_entry = current.get(key)
                if current_entry is None:
                    managed_map.pop(key, None)
                    continue
                if _native_digest(current_entry) != old_digest:
                    # 用户改过本桥写过的表：放弃管理，以后绝不再删/改。
                    managed_map.pop(key, None)
                    continue
                if key not in want:
                    remove_paths.add((section, key))
                    managed_map.pop(key, None)
                    continue
                if _native_digest(want[key]) != old_digest:
                    remove_paths.add((section, key))
                    managed_map.pop(key, None)
                    append_to[key] = want[key]
            for key, fields in want.items():
                if key in managed_map:
                    continue
                if key in current and (section, key) not in remove_paths:
                    continue  # 本机已有同名表：不覆盖、不接管
                append_to[key] = fields

        _plan("providers", want_providers, current_providers,
              managed_providers, append_providers)
        _plan("models", want_models, current_models,
              managed_models, append_models)
        new_text = _remove_toml_tables(text, remove_paths)
        for key, fields in append_providers.items():
            new_text = _append_toml_block(new_text, "providers", key, fields,
                                          dumps_toml=kimi_sdk_config.dumps_toml)
            managed_providers[key] = _native_digest(fields)
        for key, fields in append_models.items():
            new_text = _append_toml_block(new_text, "models", key, fields,
                                          dumps_toml=kimi_sdk_config.dumps_toml)
            managed_models[key] = _native_digest(fields)
        changed = new_text != text
        if changed:
            try:
                tomllib.loads(new_text)
            except (tomllib.TOMLDecodeError, ValueError) as exc:
                _log.warning("cred sync: 合并后的 native config 不可解析，"
                             "放弃写入: %s", exc)
                return {"status": "invalid_merge"}
            _native_backup(path)
            _native_atomic_write(path, new_text)
        _save_native_state(state)
    if changed:
        try:
            kimi_sdk_config.ensure_sdk_share_dir()
        except Exception as exc:
            _log.warning("cred sync: native 合并后 SDK share 重生成失败: %s", exc)
    return {"status": "updated" if changed else "unchanged"}


# ---------- 落地：claude ----------

def _apply_claude(cred: dict) -> str:
    """绝不写用户 ~/.claude/settings.json：只把 base_url/token 收进
    spawn env 覆盖表（ANTHROPIC_BASE_URL/ANTHROPIC_API_KEY）。"""
    env = dict(_CLAUDE_ENV)
    if cred.get("base_url"):
        env["ANTHROPIC_BASE_URL"] = str(cred["base_url"])
    token = _cred_token(cred)
    if token:
        env["ANTHROPIC_API_KEY"] = token
    extra = cred.get("extra")
    if isinstance(extra, dict):
        env.update({str(k): str(v) for k, v in extra.items()})
    _CLAUDE_ENV.clear()
    _CLAUDE_ENV.update(env)
    return "spawn-env"


def cli_env_overrides() -> dict:
    """spawn 注入点（T3 mergeProviderInstanceEnvironment 思路）：claude
    凭证 → ANTHROPIC_BASE_URL/ANTHROPIC_API_KEY（extra 键值一并覆盖）；
    codex 凭证 token 走 provider 的 env_key（cli_config.set_secret 已落
    data/secrets.env + 进程 env）。cred_sync 未加载/拉取失败 = 空 dict。"""
    return dict(_CLAUDE_ENV)


# ---------- 汇总 ----------

def _audit_apply(cred: dict, target: str, digest: str) -> None:
    """审计不含 token：只记 cred_id/backend/目标文件/digest。"""
    audit.log_event(event="cred_sync_apply", actor="bridge", role="system",
                    endpoint=f"GET {cred.get('backend')}",
                    summary=(f"cred_id={cred.get('cred_id')} "
                             f"backend={cred.get('backend')} "
                             f"target={target} digest={digest[:12]}"),
                    status=200)


def _collect_claude(creds: list[dict]) -> list[dict]:
    """claude 多凭证收敛（CLI 只认一份全局 settings）。"""
    enabled = [c for c in creds
               if c.get("backend") == "claude" and c.get("enabled", True)]
    if len(enabled) > 1:
        _log.warning(
            "cred sync: %d 个 claude 凭证授权，CLI 限制只首个生效 "
            "(cred_id=%s，其余忽略)", len(enabled), enabled[0].get("cred_id"))
    return enabled[:1]


def _mark_restart_pending() -> None:
    """变更后 busy 会话不杀，标 restart_pending 等空闲生效。"""
    from . import runtime_config
    try:
        if runtime_config.any_busy_session():
            runtime_config.set_flag("restart_pending", True)
    except Exception:
        pass


def own_backend() -> str:
    """本桥的 CLI 后端（BRIDGE_BACKEND，缺省 claude）——只应用本后端凭证。

    2026-12-16 实证：146 的 codex 桥（route 146:codex）被授权了 kimi 凭证，
    sync_once 不看后端直接按凭证的 backend 分派 → _apply_kimi 写进了
    ~/.kimi-bridge/sdk-share/config.toml（146:kimi 桥的 share config），
    跨后端串写。凭证只对自己 backend 的桥有意义，其余一律跳过。"""
    return os.environ.get("BRIDGE_BACKEND", "claude").strip().lower() or "claude"


def sync_once() -> dict:
    """拉取 → 比对 → 幂等应用。返回 {fetched, applied, skipped, errors}。
    拉取失败/未配置：沿用旧配置，只告警不崩。"""
    stats = {"fetched": 0, "applied": 0, "skipped": 0, "errors": 0}
    creds = _fetch_credentials()
    if creds is None:
        return stats
    stats["fetched"] = len(creds)
    global _FAILURES
    _FAILURES = 0
    with _APPLIED_LOCK:
        _load_applied()

    mine = own_backend()
    claude = _collect_claude(creds) if mine == "claude" else []
    claude_ids = {id(c) for c in claude}
    kimi_ids: set[str] = set()
    for cred in creds:
        if not isinstance(cred, dict) or not cred.get("cred_id"):
            stats["skipped"] += 1
            continue
        backend = cred.get("backend")
        if backend != mine:
            # 跨后端凭证（别的 CLI 的）与本桥无关：不落配置、不碰 overlay。
            stats["skipped"] += 1
            continue
        if backend == "claude" and id(cred) not in claude_ids:
            stats["skipped"] += 1
            continue
        if backend not in ("codex", "kimi", "claude"):
            stats["skipped"] += 1
            continue
        if not cred.get("enabled", True):
            stats["skipped"] += 1
            continue
        cred_id = str(cred["cred_id"])
        if backend == "kimi":
            kimi_ids.add(cred_id)
        digest = _digest(cred)
        with _APPLIED_LOCK:
            if _APPLIED.get(cred_id) == digest:
                stats["skipped"] += 1
                continue
        try:
            if backend == "codex":
                target = _apply_codex(cred)
            elif backend == "kimi":
                target = _apply_kimi(cred)
            else:
                target = _apply_claude(cred)
        except Exception as exc:
            stats["errors"] += 1
            _log.warning("cred sync: 应用失败 cred_id=%s backend=%s: %s",
                         cred_id, backend, exc)
            continue
        stats["applied"] += 1
        with _APPLIED_LOCK:
            _APPLIED[cred_id] = digest
            _save_applied()
        _audit_apply(cred, target, digest)
        _mark_restart_pending()

    # kimi overlay 按当前授权集收尾：删除/取消授权的 cred 移除对应 key，
    # 再重生成 share config.toml（native+overlay 合并）。仅 kimi 桥执行——
    # codex/claude 桥不得触碰 ~/.kimi-bridge/sdk-share（2026-12-16 实证：
    # codex 桥无条件刷新 share。另一桥的配置目录被串写）。
    if mine == "kimi":
        try:
            _prune_kimi_overlay(kimi_ids)
            _sync_kimi_native_config(kimi_ids)
            _refresh_kimi_share()
        except Exception as exc:
            _log.warning("cred sync: kimi overlay 收尾失败: %s", exc)

    _log.info("cred sync: fetched=%d applied=%d skipped=%d errors=%d",
              stats["fetched"], stats["applied"], stats["skipped"],
              stats["errors"])
    return stats


def _note_failure(reason: str) -> None:
    """失败日志限流：前几次逐条打，之后每小时至多一条（沿用 model_pool_cache）。"""
    global _FAILURES, _LAST_FAIL_LOG
    _FAILURES += 1
    now = time.time()
    if (_FAILURES <= FAIL_LOG_FIRST
            or now - _LAST_FAIL_LOG >= FAIL_LOG_INTERVAL):
        _LAST_FAIL_LOG = now
        _log.warning("cred sync: %s", reason)


# ---------- 后台线程（main.startup 调 start_background） ----------

def _loop() -> None:
    while not _STOP.is_set():
        try:
            sync_once()
        except Exception as exc:  # 兜底：任何异常不终止线程、不崩桥
            _note_failure(f"未预期异常: {exc}")
        _STOP.wait(SYNC_INTERVAL)


def start_background() -> threading.Thread | None:
    """启动即 sync，之后每 SYNC_INTERVAL 秒一次；失败只告警不崩。
    未配置账本 URL 时静默不启动（本地单机场景，沿用 model_pool_cache）。"""
    global _THREAD
    if not ledger_url():
        return None
    with _THREAD_LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return _THREAD
        _STOP.clear()
        _THREAD = threading.Thread(target=_loop, name="cred-sync", daemon=True)
        _THREAD.start()
        return _THREAD


def stop_background() -> None:
    """测试/关停：停后台线程（不杀会话，只停同步循环）。"""
    _STOP.set()
    thread = _THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)


def reset_for_test() -> None:
    """测试用：清空已应用集合与 claude 注入 env。"""
    global _FAILURES, _LAST_FAIL_LOG, _THREAD
    with _APPLIED_LOCK:
        _APPLIED.clear()
        _load_applied()  # 重置后从盘上状态重新加载（幂等语义跨进程）
    _CLAUDE_ENV.clear()
    _FAILURES = 0
    _LAST_FAIL_LOG = 0.0
    _THREAD = None
