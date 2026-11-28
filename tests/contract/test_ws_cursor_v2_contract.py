"""AND-RT-01 契约测试：WS 订阅协议 v2（晚订阅 Replay+Cursor）。

G0：契约测试全过。覆盖：
- openapi.yaml 含 v2 帧语义 schemas 与 ws 描述
- subscribe_v3 握手：subscribed 应答带 replay_from/high_watermark/cursor/能力宣告
- 晚订阅补发 after_seq+1..high_watermark（每帧带 seq/event_id，单调）
- cursor 超窗回 snapshot_required{latest_seq}
- delta 合并：150ms 窗口内字符级 append 按帧合并
- 原子性：回放期间新事件不丢、不重（outbox flush）
- 向后兼容：subscribe_v2 客户端帧形完全不变
"""
import asyncio
import json
import socket
import threading
import time
import urllib.request

import pytest
import websockets

from bridge import ws as ws_mod
from collections import defaultdict

from bridge.ws import SessionEventLog, hub, router


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture()
def server():
    """真实 uvicorn 服务（独立线程+事件循环），隔离 hub 状态。

    返回 (ws_url, loop)：loop 为服务端事件循环，广播必须投递到该循环执行
    （WebSocket 对象绑定在服务端 loop 上）。
    """
    import uvicorn
    from fastapi import FastAPI

    old_subs, old_logs, old_coal = hub.subs, hub.logs, hub._coalescers
    hub.subs, hub.logs, hub._coalescers = defaultdict(list), defaultdict(SessionEventLog), {}

    app = FastAPI()
    app.include_router(router)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    srv = uvicorn.Server(config)
    loop_holder: dict = {}

    def _run_server():
        loop = asyncio.new_event_loop()
        loop_holder["loop"] = loop
        asyncio.set_event_loop(loop)
        loop.run_until_complete(srv.serve())
        loop.close()

    thread = threading.Thread(target=_run_server, daemon=True)
    thread.start()
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/openapi.json", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    yield f"ws://127.0.0.1:{port}/api/v1/ws", loop_holder["loop"]
    srv.should_exit = True
    thread.join(timeout=5)
    hub.subs, hub.logs, hub._coalescers = old_subs, old_logs, old_coal


@pytest.fixture()
def token(monkeypatch):
    monkeypatch.setattr(ws_mod, "load_token", lambda: "test-token")
    return "test-token"


async def _connect(url: str, token: str):
    return await websockets.connect(
        url, additional_headers={"Authorization": f"Bearer {token}"})


async def _recv_json(ws, timeout=5):
    return json.loads(await asyncio.wait_for(ws.recv(), timeout))


def _publish(loop, session_id: str, ops: list[dict]):
    """把广播投递到服务端事件循环执行（走真实入口，含合并器）。"""
    asyncio.run_coroutine_threadsafe(
        hub.broadcast_ops(session_id, ops), loop).result(timeout=5)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_openapi_has_v2_ws_schemas():
    import yaml
    spec = yaml.safe_load(open("contracts/openapi.yaml"))
    schemas = spec["components"]["schemas"]
    for name in ("WsSubscribeV3", "WsSubscribedAck", "WsTranscriptOpFrame",
                 "WsSessionEventFrame", "WsSnapshotRequired",
                 "WsTranscriptResetPayload"):
        assert name in schemas, name
    ws_desc = spec["paths"]["/api/v1/ws"]["get"]["description"]
    for kw in ("subscribe_v3", "after_seq", "snapshot_required",
               "high_watermark", "subscribe_v2"):
        assert kw in ws_desc, kw


def test_v3_handshake_and_late_replay(server, token):
    async def go():
        url, loop = server
        sid = "s-late"
        # 先产生 3 个事件（无订阅者）
        for i in range(3):
            _publish(loop, sid, [{"op": "frame.upsert", "turnId": "current",
                                  "frame": {"frameId": f"f{i}", "kind": "text",
                                            "role": "assistant", "text": f"t{i}"}}])
        ws = await _connect(url, token)
        await _recv_json(ws)  # server_hello
        await ws.send(json.dumps({"type": "client_hello", "id": "1"}))
        await _recv_json(ws)  # ack
        # 晚订阅：从第 1 个事件之后补发
        await ws.send(json.dumps({"type": "subscribe_v3",
                                  "payload": {"session_id": sid, "after_seq": 1}}))
        sub = await _recv_json(ws)
        assert sub["type"] == "subscribed"
        p = sub["payload"]
        assert p["live_turn_supported"] is True
        assert p["replay_supported"] is True
        assert p["high_watermark"] == p["cursor"] == 3
        assert p["replay_from"] == 1
        # 补发 seq 2..3
        e2 = await _recv_json(ws)
        e3 = await _recv_json(ws)
        assert e2["type"] == "transcript.op" and e2["seq"] == 2
        assert e3["seq"] == 3
        assert e2["event_id"] == f"{sid}:2"
        assert e2["session_id"] == sid and e2["turn_id"] == "current"
        assert e2["op"]["op"] == "frame.upsert"
        # 无 after_seq = 从最新开始，不回放
        ws2 = await _connect(url, token)
        await _recv_json(ws2)
        await ws2.send(json.dumps({"type": "subscribe_v3",
                                   "payload": {"session_id": sid}}))
        p2 = (await _recv_json(ws2))["payload"]
        assert p2["high_watermark"] == 3 and p2["replay_from"] == 3
        # 订阅后实时推送带 seq=4
        _publish(loop, sid, [{"op": "turn.upsert", "turn": {"state": "running"}}])
        live = await _recv_json(ws2)
        assert live["type"] == "transcript.op" and live["seq"] == 4
        ws.close(); ws2.close()
    _run(go())


def test_cursor_out_of_window_snapshot_required(server, token):
    async def go():
        url, loop = server
        sid = "s-window"
        _publish(loop, sid, [{"op": "frame.upsert", "turnId": "current",
                              "frame": {"frameId": "f", "kind": "text",
                                        "role": "assistant", "text": "x"}}])
        log = hub.logs[sid]
        log.events.clear()  # 模拟保留期淘汰
        ws = await _connect(url, token)
        await _recv_json(ws)
        await ws.send(json.dumps({"type": "subscribe_v3",
                                  "payload": {"session_id": sid, "after_seq": 0}}))
        snap = await _recv_json(ws)
        assert snap["type"] == "snapshot_required"
        assert snap["latest_seq"] == log.high_watermark
        ws.close()
    _run(go())


def test_delta_coalesce_and_atomic_replay(server, token):
    async def go():
        url, loop = server
        sid = "s-merge"
        # 窗口内快速 4 条字符 delta → 合并为 1 条 append
        _publish(loop, sid, [
            {"op": "append", "target": {"type": "frame", "frameId": "f"},
             "offset": 0, "text": "你"},
            {"op": "append", "target": {"type": "frame", "frameId": "f"},
             "offset": 1, "text": "好"},
            {"op": "append", "target": {"type": "frame", "frameId": "f"},
             "offset": 2, "text": "，世"},
            {"op": "append", "target": {"type": "frame", "frameId": "f"},
             "offset": 4, "text": "界"}])
        await asyncio.sleep(ws_mod.DELTA_MERGE_MS + 0.05)
        seqs = [e["seq"] for e in hub.logs[sid].events]
        assert len(seqs) == 1, "150ms 窗口内 4 条 delta 应合并为 1 个事件"
        merged = hub.logs[sid].events[0]["op"]
        assert merged == {"op": "append", "target": {"type": "frame", "frameId": "f"},
                          "offset": 0, "text": "你好，世界"}
        wm = hub.logs[sid].high_watermark
        # 原子性：晚订阅回放期间再广播，事件不能丢/不能乱
        ws = await _connect(url, token)
        await _recv_json(ws)
        await ws.send(json.dumps({"type": "subscribe_v3",
                                  "payload": {"session_id": sid, "after_seq": 0}}))
        sub = await _recv_json(ws)
        assert sub["type"] == "subscribed"
        got = [await _recv_json(ws)]
        assert got[0]["seq"] == 1
        _publish(loop, sid, [{"op": "frame.upsert", "turnId": "current",
                              "frame": {"frameId": "g", "kind": "text",
                                        "role": "assistant", "text": "live"}}])
        got.append(await _recv_json(ws))
        assert got[-1]["seq"] == wm + 1
        ws.close()
    _run(go())


def test_v2_clients_unchanged(server, token):
    async def go():
        url, loop = server
        sid = "s-legacy"
        ws = await _connect(url, token)
        await _recv_json(ws)  # server_hello
        await ws.send(json.dumps({"type": "client_hello", "id": "1"}))
        await _recv_json(ws)  # ack
        await ws.send(json.dumps({"type": "subscribe_v2",
                                  "payload": {"session_id": sid}}))
        ack = await _recv_json(ws)
        assert ack == {"type": "ack", "id": None, "code": 0}  # 与旧实现一致：subscribe_v2 无 id 也不受影响
        reset = await _recv_json(ws)
        assert reset["type"] == "transcript.reset"
        assert "snapshot_seq" in reset["payload"]  # 增补字段（加法）
        # 广播：v2 仍是单个 transcript.ops 批帧，无 seq 包裹
        _publish(loop, sid, [
            {"op": "frame.upsert", "turnId": "current",
             "frame": {"frameId": "f", "kind": "text", "role": "assistant", "text": "a"}},
            {"op": "append", "target": {"type": "frame", "frameId": "f"},
             "offset": 1, "text": "b"}])
        await asyncio.sleep(ws_mod.DELTA_MERGE_MS + 0.05)
        frame = await _recv_json(ws)
        assert frame["type"] == "transcript.ops"
        assert [o["op"] for o in frame["payload"]["ops"]] == ["frame.upsert", "append"]
        assert "seq" not in frame and "seq" not in frame["payload"]["ops"][0]
        # 状态事件：v2 仍是旧 work_changed 帧
        await hub.work_changed(sid, False)
        wf = await _recv_json(ws)
        assert wf == {"type": "event.session.work_changed", "payload": {"busy": False}}
        ws.close()
    _run(go())


def test_unified_seq_across_event_kinds(server, token):
    async def go():
        url, loop = server
        sid = "s-seq"
        ws = await _connect(url, token)
        await _recv_json(ws)
        await ws.send(json.dumps({"type": "subscribe_v3",
                                  "payload": {"session_id": sid, "after_seq": 0}}))
        await _recv_json(ws)  # subscribed
        _publish(loop, sid, [{"op": "turn.upsert", "turn": {"state": "running"}}])
        await hub.work_changed(sid, True)
        e1 = await _recv_json(ws)
        e2 = await _recv_json(ws)
        assert e1["type"] == "transcript.op" and e1["seq"] == 1
        assert e2["type"] == "session.event" and e2["seq"] == 2
        assert e2["op"] == {"op": "work.changed", "busy": True}
        assert hub.logs[sid].high_watermark == 2
        ws.close()
    _run(go())


def test_replay_window_boundary(server, token):
    """窗口边界：after_seq 恰等于最旧事件前一序号仍可全量补发。"""
    async def go():
        url, loop = server
        sid = "s-edge"
        for i in range(3):
            _publish(loop, sid, [{"op": "frame.upsert", "turnId": "current",
                                  "frame": {"frameId": f"f{i}", "kind": "text",
                                            "role": "assistant", "text": str(i)}}])
        oldest = hub.logs[sid].events[0]["seq"]
        log = hub.logs[sid]
        log.replay(oldest - 1)  # 不抛、不 None
        assert log.replay(oldest - 2) is None  # 再往前一位即超窗
    _run(go())


def test_native_watcher_synthesizes_work_changed(server, token):
    """kimi-native-watcher-01 端到端：假原生快照翻面 → 订阅客户端收到
    与 claude 款逐字段一致的 work_changed 帧（v3 envelope + v2 旧帧双形态）。

    快照序列 [idle, turn, idle]：首轮建基线不广播，之后每次翻面各广播
    一次——订阅该 session 的连接在翻面后即时收到 busy=true/false。
    """
    from bridge import kimi_native_watcher as w

    async def go():
        url, loop = server
        sid = "s-native-watch"
        ws = await _connect(url, token)
        await _recv_json(ws)  # server_hello
        await ws.send(json.dumps({"type": "client_hello", "id": "1"}))
        await _recv_json(ws)  # ack
        await ws.send(json.dumps({"type": "subscribe_v3",
                                  "payload": {"session_id": sid}}))
        sub = await _recv_json(ws)
        assert sub["type"] == "subscribed"

        # 假原生快照序列：idle（基线）→ turn（翻面 busy）→ idle（翻面空闲）
        seq = [{sid: {"activity": "idle", "pending_interaction": "none"}},
               {sid: {"activity": "turn", "pending_interaction": "none"}},
               {sid: {"activity": "idle", "pending_interaction": "none"}}]
        # watcher 跑在服务端 loop（生产形态：与 WS 订阅连接同 loop，
        # 默认 broadcast_fn=hub.work_changed 直接命中该连接的 hub）。
        watcher = w.NativeWatcher(
            snapshot_fn=lambda: seq.pop(0),
            interval_fn=lambda: 3.0,
            sleep_fn=lambda d: asyncio.sleep(0))

        async def _poll_and_flush():
            await watcher._poll_once()
            await watcher.flush()

        for _ in range(3):  # 快照序列长度（seq 被 snapshot_fn 原地消费）
            asyncio.run_coroutine_threadsafe(_poll_and_flush(),
                                             loop).result(timeout=5)
            await asyncio.sleep(0.05)  # 服务端 loop 落帧
        e1 = await _recv_json(ws)
        e2 = await _recv_json(ws)
        # 与 claude 款（hub.work_changed 产出）逐字段一致
        assert e1["type"] == "session.event" and e1["session_id"] == sid
        assert e1["turn_id"] == "current"
        assert e1["op"] == {"op": "work.changed", "busy": True}
        assert e2["op"] == {"op": "work.changed", "busy": False}
        assert e1["seq"] == 1 and e2["seq"] == 2
        assert e1["event_id"] == f"{sid}:1"
        ws.close()
    _run(go())


def test_native_watcher_v2_legacy_frame(server, token):
    """v2 旧客户端同样零改动消费：watcher 合成事件 → 旧 work_changed 帧。"""
    from bridge import kimi_native_watcher as w

    async def go():
        url, loop = server
        sid = "s-native-v2"
        ws = await _connect(url, token)
        await _recv_json(ws)
        await ws.send(json.dumps({"type": "subscribe_v2",
                                  "payload": {"session_id": sid}}))
        await _recv_json(ws)  # ack
        await _recv_json(ws)  # transcript.reset

        seq = [{sid: {"activity": "idle", "pending_interaction": "none"}},
               {sid: {"activity": "turn", "pending_interaction": "none"}}]
        watcher = w.NativeWatcher(
            snapshot_fn=lambda: seq.pop(0),
            interval_fn=lambda: 3.0,
            sleep_fn=lambda d: asyncio.sleep(0))

        async def _poll_and_flush():
            await watcher._poll_once()
            await watcher.flush()

        for _ in range(2):
            asyncio.run_coroutine_threadsafe(_poll_and_flush(),
                                             loop).result(timeout=5)
            await asyncio.sleep(0.05)
        wf = await _recv_json(ws)
        assert wf == {"type": "event.session.work_changed",
                      "payload": {"busy": True}}
        ws.close()
    _run(go())
