"""WS /api/v1/ws：实现 kimi web 实测契约（见 WsClient.kt 注释）。

握手：Bearer → server_hello → client_hello → ack → subscribe_v2 → ack
→ transcript.reset（快照+帧回放）→ transcript.ops 流式
心跳：每 10s 服务端 ping(nonce)，客户端回 pong。

订阅协议 v2（cursor-based replay，AND-RT-01，向后兼容为硬约束）：
- 客户端发 subscribe_v3{session_id, after_seq?}（after_seq 缺省=从最新开始）。
- 服务端应答 subscribed{replay_from, high_watermark, live_turn_supported,
  replay_supported, cursor}，随后补发 after_seq+1..high_watermark 的
  transcript.op / session.event 帧，再进入持续推送。
- 每会话事件统一单调 seq（turn 事件与状态事件同一序列），服务端维护
  high_watermark 与环形事件日志；cursor 超出保留期回
  snapshot_required{latest_seq}，客户端走 HTTP 快照后从 latest_seq 续订。
- 原子性：订阅确认前同步捕获 watermark/回放集；回放期间新事件进 per-sub
  outbox，回放发送完毕先 flush outbox 再置 live，无竞态窗口。
- delta 合并：turn 运行中字符级 append 以 150ms 窗口按帧合并后进事件日志
  （持久化累计文本快照由 Translator 全量帧 + transcript.reset 提供，
  重连不重放逐字符）。
- 旧版 subscribe_v2 客户端行为完全不变。
"""
from __future__ import annotations

import asyncio
import json
import uuid
from collections import defaultdict, deque

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from . import authz
from .config import load_token

router = APIRouter()

REPLAY_WINDOW = 500          # 事件日志保留条数（超出走 snapshot_required）
DELTA_MERGE_MS = 0.150       # 字符级 delta 合并窗口（100~250ms 取中）


class SessionEventLog:
    """每会话：单调 seq + 环形事件日志 + high_watermark。"""

    def __init__(self):
        self.seq = 0
        self.high_watermark = 0
        self.events: deque[dict] = deque(maxlen=REPLAY_WINDOW)

    def append(self, envelope: dict) -> dict:
        self.seq += 1
        self.high_watermark = self.seq
        env = dict(envelope)
        env["seq"] = self.seq
        env["event_id"] = f"{env['session_id']}:{self.seq}"
        self.events.append(env)
        return env

    def replay(self, after_seq: int) -> list[dict] | None:
        """after_seq 之后的事件；None=cursor 超窗需快照。"""
        if after_seq >= self.high_watermark:
            return []
        if not self.events or after_seq < self.events[0]["seq"] - 1:
            return None
        return [e for e in self.events if e["seq"] > after_seq]


class Sub:
    """一条订阅连接：v2 直通；v3 带游标与回放 outbox。"""

    def __init__(self, ws: WebSocket, mode: str):
        self.ws = ws
        self.mode = mode           # "v2" | "v3"
        self.cursor = 0            # v3：已确认送达的事件 seq
        self.live = True           # v3：False 时广播只进 outbox（回放未完成）
        self.outbox: list[dict] = []
        self.status_sent: dict = {}


class DeltaCoalescer:
    """turn 运行中把字符级 append 按帧 150ms 窗口合并。

    合并规则：同 frameId 的连续 append 合成一条（offset=首条 offset，
    text 顺序拼接）；期间出现任何非 append op 先 flush 保序。
    """

    def __init__(self, sink):
        self.sink = sink               # async (ops: list[dict]) -> None
        self.pending: dict[str, dict] = {}   # frame_id → {offset, text}
        self.order: list[str] = []
        self._task: asyncio.Task | None = None

    def feed(self, ops: list[dict]) -> None:
        flush_others = []
        for op in ops:
            if op.get("op") == "append":
                fid = (op.get("target") or {}).get("frameId", "")
                cur = self.pending.get(fid)
                if cur is None:
                    self.pending[fid] = {"offset": op.get("offset", 0),
                                         "text": op.get("text", "")}
                    self.order.append(fid)
                else:
                    cur["text"] += op.get("text", "")
            else:
                flush_others.append(op)
        if flush_others:
            self._drain_pending(flush_others)
        if self.pending and self._task is None:
            self._task = asyncio.create_task(self._flush_later())

    def _drain_pending(self, head_ops: list[dict]) -> None:
        merged = head_ops
        for fid in self.order:
            cur = self.pending.pop(fid)
            merged.append({"op": "append",
                           "target": {"type": "frame", "frameId": fid},
                           "offset": cur["offset"], "text": cur["text"]})
        self.order.clear()
        if merged:
            asyncio.create_task(self._emit(merged))

    def _drain_pending_sync(self) -> list[dict]:
        merged = []
        for fid in self.order:
            cur = self.pending.pop(fid)
            merged.append({"op": "append",
                           "target": {"type": "frame", "frameId": fid},
                           "offset": cur["offset"], "text": cur["text"]})
        self.order.clear()
        return merged

    async def _flush_later(self) -> None:
        await asyncio.sleep(DELTA_MERGE_MS)
        self._task = None
        merged = self._drain_pending_sync()
        if merged:
            await self._emit(merged)

    async def _emit(self, ops: list[dict]) -> None:
        try:
            await self.sink(ops)
        except Exception:
            pass


class WsHub:
    """session_id → 订阅连接集；广播 ops/meta/work_changed。

    广播入口先经 DeltaCoalescer 合并字符级 delta，再统一编号入库，
    按 sub.mode 分发（v2 直通旧帧；v3 发带 seq/event_id 的新帧）。
    """

    def __init__(self):
        self.subs: dict[str, list[Sub]] = defaultdict(list)
        self.sessions: dict[str, "object"] = {}  # session_id → ClaudeSession
        self.logs: dict[str, SessionEventLog] = defaultdict(SessionEventLog)
        self._coalescers: dict[str, DeltaCoalescer] = {}

    # ---- 广播入口（claude_proc 调用）----
    async def broadcast_ops(self, session_id: str, ops: list[dict]) -> None:
        if not ops:
            # 空列表仅作 WS 活跃触发（claude_proc 语义），v2 直通
            await self._send(session_id,
                             {"type": "transcript.ops", "payload": {"ops": []}})
            return
        c = self._coalescers.get(session_id)
        if c is None:
            c = DeltaCoalescer(lambda o: self.publish_ops(session_id, o))
            self._coalescers[session_id] = c
        c.feed(ops)

    async def publish_ops(self, session_id: str, ops: list[dict]) -> None:
        log = self.logs[session_id]
        envelopes = []
        for op in ops:
            turn_id = op.get("turnId") or (op.get("turn") or {}).get("turnId") or "current"
            env = log.append({"session_id": session_id, "type": "transcript.op",
                              "turn_id": turn_id, "op": op})
            envelopes.append(env)
        await self._dispatch(session_id, envelopes)

    async def broadcast_session_ops(self, session_id: str,
                                   ops: list[dict]) -> None:
        """Operation 基础设施专用：为每个 op 分配持久化 sequence 后走
        transcript.op 管道（旧协议 v2 由 _send_legacy 包成
        {"type":"transcript.ops","payload":{"ops":[...]}}）。"""
        if not ops:
            return
        from . import operation_manager
        seq_ops = []
        for op in ops:
            item = dict(op)
            if "sequence" not in item:
                item["sequence"] = operation_manager.op_manager.next_sequence(
                    session_id)
            seq_ops.append(item)
        await self.publish_ops(session_id, seq_ops)

    async def broadcast_meta(self, session_id: str, meta: dict) -> None:
        agent: dict = {}
        if "phase" in meta:
            agent["phase"] = meta["phase"]
        usage = meta.get("usage") or {}
        tokens = (usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
                  + usage.get("cache_creation_input_tokens", 0)
                  + usage.get("total_tokens", 0))  # codex 后端给 total_tokens
        if tokens:
            agent["contextTokens"] = tokens
        if not agent:
            return
        await self.publish_ops(session_id,
                               [{"op": "meta.merge", "meta": {"agent": agent}}])

    async def work_changed(self, session_id: str, busy: bool) -> None:
        log = self.logs[session_id]
        env = log.append({"session_id": session_id, "type": "session.event",
                          "turn_id": "current",
                          "op": {"op": "work.changed", "busy": busy}})
        await self._dispatch(session_id, [env])

    # ---- 分发 ----
    async def _dispatch(self, session_id: str, envelopes: list[dict]) -> None:
        for sub in list(self.subs.get(session_id, ())):
            if sub.mode == "v2":
                await self._send_legacy(sub, envelopes)
            elif sub.live:
                await self._send_env(sub, envelopes)
            else:
                sub.outbox.extend(envelopes)

    async def _send_legacy(self, sub: Sub, envelopes: list[dict]) -> None:
        # 硬约束：v2 帧形完全不变——同一批 transcript.op 合并为一个
        # transcript.ops 批帧；session.event 仍是独立 work_changed 帧。
        ops = [env["op"] for env in envelopes if env["type"] == "transcript.op"]
        if ops:
            await self._push(sub.ws, {"type": "transcript.ops", "payload": {"ops": ops}})
        for env in envelopes:
            if env["type"] == "session.event":
                await self._push(sub.ws, {"type": "event.session.work_changed",
                                          "payload": {"busy": env["op"].get("busy")}})

    async def _send_env(self, sub: Sub, envelopes: list[dict]) -> None:
        for env in envelopes:
            await self._push(sub.ws, env)

    async def _push(self, ws: WebSocket, msg: dict | list[dict]) -> None:
        payload = json.dumps(msg, ensure_ascii=False)
        try:
            await ws.send_text(payload)
        except Exception:
            self._drop(ws)

    def _drop(self, ws: WebSocket) -> None:
        for subs in self.subs.values():
            subs[:] = [s for s in subs if s.ws is not ws]

    async def _send(self, session_id: str, msg: dict) -> None:
        dead = []
        for sub in list(self.subs.get(session_id, ())):
            try:
                await sub.ws.send_text(json.dumps(msg, ensure_ascii=False))
            except Exception:
                dead.append(sub)
        for sub in dead:
            self._drop(sub.ws)


hub = WsHub()


@router.websocket("/api/v1/ws")
async def ws_endpoint(ws: WebSocket):
    # 鉴权（握手头）：静态桥 token 或 active 设备 token。
    auth = ws.headers.get("Authorization", "")
    static_auth = f"Bearer {load_token()}"
    device_token = ws.headers.get("X-Device-Key", "")
    bearer_token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
    authenticated = auth == static_auth
    if not authenticated:
        actor = authz.actor_for_device_token(device_token or bearer_token)
        authenticated = actor is not None and actor[1].rank >= authz.Role.VIEWER.rank
    if not authenticated:
        await ws.close(code=4401)
        return
    await ws.accept()
    await ws.send_text(json.dumps({"type": "server_hello", "payload": {}}))

    subs: list[Sub] = []
    ping_task = asyncio.create_task(_pinger(ws))
    try:
        while True:
            msg = json.loads((await ws.receive_text()))
            mtype = msg.get("type")
            if mtype == "pong":
                continue
            if mtype == "client_hello":
                await ws.send_text(json.dumps(
                    {"type": "ack", "id": msg.get("id"), "code": 0}))
            elif mtype == "subscribe_v2":
                payload = msg.get("payload") or {}
                session_id = payload.get("session_id", "")
                sub = Sub(ws, "v2")
                hub.subs[session_id].append(sub)
                subs.append(sub)
                await ws.send_text(json.dumps(
                    {"type": "ack", "id": msg.get("id"), "code": 0}))
                _ensure_native_subscribed(session_id)
                await _send_reset(ws, session_id)
            elif mtype == "subscribe_v3":
                session_id = (msg.get("payload") or {}).get("session_id", "")
                after_seq = (msg.get("payload") or {}).get("after_seq")
                sub = Sub(ws, "v3")
                hub.subs[session_id].append(sub)
                subs.append(sub)
                await _handle_subscribe_v3(ws, sub, session_id, after_seq)
    except (WebSocketDisconnect, RuntimeError, json.JSONDecodeError):
        pass
    finally:
        ping_task.cancel()
        for sub in subs:
            hub._drop(sub.ws)


async def _handle_subscribe_v3(ws: WebSocket, sub: Sub, session_id: str,
                               after_seq: int | None) -> None:
    """原子握手：捕获回放集+watermark → 应答 subscribed → 补发 → flush outbox → live。"""
    log = hub.logs[session_id]
    if after_seq is None:
        replay: list[dict] = []
        replay_from = log.high_watermark
    else:
        events = log.replay(int(after_seq))
        if events is None:  # cursor 超出保留期
            await ws.send_text(json.dumps(
                {"type": "snapshot_required", "session_id": session_id,
                 "latest_seq": log.high_watermark}, ensure_ascii=False))
            return
        replay = events
        replay_from = int(after_seq)
    _ensure_native_subscribed(session_id)
    sub.cursor = log.high_watermark
    sub.live = False  # 回放期间广播只进 outbox（无竞态窗口）
    await ws.send_text(json.dumps(
        {"type": "subscribed", "session_id": session_id,
         "payload": {"replay_from": replay_from,
                     "high_watermark": log.high_watermark,
                     "cursor": log.high_watermark,
                     "live_turn_supported": True,
                     "replay_supported": True}}, ensure_ascii=False))
    if replay:
        for env in replay:
            await ws.send_text(json.dumps(env, ensure_ascii=False))
    sub.cursor = log.high_watermark
    outbox, sub.outbox = sub.outbox, []
    if outbox:
        for env in outbox:
            await ws.send_text(json.dumps(env, ensure_ascii=False))
    sub.live = True
    await _send_session_status(ws, session_id)


async def _pinger(ws: WebSocket) -> None:
    try:
        while True:
            await asyncio.sleep(10)
            await ws.send_text(json.dumps(
                {"type": "ping", "payload": {"nonce": uuid.uuid4().hex[:8]}}))
    except Exception:
        return


async def _send_reset(ws: WebSocket, session_id: str) -> None:
    """transcript.reset：快照 meta + 最近帧回放（超越 kimi 服务端的 v0.37.2 缺陷）。"""
    sess = hub.sessions.get(session_id)
    frames = sess.translator.snapshot_frames() if sess else []
    busy = sess.busy if sess else False
    if not busy and sess is None:
        # NATIVE-BUSY：kimi native 会话非桥启动，不在 hub.sessions——忙闲
        # 真源是原生 activity，与列表端点/session_info/list_prompts 同源
        # （api_sessions NATIVE-BUSY）。否则进入已在运行的 native 会话时
        # reset 快照恒报 ended，客户端 onPhase 把侧栏带入的 busy 误清，
        # 「工作中」永不亮；watcher 只广播翻面，已在跑的 turn 无翻面事件
        # 可补救（owner 2026-12-07 主控会话实测）。list_session_states
        # 自带 2s TTL 缓存，订阅路径代价可忽略。
        from . import backend as _backend
        if _backend.is_kimi():
            from . import kimi_native_proxy as _knp
            try:
                _st = (await asyncio.to_thread(_knp.list_session_states)).get(session_id) or {}
                _act = _st.get("activity") or ""
                busy = bool(_act) and _act != "idle"
            except Exception:
                busy = False
    phase = {"kind": "running" if busy else "ended", "stream": ""}
    log = hub.logs[session_id]
    payload = {
        "agent_id": "main",
        "snapshot_seq": log.high_watermark,
        "snapshot": {"meta": {"agent": {"phase": phase}}, "frames": frames},
    }
    await ws.send_text(json.dumps({"type": "transcript.reset", "payload": payload},
                                  ensure_ascii=False))
    await _send_operation_snapshot(ws, session_id)
    await _send_session_status(ws, session_id)


async def _send_operation_snapshot(ws: WebSocket, session_id: str) -> None:
    """reset 后补发未终结 operation + 最新 session.status/context.usage。

    不改变 transcript.reset 原字段（test_ws_reset_native_busy 硬约束），
    仅在其后追加一条 transcript.ops（P0 三个新 op 统一走该批帧）。
    """
    try:
        from . import operation_manager
        snap = operation_manager.op_manager.get_latest_session_snapshot(session_id)
    except Exception:
        return
    ops = list(snap.get("operations") or [])
    for key in ("status", "usage"):
        item = snap.get(key)
        if item is None and key == "usage":
            try:
                from . import kimi_native_ws
                item = kimi_native_ws.get_cached_usage(session_id)
            except Exception:
                item = None
        if item:
            ops.append(dict(item))
    if not ops:
        return
    try:
        from . import operation_manager
        manager = operation_manager.op_manager
        for op in ops:
            if "sequence" not in op:
                op["sequence"] = manager.next_sequence(session_id)
            elif isinstance(op.get("sequence"), int):
                # 持久化 session_seq 游标至少推进到已补发序号，避免回退。
                manager.bump_sequence(session_id, op["sequence"])
    except Exception:
        pass
    try:
        await ws.send_text(json.dumps(
            {"type": "transcript.ops", "payload": {"ops": ops}},
            ensure_ascii=False))
    except Exception:
        pass


def _ensure_native_subscribed(session_id: str) -> None:
    try:
        from . import backend as _b
        if not _b.is_kimi():
            return
        from . import kimi_native_ws
        kimi_native_ws.ensure_subscribed(session_id)
    except Exception:
        pass


async def _send_session_status(ws: WebSocket, session_id: str) -> None:
    """单连接订阅后补发一次 session.status，客户端立即获得能力矩阵。"""
    try:
        from . import capabilities, session_meta
        from . import operation_manager
        if not session_meta.exists(session_id) and session_id not in hub.sessions:
            return
        info = capabilities.capabilities_for(session_id)
        try:
            snapshot = operation_manager.op_manager.get_latest_session_snapshot(
                session_id)
            busy = bool((snapshot.get("status") or {}).get("busy"))
        except Exception:
            busy = False
        op = operation_manager._status_op(session_id, busy, info["driver"])
        manager = operation_manager.op_manager
        op["sequence"] = manager.next_sequence(session_id)
        await ws.send_text(json.dumps(
            {"type": "transcript.ops", "payload": {"ops": [op]}},
            ensure_ascii=False))
    except Exception:
        pass
