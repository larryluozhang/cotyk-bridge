"""模型池缓存（pool-ledger v1.6.0）：账本 model-pool 是本 realm 策略
真源，桥侧缓存扩展存 policy_mode / policy_version / grants(decision)。

- GET {ledger}/api/v1/model-pool（client token 按 token 绑定 realm 强制
  过滤，桥不传 realm_id；backend 参数声明本桥引擎名，便于账本侧区分）。
  响应扩展字段：policy_mode（OPEN/ALLOWLIST）、policy_version、
  grants[{model_id, decision: allow/deny, enabled}]——grants 未下发时
  由 models 列表合成 allow 集（v1.5.0 旧账本兼容）。
- 校验口径 check_model_allowed 三态（交互聊天 app→桥直连，桥是唯一
  执行前校验点；服务端仍是派单链权威）：
  * OPEN      → 放行（显式 Deny 仍拒：MODEL_DENIED）；
  * ALLOWLIST → model ∈ enabled allow 集，否则 MODEL_NOT_ALLOWED；
  * model 空  → 不干预（走默认链）。
  Deny 优先于一切：任何 policy_mode 下 enabled deny 都拒。
- policy_version 变化即刷新：TTL（60s）窗口内每次校验先 cheap 对账
  版本，变了立刻重拉，不等 60s 周期。
- 宽容过渡（tighten-later）：账本未配置或不可达时——有缓存用最后缓存；
  无缓存则放行并 warn。池全量落地运营后应改为无缓存即拒绝。
- 能力上报（declared 源）：POST /api/v1/runners/{runner_id}/
  model-capabilities，payload 带 backend 字段（各后端分别上报自己的
  CLI 原生清单），runner_id=桥 route 名；启动 + 每日一次；上报失败
  只记日志，绝不阻断桥启动。

后台线程由 main.startup 调 start_background() 启动：每 60s 刷新缓存 +
按日上报能力；send 校验 / /models 端点走按需刷新（refresh_if_due）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import ledger_token

_log = logging.getLogger("uvicorn")

REFRESH_INTERVAL = 60.0      # 定期刷新间隔（秒）
CAPABILITY_REPORT_INTERVAL = 86400.0  # 能力上报间隔（秒）

_LOCK = threading.Lock()
# snapshot: {"revision": int, "default_model": str, "allowed": set[str],
#            "denied": set[str], "models": list[dict],
#            "policy_mode": "OPEN"|"ALLOWLIST", "policy_version": str,
#            "grants": list[dict], "fetched_at": float}
_SNAPSHOT: dict | None = None
_LAST_CAPABILITY_REPORT = 0.0
_CAPABILITY_FAILURES = 0          # 能力上报连续失败计数（日志限流用）
_CAPABILITY_FAILURE_LOGGED_AT = 0.0
_THREAD: threading.Thread | None = None

# 上报失败日志限流：前几次逐条打（便于定位），之后每小时至多一条
# ——401/账本不可达期间 _loop 每分钟重试，不限流会刷屏（2026-12-01 实证）
CAPABILITY_FAILURE_LOG_FIRST = 3
CAPABILITY_FAILURE_LOG_INTERVAL = 3600.0


def ledger_url() -> str:
    return os.environ.get("COTYK_LEDGER_URL", "").strip()


def _http_json(method: str, url: str, headers: dict, body: dict | None = None,
               timeout: float = 10.0) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _norm_backend(value) -> str:
    return str(value or "").strip().lower()


def _filter_for_backend(models: list, raw_grants: list,
                        backend_name: str) -> tuple[list, list]:
    """只保留本桥后端的池条目与授权行（2026-12-12 实证修复）。

    账本 /model-pool 是 realm 全量视图（kimi/claude/codex 混在一起），
    而桥的 /models 把所有条目都标成自己的 provider、发送路径也按裸
    model_id 查 allowed —— 于是 mac:kimi 的下拉会冒出 claude 的
    auto:cc-main（选中 502），同名模型还会因别的后端授权而误放行。
    后端字段缺失（旧账本/旧 catalog 行）一律保留。

    必须在 _parse_grants 之前按 model_key 前缀过滤：解析会把
    model_key 折成裸 model_id，后端归属信息随之丢失。
    """
    target = _norm_backend(backend_name)
    if not target:
        return models, raw_grants

    def keep(be, fallback_key="") -> bool:
        be = _norm_backend(be)
        if not be or be == "unknown":
            be = _norm_backend(str(fallback_key or "").split(":", 1)[0])
        return be in ("", "unknown", target)

    kept_models = [m for m in models
                   if keep((m or {}).get("backend"),
                           (m or {}).get("model_key", ""))]
    kept_grants = [g for g in raw_grants
                   if isinstance(g, dict)
                   and keep("", g.get("model_key", ""))]
    return kept_models, kept_grants


def _fetch_pool(backend_name: str, timeout: float = 10.0) -> dict | None:
    """拉账本 model-pool；失败返回 None（不抛，缓存回落语义在上层）。"""
    base = ledger_url()
    if not base:
        return None
    url = (base.rstrip("/") + "/api/v1/model-pool?backend="
           + urllib.parse.quote(backend_name, safe=""))
    try:
        data = _http_json("GET", url, ledger_token.ledger_headers(), timeout=timeout)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError) as e:
        _log.warning("model-pool 拉取失败（用最后缓存/放行过渡）: %s", e)
        return None
    models, raw_grants = _filter_for_backend(
        data.get("models") or [], data.get("grants") or [], backend_name)
    grants = _parse_grants(dict(data, grants=raw_grants), models)
    allowed = {g["model_id"] for g in grants
               if g["decision"] == "allow" and g["enabled"]}
    denied = {g["model_id"] for g in grants
              if g["decision"] == "deny" and g["enabled"]}
    return {
        "revision": data.get("revision"),
        "default_model": data.get("default_model") or "",
        "allowed": allowed,
        "denied": denied,
        "models": models,
        "policy_mode": _parse_policy_mode(data),
        "policy_version": str(data.get("policy_version") or ""),
        "grants": grants,
        "fetched_at": time.time(),
    }


def _parse_policy_mode(data: dict) -> str:
    mode = str(data.get("policy_mode") or "").strip().upper()
    if mode in ("OPEN", "ALLOWLIST"):
        return mode
    # 旧账本未下发 policy_mode：有 models 视为 ALLOWLIST（v1.5.0 语义
    # 即"仅允许集内可用"），空池视为 OPEN（未配置不锁聊天）
    return "ALLOWLIST" if (data.get("models") or []) else "OPEN"


def _grant_model_id(g: dict) -> str:
    """grant 行 → 裸 model_id（账本新格式只有 model_key=backend:model_id）。

    2026-12-12 实证：账本 /model-pool 的 grants[] 下发
    {realm_id, model_key, decision, enabled}，没有 model_id 字段。
    桥侧此前只读 model_id/model → 每行都被丢弃 → ALLOWLIST 读到
    空 allow 集 → 连模型池里明确授权的模型都被 MODEL_NOT_ALLOWED
    拒（客户端表现为「模型池里没有 Auto Kimi」/选什么都被拒）。
    归一顺序：model_id → model → model_key 去 backend 前缀（仅当
    末段形状合法，避免把自由键误切成模型名）。"""
    mid = str(g.get("model_id") or g.get("model") or "").strip()
    if mid:
        return mid
    key = str(g.get("model_key") or "").strip()
    if ":" in key:
        return key.split(":", 1)[1].strip()
    return key


def _parse_grants(data: dict, models: list) -> list[dict]:
    """grants[{model_id, decision, enabled}]；旧账本未下发时由 models
    列表合成 allow 集（v1.5.0 兼容）。decision 非 allow/deny 的条目丢弃。"""
    raw = data.get("grants")
    out: list[dict] = []
    if isinstance(raw, list) and raw:
        for g in raw:
            if not isinstance(g, dict):
                continue
            mid = _grant_model_id(g)
            decision = str(g.get("decision") or "").strip().lower()
            if not mid or decision not in ("allow", "deny"):
                continue
            out.append({"model_id": mid, "decision": decision,
                        "enabled": bool(g.get("enabled", True))})
        return out
    return [{"model_id": m.get("model_id", ""), "decision": "allow",
             "enabled": True}
            for m in models if m.get("model_id")]


def refresh_if_due(max_age: float = REFRESH_INTERVAL,
                   timeout: float = 10.0) -> dict | None:
    """按需刷新：缓存未过期先对账 policy_version（变化即刷新，不等 60s
    周期）；过期则整池重拉（revision 相同则仅续期）。"""
    global _SNAPSHOT
    if not ledger_url():
        return None  # 本地单机未配账本：静默放行，不刷 warn
    with _LOCK:
        snap = _SNAPSHOT
    if snap and time.time() - snap["fetched_at"] < max_age:
        # TTL 窗口内：cheap 对账 policy_version——服务端改策略立即生效，
        # 不被 60s 缓存周期拖住（评审定稿：version 变化即刷新）
        fresh = _fetch_pool(backend_name(), timeout=timeout)
        if fresh is not None and _version_changed(snap, fresh):
            with _LOCK:
                _SNAPSHOT = fresh
            return fresh
        if fresh is not None:
            with _LOCK:
                if _SNAPSHOT is not None:
                    _SNAPSHOT["fetched_at"] = fresh["fetched_at"]
        return snap
    fresh = _fetch_pool(backend_name(), timeout=timeout)
    with _LOCK:
        if fresh is not None:
            if (_SNAPSHOT is not None
                    and fresh["revision"] == _SNAPSHOT["revision"]):
                # revision 未变：保留原集合，仅续期免频繁重拉
                _SNAPSHOT["fetched_at"] = fresh["fetched_at"]
            else:
                _SNAPSHOT = fresh
        elif _SNAPSHOT is None:
            # tighten-later：无缓存且账本不可达 → 放行（宽容过渡）
            _log.warning("model-pool 无缓存且账本不可达，过渡期放行"
                         "（tighten-later：池全量落地后改为拒绝）")
        return _SNAPSHOT


def _version_changed(old: dict, new: dict) -> bool:
    """池内容是否变化：policy_version **或** revision 任一变化即刷新。

    policy_version 只随 realm 策略模式（OPEN/ALLOWLIST）变更 +1，**增删
    授权行不改它**；revision 才是覆盖 catalog/grants/policy 三表的时间戳
    水位。旧实现「有 version 就只比 version」（2026-12-24 实证）：后台
    新授模型后 TTL 窗口内 version 不变 → 永远返回旧快照 → 桥一直报
    MODEL_NOT_ALLOWED，直到进程重启（这正是 owner 12-24 遇到的
    deepseek-aideepseek-v4.1-flash-1214 被拒、而账本侧授权正常）。
    """
    ov, nv = old.get("policy_version") or "", new.get("policy_version") or ""
    return ov != nv or old.get("revision") != new.get("revision")


def backend_name() -> str:
    from . import backend
    return backend.BACKEND


def check_model_allowed(model: str) -> tuple[bool, str]:
    """三态校验（v1.6.0，对齐服务端 OPEN/ALLOWLIST/Deny 新政策）。

    - model 空：不干预（走默认链）；
    - 显式 Deny（任何 policy_mode 下 enabled deny）：拒，MODEL_DENIED；
    - OPEN：放行（Deny 已在上方拦截）；
    - ALLOWLIST：model ∈ enabled allow 集，否则 MODEL_NOT_ALLOWED。

    返回 (allowed, 错误 msg)；allowed=False 时 msg 含拒绝码。
    """
    model = (model or "").strip()
    if not model:
        return True, ""
    snap = refresh_if_due()
    if snap is None:
        # tighten-later：账本未配置/不可达且无缓存 → 放行（宽容过渡）
        return True, ""
    if model in snap.get("denied", set()):
        return False, (f"model 被池策略显式拒绝（MODEL_DENIED）: "
                       f"{model!r}；如有疑问联系管理员")
    if snap.get("policy_mode", "ALLOWLIST") == "OPEN":
        return True, ""  # OPEN：放行（显式 Deny 已在上方拦截）
    if model in snap["allowed"]:
        return True, ""
    return False, (f"model 不在本 realm 允许集（MODEL_NOT_ALLOWED）: "
                   f"{model!r}；可用模型见 GET /models 或联系管理员")


def pool_models() -> list[dict] | None:
    """账本池模型清单（/models 优先源）；不可得返回 None（回落旧实现）。"""
    snap = refresh_if_due()
    if snap is None:
        return None
    return snap["models"]


def pool_policy() -> dict | None:
    """当前策略快照（/models 合并与观测用）；不可得返回 None。"""
    snap = refresh_if_due()
    if snap is None:
        return None
    return {"policy_mode": snap.get("policy_mode", "ALLOWLIST"),
            "policy_version": snap.get("policy_version", ""),
            "allowed": sorted(snap["allowed"]),
            "denied": sorted(snap.get("denied", set())),
            # 池条目（含 catalog display_name；/models 展示名来源）
            "models": snap.get("models") or []}


def default_model() -> str:
    snap = refresh_if_due()
    return (snap or {}).get("default_model", "")


# ---------- 能力上报（declared 源；runner_id=桥 route 名） ----------

def declared_models() -> list[dict]:
    """本桥 backend 的 CLI 原生清单 → 上报条目（source=declared）。

    按后端分派（2026-12-01 实证修复：非 codex 一律走 claude settings
    env 还原，kimi/claude 后端 declared 恒空、永不上报）：
    - codex：async model/list（不动）；
    - kimi：kimi-code native config.toml 的 [models] 键全量
      （model_id=config 键原文，含 kimi-code/ 前缀——与 CLI 原生
      字符串一致是产品化硬要求，桥侧不做裸名归一化）；
    - claude 及其他：settings.json env 还原（原逻辑保留）。"""
    from . import backend
    try:
        if backend.is_codex():
            items = __import__("asyncio").run(backend.list_models())
        elif backend.is_kimi():
            items = _kimi_declared_models()
        else:
            items = _env_declared_models()
    except Exception as e:
        _log.warning("declared models 收集失败，跳过能力上报: %s", e)
        return []
    out = []
    for it in items or []:
        mid = (it or {}).get("model") or ""
        if mid and mid not in {o["model_id"] for o in out}:
            out.append({"model_id": mid, "available": True,
                        "source": "declared"})
    return out


def _kimi_declared_models() -> list[dict]:
    """kimi 后端：kimi-code native config 的 [models] 键全量。

    文件缺失/解析失败 → 告警并回落空（不崩，跳过本次上报）。"""
    from . import kimi_sdk_config
    keys = kimi_sdk_config.kimi_declared_model_keys()
    if keys is None:
        _log.warning("kimi declared 清单为空：native config 缺失或解析失败"
                     "（%s），跳过本次能力上报",
                     kimi_sdk_config.native_config_file())
        return []
    return [{"model": k, "display_name": k} for k in keys]


def _env_declared_models() -> list[dict]:
    """非 codex 后端：从 settings.json env 还原模型清单（与 api_misc
    GET /models 回落实现同源，避免循环导入在此复制最小逻辑）。"""
    from .config import CLAUDE_SETTINGS
    try:
        env = json.loads(open(CLAUDE_SETTINGS).read()).get("env") or {}
    except (OSError, json.JSONDecodeError):
        env = {}
    keys = ["ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"]
    out, seen = [], set()
    main_model = os.environ.get("CLAUDE_BRIDGE_MAIN_MODEL", "")
    if main_model:
        out.append({"model": main_model, "display_name": "默认"})
        seen.add(main_model)
    for k in keys:
        m = env.get(k, "")
        if m and m not in seen:
            seen.add(m)
            out.append({"model": m, "display_name": m})
    if not out and not main_model:
        # claude 后端经 wrapper（如 zcode）时 settings env 常无
        # ANTHROPIC_MODEL* 键——清单空会导致 declared 恒空、永不上报，
        # 必须显式告警而非静默（2026-12-01 实证）
        _log.warning("能力上报清单为空，请检查 CLI 配置"
                     "（settings.json env 无 ANTHROPIC_MODEL* 键且"
                     " CLAUDE_BRIDGE_MAIN_MODEL 未设置）")
    return out


def _log_capability_failure(route: str, detail: str) -> None:
    """上报失败日志限流：前 CAPABILITY_FAILURE_LOG_FIRST 次逐条打，
    之后每 CAPABILITY_FAILURE_LOG_INTERVAL 秒至多一条（带抑制计数）。
    账本 401/不可达期间 _loop 每分钟重试，不限流会刷屏。"""
    global _CAPABILITY_FAILURES, _CAPABILITY_FAILURE_LOGGED_AT
    with _LOCK:
        _CAPABILITY_FAILURES += 1
        n = _CAPABILITY_FAILURES
        now = time.time()
        if (n <= CAPABILITY_FAILURE_LOG_FIRST
                or now - _CAPABILITY_FAILURE_LOGGED_AT
                >= CAPABILITY_FAILURE_LOG_INTERVAL):
            suppressed = 0 if n <= CAPABILITY_FAILURE_LOG_FIRST \
                else n - CAPABILITY_FAILURE_LOG_FIRST
            _CAPABILITY_FAILURE_LOGGED_AT = now
        else:
            return
    suffix = f"（已抑制 {suppressed} 条同类日志）" if suppressed else ""
    _log.warning("runner 能力上报失败（route=%s，连续第 %d 次）%s: %s",
                 route, n, suffix, detail)


def report_capabilities(timeout: float = 10.0) -> bool:
    """POST /api/v1/runners/{route}/model-capabilities（declared 源）。"""
    global _LAST_CAPABILITY_REPORT, _CAPABILITY_FAILURES
    base = ledger_url()
    if not base:
        return False
    route = ledger_token.get_ledger_token_manager().route
    models = declared_models()
    if not models:
        return False
    url = (base.rstrip("/") + "/api/v1/runners/"
           + urllib.parse.quote(route, safe="") + "/model-capabilities")
    try:
        # v1.6.0：payload 带 backend 字段——各后端分别上报自己的 CLI
        # 原生清单，账本侧按 (runner_id, backend) 归档
        _http_json("POST", url, ledger_token.ledger_headers(),
                   body={"backend": backend_name(), "models": models},
                   timeout=timeout)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError) as e:
        _log_capability_failure(route, str(e))
        return False
    with _LOCK:
        _LAST_CAPABILITY_REPORT = time.time()
        _CAPABILITY_FAILURES = 0
    _log.warning("runner 能力上报完成（route=%s, %d 个 declared 模型）",
                 route, len(models))
    return True


def capability_report_due() -> bool:
    with _LOCK:
        return time.time() - _LAST_CAPABILITY_REPORT >= CAPABILITY_REPORT_INTERVAL


# ---------- 后台线程（启动 + 每日上报 + 定期刷新） ----------

def _loop() -> None:
    report_capabilities()
    while True:
        time.sleep(REFRESH_INTERVAL)
        try:
            refresh_if_due()
        except Exception as e:  # 线程保活，刷新失败不致命
            _log.warning("model-pool 后台刷新异常: %s", e)
        if capability_report_due():
            report_capabilities()


def start_background() -> None:
    """启动池缓存后台线程；未配置账本则静默不启动（本地单机场景）。"""
    global _THREAD
    if not ledger_url():
        return
    if _THREAD and _THREAD.is_alive():
        return
    _THREAD = threading.Thread(target=_loop, name="model-pool-cache",
                               daemon=True)
    _THREAD.start()


def _reset_for_test() -> None:
    global _SNAPSHOT, _LAST_CAPABILITY_REPORT, _THREAD
    global _CAPABILITY_FAILURES, _CAPABILITY_FAILURE_LOGGED_AT
    with _LOCK:
        _SNAPSHOT = None
        _LAST_CAPABILITY_REPORT = 0.0
        _CAPABILITY_FAILURES = 0
        _CAPABILITY_FAILURE_LOGGED_AT = 0.0
    _THREAD = None
