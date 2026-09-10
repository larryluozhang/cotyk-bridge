"""WS /api/v1/ws：实现 kimi web 实测契约（见 WsClient.kt 注释）。

握手：Bearer → server_hello → client_hello → ack → subscribe_v2 → ack
→ transcript.reset（快照+帧回放）→ transcript.ops 流式
心跳：每 10s 服务端 ping(nonce)，客户端回 pong。
"""
from __future__ import annotations

import asyncio
import json
import uuid
from collections import defaultdict

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .config import load_token

router = APIRouter()


class WsHub:
    """session_id → 订阅连接集；广播 ops/meta/work_changed。"""

    def __init__(self):
        self.subs: dict[str, set[WebSocket]] = defaultdict(set)
        self.sessions: dict[str, "object"] = {}  # session_id → ClaudeSession（main.py 注入 registry）

    async def broadcast_ops(self, session_id: str, ops: list[dict]) -> None:
        await self._send(session_id, {"type": "transcript.ops", "payload": {"ops": ops}})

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
        await self._send(session_id,
                         {"type": "transcript.ops",
                          "payload": {"ops": [{"op": "meta.merge", "meta": {"agent": agent}}]}})

    async def work_changed(self, session_id: str, busy: bool) -> None:
        await self._send(session_id, {"type": "event.session.work_changed",
                                      "payload": {"busy": busy}})

    async def _send(self, session_id: str, msg: dict) -> None:
        dead = []
        for ws in list(self.subs.get(session_id, ())):
            try:
                await ws.send_text(json.dumps(msg, ensure_ascii=False))
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.subs[session_id].discard(ws)


hub = WsHub()


@router.websocket("/api/v1/ws")
async def ws_endpoint(ws: WebSocket):
    # 鉴权（握手头）
    if ws.headers.get("Authorization", "") != f"Bearer {load_token()}":
        await ws.close(code=4401)
        return
    await ws.accept()
    await ws.send_text(json.dumps({"type": "server_hello", "payload": {}}))

    subscribed_session: str | None = None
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
                subscribed_session = payload.get("session_id", "")
                hub.subs[subscribed_session].add(ws)
                await ws.send_text(json.dumps(
                    {"type": "ack", "id": msg.get("id"), "code": 0}))
                await _send_reset(ws, subscribed_session)
    except (WebSocketDisconnect, RuntimeError, json.JSONDecodeError):
        pass
    finally:
        ping_task.cancel()
        if subscribed_session:
            hub.subs[subscribed_session].discard(ws)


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
    phase = {"kind": "running" if busy else "ended", "stream": ""}
    payload = {
        "agent_id": "main",
        "snapshot": {"meta": {"agent": {"phase": phase}}, "frames": frames},
    }
    await ws.send_text(json.dumps({"type": "transcript.reset", "payload": payload},
                                  ensure_ascii=False))
