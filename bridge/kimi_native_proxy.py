"""native 会话续聊代理：转发到 kimi-code 原生 HTTP 服务（kimi-native-proxy-01）。

背景（2026-11-27 owner e2e 实证定案）：SDK 会话与 native 会话格式不同构
（SDK：share/sessions/<cwd哈希>/<sid>/context.jsonl；native：
~/.kimi-code/sessions/wd_<哈希>_<随机>/<sid>/agents/main/wire.jsonl），
Session.resume(native ID) 在 SDK 布局下找不到 → 静默创建 7 行空壳
（零历史）。同店符号链接救不了格式鸿沟。结论：SDK resume 只适用于
SDK 自建（origin=bridge）会话；native 会话续聊的正解是代理转发原生
服务——原生服务拥有会话与格式，续聊天经地义。

原生服务事实（2026-11-27 实测，kimi-code CLI 2.7.2）：
- 实例登记：~/.kimi-code/server/instances/<id>.json 记录
  {pid, host, port, product:"kimi-code-cli"}——服务绑定地址以登记为准
  （本机实测绑 tailscale IP 100.73.220.23:58627，loopback 127.0.0.1
  不监听），故 base URL 从实例登记解析，loopback 为兜底；
- 鉴权：Authorization: Bearer <~/.kimi-code/server.token>（无 token
  40101 Unauthorized，实测）；
- 端点与桥同构：POST /api/v1/sessions/{sid}/prompts 收
  {content:[...], model?:string(≥1字符), permission_mode?:
  "manual"|"yolo"|"auto"}，成功回 {code:0, data:{prompt_id, status:
  "running", ...}}；GET .../prompts、POST .../prompts:steer 同族存在；
- 续聊效果实测：prompt 落 native 会话 agents/main/wire.jsonl 同文件
  追加新 turn（含原生格式记录），不产生新目录/空壳。
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger("uvicorn")

# 原生服务默认端口（kimi-code CLI 自带 HTTP API；实例登记缺失时兜底）
DEFAULT_PORT = 58627
# 转发超时：原生服务收到 prompt 即回（status:running，turn 异步跑），
# 正常应秒回；20s 覆盖排队/慢盘，超时按 503 明确报错（绝不回落 SDK 空壳）
TIMEOUT = float(os.environ.get("KIMI_NATIVE_PROXY_TIMEOUT", "20"))

_base_cache: tuple[float, str] = (0.0, "")
_BASE_TTL = 5.0  # 秒；实例重启换绑时尽快跟上


class NativeProxyError(Exception):
    """原生服务不可达/超时/5xx。status=None 表示连接层失败（未拿到 HTTP 响应）。"""

    def __init__(self, status: int | None, body: bytes = b"", detail: str = ""):
        self.status = status
        self.body = body
        self.detail = detail
        super().__init__(detail or f"native proxy error status={status}")


def _kimi_home() -> Path:
    """延迟解析：测试可 monkeypatch。"""
    return Path.home() / ".kimi-code"


def _load_token() -> str:
    """原生服务 Bearer token（依据：~/.kimi-code/server.token，0600，
    2026-11-27 实测无 token 40101、带 token 200）。"""
    try:
        return (_kimi_home() / "server.token").read_text(
            encoding="utf-8").strip()
    except OSError:
        return ""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _instance_base() -> str:
    """从 ~/.kimi-code/server/instances/*.json 解析存活实例的 base URL。

    取 heartbeat_at 最新的存活实例（pid 存活）；无登记回默认 loopback。
    """
    inst_dir = _kimi_home() / "server" / "instances"
    best: tuple[float, str] = (0.0, "")
    try:
        files = list(inst_dir.glob("*.json"))
    except OSError:
        files = []
    for f in files:
        try:
            info = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except (json.JSONDecodeError, OSError):
            continue
        if info.get("product") not in (None, "kimi-code-cli"):
            continue
        if not _pid_alive(int(info.get("pid") or 0)):
            continue
        host = str(info.get("host") or "127.0.0.1")
        port = int(info.get("port") or DEFAULT_PORT)
        hb = float(info.get("heartbeat_at") or 0)
        if hb >= best[0]:
            best = (hb, f"http://{host}:{port}")
    return best[1] or f"http://127.0.0.1:{DEFAULT_PORT}"


def base_url() -> str:
    """原生服务 base URL：env KIMI_NATIVE_BASE_URL 优先，其次实例登记
    （5s TTL 缓存），最后 loopback 兜底。"""
    global _base_cache
    env = os.environ.get("KIMI_NATIVE_BASE_URL", "").strip()
    if env:
        return env.rstrip("/")
    now = time.time()
    if now - _base_cache[0] < _BASE_TTL and _base_cache[1]:
        return _base_cache[1]
    base = _instance_base()
    _base_cache = (now, base)
    return base


def _request(method: str, path: str, payload: dict | None = None,
             timeout: float = TIMEOUT) -> tuple[int, bytes]:
    """发原生服务请求。返回 (http_status, body)；连接层失败抛 NativeProxyError。"""
    url = base_url() + path
    headers = {"Accept": "application/json"}
    token = _load_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        # HTTP 层错误（4xx/5xx）：拿到响应，状态透传给调用方判定
        try:
            body = e.read()
        except OSError:
            body = b""
        return e.code, body
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise NativeProxyError(None, detail=f"原生服务不可达: {e}") from e


def get_session(session_id: str) -> dict | None:
    """原生服务上存在该会话 → 返回会话 dict；不存在/服务不可达 → None。

    用于 origin 判定的补充证据（bridge_meta 未打标的原生存量会话，
    native 档案扫描也找不到时，问原生服务本身）。
    """
    try:
        status, body = _request("GET", f"/api/v1/sessions/{session_id}",
                                timeout=5.0)
    except NativeProxyError:
        return None
    if status != 200:
        return None
    try:
        d = json.loads(body)
    except json.JSONDecodeError:
        return None
    data = d.get("data")
    return data if isinstance(data, dict) and data.get("id") else None


def _to_native_content(content: list) -> list:
    """桥方言 → 原生方言：image 块 source.type=base64 改 source.kind=base64。

    原生 schema 只认 source.kind（kind=base64 实测 code:0；type=base64 被
    40001 'content.N.source.kind: Invalid input' 拒——HTTP 200 包错误码，
    2026-11-29 图片'服务端已丢弃'事故根因之一）。其余块原样透传。
    """
    out = []
    for b in content:
        if (isinstance(b, dict) and b.get("type") == "image"
                and isinstance(b.get("source"), dict)
                and b["source"].get("type") == "base64"):
            src = b["source"]
            nb = dict(b)
            nb["source"] = {"kind": "base64",
                            "media_type": src.get("media_type") or "image/png",
                            "data": src.get("data") or ""}
            out.append(nb)
        else:
            out.append(b)
    return out


def send_prompt(session_id: str, content: list, model: str = "",
                permission_mode: str = "") -> tuple[int, dict]:
    """转发 prompt 到原生服务。返回 (http_status, 原生响应 JSON dict)。

    - 2xx 且 code==0：原生已受理（data.status=running/queued），原样回传；
    - 原生 4xx/5xx、连接失败、超时、**HTTP 200 但 code!=0**（原生把参数
      校验错误包成 200+错误码，图片方言事故实证）：抛 NativeProxyError
      （调用方转 503/透传，绝不假成功——假成功=app 端'服务端已丢弃'）。
    """
    model = (model or "").strip()
    # MODEL-ALIAS 2026-12-07：账本模型池路由别名（auto:kimi/auto:claude/
    # auto:codex 等，model-pool 的 kimi:auto:kimi 即此）是账本/网关层概念，
    # 原生 config.toml 不识别。native 会话存 model=auto:*，此前被原样转发
    # 导致原生 50202 "Model 'auto:kimi' is not configured"（owner 实测）。
    # 别名剥掉后不传 model → 原生用其默认路由（正确行为）；真名
    # （kimi-code/k3、kimi-for-coding 等）原样透传。
    if model and model.startswith("auto:"):
        model = ""
    payload: dict = {"content": _to_native_content(content)}
    if model:  # 原生 schema：model 需 ≥1 字符，空串被 40001 拒（实测）
        payload["model"] = model
    if permission_mode:
        payload["permission_mode"] = permission_mode
    status, body = _request(
        "POST", f"/api/v1/sessions/{session_id}/prompts", payload)
    try:
        parsed = json.loads(body) if body else {}
    except json.JSONDecodeError:
        parsed = {}
    if status >= 500:
        raise NativeProxyError(status, body, f"原生服务 {status}")
    if status >= 400:
        # 原生 4xx（如 40001 参数校验）：包装后由调用方决定透传形态
        err = NativeProxyError(status, body,
                               parsed.get("msg") or f"原生服务 {status}")
        err.parsed = parsed  # type: ignore[attr-defined]
        raise err
    # HTTP 200 但业务错误码非 0：同样按拒绝处理（原生 200 包错误的实证）
    if isinstance(parsed, dict) and parsed.get("code") not in (0, None):
        err = NativeProxyError(200, body,
                               parsed.get("msg") or "原生服务业务错误")
        err.parsed = parsed  # type: ignore[attr-defined]
        raise err
    return status, parsed


def steer_prompts(session_id: str, prompt_ids: list) -> tuple[int, dict]:
    """转发 steer 到原生服务 POST /api/v1/sessions/{sid}/prompts:steer。

    返回 (http_status, 原生响应 JSON dict)。错误语义与 send_prompt 一致：
    原生 5xx、连接失败、HTTP 200 但 code!=0 均抛 NativeProxyError（绝不
    假成功）；4xx 包装后由调用方透传原生 msg。
    """
    status, body = _request(
        "POST", f"/api/v1/sessions/{session_id}/prompts:steer",
        {"prompt_ids": list(prompt_ids)})
    try:
        parsed = json.loads(body) if body else {}
    except json.JSONDecodeError:
        parsed = {}
    if status >= 500:
        raise NativeProxyError(status, body, f"原生服务 {status}")
    if status >= 400:
        err = NativeProxyError(status, body,
                               parsed.get("msg") or f"原生服务 {status}")
        err.parsed = parsed  # type: ignore[attr-defined]
        raise err
    if isinstance(parsed, dict) and parsed.get("code") not in (0, None):
        err = NativeProxyError(200, body,
                               parsed.get("msg") or "原生服务业务错误")
        err.parsed = parsed  # type: ignore[attr-defined]
        raise err
    return status, parsed


def cancel_session(session_id: str) -> tuple[int, dict]:
    """转发取消到原生服务 POST /api/v1/sessions/{sid}:cancel。

    kimi-code CLI 2.7.0+ 端点；老版本无 :cancel（404）时回退 :abort
    （与 app 端 Api.isRouteUnsupported 回退语义一致）。错误语义与
    steer_prompts 一致：5xx / 连接失败 / 200 包错误码抛 NativeProxyError。
    """
    status, body = _request(
        "POST", f"/api/v1/sessions/{session_id}:cancel", {})
    if status == 404:
        # 老版本 CLI 无 :cancel 端点 → 回退 :abort
        status, body = _request(
            "POST", f"/api/v1/sessions/{session_id}:abort", {})
    try:
        parsed = json.loads(body) if body else {}
    except json.JSONDecodeError:
        parsed = {}
    if status >= 500:
        raise NativeProxyError(status, body, f"原生服务 {status}")
    if status >= 400:
        err = NativeProxyError(status, body,
                               parsed.get("msg") or f"原生服务 {status}")
        err.parsed = parsed  # type: ignore[attr-defined]
        raise err
    if isinstance(parsed, dict) and parsed.get("code") not in (0, None):
        err = NativeProxyError(200, body,
                               parsed.get("msg") or "原生服务业务错误")
        err.parsed = parsed  # type: ignore[attr-defined]
        raise err
    return status, parsed


def _checked(status: int, body: bytes) -> tuple[int, dict]:
    """统一错误语义（与 send_prompt/steer_prompts/cancel_session 一致）：
    5xx / 4xx / HTTP 200 包业务错误码（code!=0，原生实测一律 200 包错误）
    均抛 NativeProxyError（带 parsed 供调用方透传原生 code/msg）。"""
    try:
        parsed = json.loads(body) if body else {}
    except json.JSONDecodeError:
        parsed = {}
    if status >= 500:
        raise NativeProxyError(status, body, f"原生服务 {status}")
    if status >= 400:
        err = NativeProxyError(status, body,
                               parsed.get("msg") or f"原生服务 {status}")
        err.parsed = parsed  # type: ignore[attr-defined]
        raise err
    if isinstance(parsed, dict) and parsed.get("code") not in (0, None):
        err = NativeProxyError(200, body,
                               parsed.get("msg") or "原生服务业务错误")
        err.parsed = parsed  # type: ignore[attr-defined]
        raise err
    return status, parsed


def run_session_action(session_id: str, action: str,
                       payload: dict | None = None) -> tuple[int, dict]:
    """转发会话动作到原生服务 POST /api/v1/sessions/{sid}:{action}。

    NATIVE-ACTIONS 2026-12-07（openapi + 探针会话实测，CLI 2.7.x）：
    - :compact 支持——成功 wire.jsonl 落 full_compaction.begin/complete +
      context.apply_compaction；空历史回 200 包 40910"No messages to
      compact"；
    - :fork 支持——data 即新会话 dict（含新 id）；
    - :undo 支持但只收 turn_id（桥 count 语义由调用方映射）；越过
      compaction 边界回 200 包 40911；
    - :archive 支持（archived:true）；恢复走集合端点 /sessions:restore；
    - :delete 是**硬删除**（会话直接 40401，:restore 救不回）——与桥
      :delete 软删除语义不同构，禁止经本函数转发 delete；
    - 另有 :cancel/:reload/:takeover/:wait（:cancel 见 cancel_session）。
    """
    status, body = _request(
        "POST", f"/api/v1/sessions/{session_id}:{action}", payload or {})
    return _checked(status, body)


def restore_sessions(session_ids: list) -> tuple[int, dict]:
    """原生恢复（解除归档）POST /api/v1/sessions:restore {ids}。

    实测幂等（未归档会话 ok:true）；逐项结果里 ok:false（如会话原生侧
    已不存在 40401）折叠为 NativeProxyError 透传该项 code/message——
    绝不把逐项失败当整体成功。
    """
    status, body = _request("POST", "/api/v1/sessions:restore",
                            {"ids": list(session_ids)})
    status, parsed = _checked(status, body)
    results = ((parsed.get("data") or {}).get("results")) or []
    for item in results:
        if isinstance(item, dict) and item.get("ok") is False:
            error = item.get("error") or {}
            err = NativeProxyError(
                200, body,
                error.get("message") or "原生 restore 单项失败")
            err.parsed = {"code": error.get("code"),  # type: ignore[attr-defined]
                          "msg": error.get("message") or ""}
            raise err
    return status, parsed


def list_turns(session_id: str, page_size: int = 200) -> list:
    """原生 turn 列表（最新页，时间正序，实测默认即最新页）。

    用于桥 :undo 的 count → 原生 turn_id 映射（原生 :undo 只收 turn_id）。
    失败抛 NativeProxyError（调用方按代理错误语义映射，绝不假成功）。
    """
    status, body = _request(
        "GET",
        f"/api/v1/sessions/{session_id}/agents/main/turns"
        f"?page_size={min(max(int(page_size), 1), 200)}",
        timeout=10.0)
    _status, parsed = _checked(status, body)
    return ((parsed.get("data") or {}).get("turns")) or []


def list_agent_turns(session_id: str, agent_id: str, page_size: int = 50,
                     before_ordinal: int = 0) -> dict:
    """原生 GET /sessions/{sid}/agents/{agent_id}/turns（只读，含子代理）。

    成功返回原生 `data`（`{turns, has_more}`，可能附 `meta` 等字段）；
    不可达 / 非 2xx / HTTP 200 包错误码均抛 NativeProxyError（调用方映射，
    绝不假成功）。原生响应无 data.turns 时归一为空页。
    """
    from urllib.parse import quote
    q = f"?page_size={min(max(int(page_size), 1), 200)}"
    if before_ordinal and int(before_ordinal) > 0:
        q += f"&before_ordinal={int(before_ordinal)}"
    path = (f"/api/v1/sessions/{quote(session_id, safe='')}"
            f"/agents/{quote(agent_id, safe='')}/turns{q}")
    status, body = _request("GET", path, timeout=10.0)
    _status, parsed = _checked(status, body)
    data = parsed.get("data")
    if not isinstance(data, dict):
        return {"turns": [], "has_more": False}
    out = dict(data)
    if not isinstance(out.get("turns"), list):
        out["turns"] = []
    out["has_more"] = bool(out.get("has_more", False))
    return out


_states_cache: tuple[float, dict] = (0.0, {})
_STATES_TTL = 2.0  # 秒；双端轮询列表时防抖，原生侧代价一次本地 HTTP


def list_session_states() -> dict:
    """原生服务全量会话的 {sid: {activity, pending_interaction}}。

    背景（2026-11-27 owner 实证）：桥 registry 只看得见桥自己发起的
    turn，native 会话的忙闲由原生服务持有——列表端点批量合并此表，
    修复 app 对话列表"运行中"标识缺失（双端显示"空闲"）。
    原生列表项实测含 activity("turn"/"idle") 与 pending_interaction。
    失败（不可达/非 200/坏 JSON）回旧缓存，兜底空表——绝不拖垮列表。
    """
    global _states_cache
    now = time.time()
    if now - _states_cache[0] < _STATES_TTL:
        return _states_cache[1]
    try:
        status, body = _request("GET", "/api/v1/sessions", timeout=5.0)
    except NativeProxyError:
        return _states_cache[1]
    if status != 200:
        return _states_cache[1]
    try:
        items = (json.loads(body).get("data") or {}).get("items") or []
    except json.JSONDecodeError:
        return _states_cache[1]
    states = {
        it["id"]: {
            "activity": it.get("activity") or "",
            "pending_interaction": it.get("pending_interaction") or "none",
        }
        for it in items if it.get("id")
    }
    _states_cache = (now, states)
    return states


def list_interactions(session_id: str) -> list:
    """原生服务的 pending interactions（审批+问答）。失败回 []。

    2026-11-28：native 会话待审批在 app 不可见根治——桥 interactions
    端点只查 registry（native 会话无档恒空），原生持有的待审批/待选择
    卡片双端 app 完全看不到（owner 实证 75a4a89e 审批卡死等）。
    """
    try:
        status, body = _request(
            "GET",
            f"/api/v1/sessions/{session_id}/interactions?status=pending",
            timeout=5.0)
    except NativeProxyError:
        return []
    if status != 200:
        return []
    try:
        return (json.loads(body).get("data") or {}).get("items") or []
    except json.JSONDecodeError:
        return []


def respond_interaction(session_id: str, interaction_id: str,
                        payload: dict) -> tuple[int, dict]:
    """应答原生 pending interaction。返回 (http_status, resp_json)；
    连接失败 (0, {...})。"""
    try:
        status, body = _request(
            "POST",
            f"/api/v1/sessions/{session_id}/interactions/{interaction_id}",
            payload, timeout=10.0)
    except NativeProxyError as e:
        return 0, {"error": e.detail}
    try:
        return status, (json.loads(body) if body else {})
    except json.JSONDecodeError:
        return status, {}


def get_prompts(session_id: str) -> tuple[int, dict]:
    """原生服务的 prompt 队列状态（{active, queued}）。失败回 (0, {})。"""
    try:
        status, body = _request(
            "GET", f"/api/v1/sessions/{session_id}/prompts", timeout=5.0)
    except NativeProxyError:
        return 0, {}
    try:
        return status, (json.loads(body) if body else {})
    except json.JSONDecodeError:
        return status, {}


def invalidate() -> None:
    """测试/调试用：清 base URL 缓存。"""
    global _base_cache
    _base_cache = (0.0, "")
