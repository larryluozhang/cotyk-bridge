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
    """桥 spawn CLI 的统一环境：scrub 桥凭证 → 回注 CLI key → 叠加凭证覆盖。

    顺序即优先级：凭证配置值 > 进程环境 > shell rc 兜底。"""
    from .ledger_token import scrub_credentials_env
    env = scrub_credentials_env(base)
    reinject_cli_keys(env, base=base, rc_path=rc_path)
    env.update(cli_env_overrides())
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
    """cred_id + updated_at + 落地参数摘要。token 不参与（变更只会体现在
    updated_at；比对只决定「要不要重新落地」，摘要也不进日志/审计）。"""
    payload = {
        "cred_id": cred.get("cred_id"),
        "updated_at": cred.get("updated_at"),
        "backend": cred.get("backend"),
        "base_url": cred.get("base_url"),
        "provider_key": cred.get("provider_key"),
        "env_key": cred.get("env_key"),
        "wire_api": cred.get("wire_api"),
        "model": cred.get("model"),
        "enabled": cred.get("enabled"),
        "extra": cred.get("extra"),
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
    path = cli_config.CODEX_CONFIG_PATH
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
    providers[pkey] = _codex_provider_fields(cred)
    current["model_providers"] = providers
    serialized = tomli_w.dumps(current)
    tomllib.loads(serialized)  # 序列化自校验：不可解析绝不落盘
    _atomic_write(path, serialized,
                  f"config.codex.cred-{cred.get('cred_id')}.bak")
    # token → data/secrets.env（0600，env_key 名即 codex 读的环境变量名）
    token = cred.get("token") or ""
    env_key = cred.get("env_key") or ""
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


def _apply_kimi(cred: dict) -> str:
    if tomli_w is None:
        raise RuntimeError("tomli-w 不可用，kimi provider 无法安全序列化")
    path = _kimi_config_path()
    try:
        current = tomllib.loads(path.read_text()) if path.exists() else {}
        if not isinstance(current, dict):
            current = {}
    except (OSError, tomllib.TOMLDecodeError):
        current = {}
    # provider_key 缺省用 cred_id（桥自有 share config，无用户原件风险）
    pkey = cred.get("provider_key") or f"cred-{cred.get('cred_id')}"
    providers = current.get("providers")
    if not isinstance(providers, dict):
        providers = {}
    fields = _codex_provider_fields(cred)
    fields.pop("env_key", None)   # kimi 侧认 api_key，不写占位 env_key
    fields["api_key"] = cred.get("token") or ""
    providers[pkey] = fields
    current["providers"] = providers

    models = current.get("models")
    if not isinstance(models, dict):
        models = {}
    # 账本把可用模型放在 models[]（CLI 原生 id，可含 provider 前缀），
    # 单模型场景也接受 legacy 的 model 字段
    model_ids = [str(m) for m in (cred.get("models") or []) if str(m or "")]
    if not model_ids and cred.get("model"):
        model_ids = [str(cred["model"])]
    for model_id in model_ids:
        models[f"{pkey}/{model_id}"] = {
            "provider": pkey,
            "model": model_id,
            "base_url": cred.get("base_url") or "",
        }
    current["models"] = models

    serialized = tomli_w.dumps(current)
    tomllib.loads(serialized)
    _atomic_write(path, serialized,
                  f"config.kimi-share.cred-{cred.get('cred_id')}.bak")
    return str(path)


# ---------- 落地：claude ----------

def _apply_claude(cred: dict) -> str:
    """绝不写用户 ~/.claude/settings.json：只把 base_url/token 收进
    spawn env 覆盖表（ANTHROPIC_BASE_URL/ANTHROPIC_API_KEY）。"""
    env = dict(_CLAUDE_ENV)
    if cred.get("base_url"):
        env["ANTHROPIC_BASE_URL"] = str(cred["base_url"])
    if cred.get("token"):
        env["ANTHROPIC_API_KEY"] = str(cred["token"])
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

    claude = _collect_claude(creds)
    claude_ids = {id(c) for c in claude}
    for cred in creds:
        if not isinstance(cred, dict) or not cred.get("cred_id"):
            stats["skipped"] += 1
            continue
        backend = cred.get("backend")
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
