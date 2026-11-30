"""模型池缓存（pool-ledger，2026-11-30）：账本 model-pool 是本 realm
允许集的真源，桥侧缓存 + revision 比对省流量。

- GET {ledger}/api/v1/model-pool（client token 按 token 绑定 realm 强制
  过滤，桥不传 realm_id；backend 参数声明本桥引擎名，便于账本侧区分）
- 校验口径（授权=严格）：显式 model 必须 ∈ 允许集，否则 MODEL_NOT_ALLOWED；
  空 model 不干预（走默认链）。
- 宽容过渡（tighten-later）：账本未配置或不可达时——有缓存用最后缓存；
  无缓存则放行并 warn。池全量落地运营后应改为无缓存即拒绝。
- 能力上报（declared 源）：POST /api/v1/runners/{runner_id}/
  model-capabilities，runner_id=桥 route 名；启动 + 每日一次。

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
#            "models": list[dict], "fetched_at": float}
_SNAPSHOT: dict | None = None
_LAST_CAPABILITY_REPORT = 0.0
_THREAD: threading.Thread | None = None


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
    models = [m.get("model_id", "") for m in data.get("models") or []]
    return {
        "revision": data.get("revision"),
        "default_model": data.get("default_model") or "",
        "allowed": {m for m in models if m},
        "models": data.get("models") or [],
        "fetched_at": time.time(),
    }


def refresh_if_due(max_age: float = REFRESH_INTERVAL,
                   timeout: float = 10.0) -> dict | None:
    """按需刷新：缓存未过期直接回；过期则重拉（revision 相同则仅续期）。"""
    global _SNAPSHOT
    if not ledger_url():
        return None  # 本地单机未配账本：静默放行，不刷 warn
    with _LOCK:
        if _SNAPSHOT and time.time() - _SNAPSHOT["fetched_at"] < max_age:
            return _SNAPSHOT
    fresh = _fetch_pool(backend_name())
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


def backend_name() -> str:
    from . import backend
    return backend.BACKEND


def check_model_allowed(model: str) -> tuple[bool, str]:
    """显式 model ∈ 允许集校验。空 model 不干预（走默认链）。

    返回 (allowed, 错误 msg)；allowed=False 时 msg 含 MODEL_NOT_ALLOWED。
    """
    model = (model or "").strip()
    if not model:
        return True, ""
    snap = refresh_if_due()
    if snap is None:
        # tighten-later：账本未配置/不可达且无缓存 → 放行（宽容过渡）
        return True, ""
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


def default_model() -> str:
    snap = refresh_if_due()
    return (snap or {}).get("default_model", "")


# ---------- 能力上报（declared 源；runner_id=桥 route 名） ----------

def declared_models() -> list[dict]:
    """本桥 backend 的 /models 清单 → 上报条目（source=declared）。"""
    from . import backend
    try:
        if backend.is_codex():
            items = __import__("asyncio").run(backend.list_models())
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
    return out


def report_capabilities(timeout: float = 10.0) -> bool:
    """POST /api/v1/runners/{route}/model-capabilities（declared 源）。"""
    global _LAST_CAPABILITY_REPORT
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
        _http_json("POST", url, ledger_token.ledger_headers(),
                   body={"models": models}, timeout=timeout)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError) as e:
        _log.warning("runner 能力上报失败（route=%s）: %s", route, e)
        return False
    with _LOCK:
        _LAST_CAPABILITY_REPORT = time.time()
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
    with _LOCK:
        _SNAPSHOT = None
        _LAST_CAPABILITY_REPORT = 0.0
    _THREAD = None
