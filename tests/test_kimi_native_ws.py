"""Wave 2A Rev2：kimi_native_ws 与 Kimi native compact Driver 测试。

全部使用 monkeypatch / Fake WS / 临时目录，不连真实 :58627 或外部网关。
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from bridge import compact_drivers as cd
from bridge import kimi_native_proxy as knp
from bridge import kimi_native_ws as knws
from bridge import native_turn_events as nte


SID = "session_knws_test"


def _manager() -> knws.KimiNativeWsManager:
    sent = []
    mgr = knws.KimiNativeWsManager(
        broadcast_fn=lambda sid, ops: sent.append((sid, [dict(o) for o in ops])))
    mgr._sent = sent
    return mgr


@pytest.fixture()
def isolated_driver(monkeypatch, tmp_path):
    """隔离 driver 用到的外部调用、WS 单例状态与 wire 路径。"""
    wire = tmp_path / "wire.jsonl"
    wire.write_text("", encoding="utf-8")
    monkeypatch.setattr(cd, "_wire_path_for", lambda sid: wire)
    monkeypatch.setattr(cd, "_NATIVE_COMPACT_POLL_S", 0.02)
    monkeypatch.setattr(cd, "_NATIVE_COMPACT_OBSERVE_S", 3.0)
    monkeypatch.setattr(cd, "_KIMI_COMPACT_TIMEOUT_S", 3.0)
    monkeypatch.setattr(cd, "_COMPACT_CONVERGE_WINDOW_S", 0.2)
    monkeypatch.setattr(cd, "_CANCEL_WINDOW_S", 0.2)
    monkeypatch.setattr(knp, "list_turns", lambda *a, **kw: [])
    # 使用全新独立 WS 管理器挂到模块函数上，避免测试间串事件/误连真实原生
    local = knws.KimiNativeWsManager(broadcast_fn=lambda sid, ops: None, auto_connect=False)
    local._connected = True  # 视为 WS 已连接（由测试直接喂事件）
    local._ws = object()
    monkeypatch.setattr(knws, "manager", local)
    monkeypatch.setattr(knws, "default_manager", local)
    yield wire, local


def test_knws_context_frame_emits_usage_and_meta_merge():
    mgr = _manager()
    ops = mgr.handle_frame({
        "type": "context", "session_id": SID,
        "context_tokens": 72000, "max_context_tokens": 1048576,
    })
    by_op = {o["op"]: o for o in ops}
    assert set(by_op) == {"context.usage", "meta.merge"}
    u = by_op["context.usage"]
    assert u["sessionId"] == SID
    assert u["usedTokens"] == 72000
    assert u["maxTokens"] == 1048576
    assert u["isEstimate"] is False
    assert u["source"] == "kimi_native_ws"
    assert u["observedAt"]
    assert "payload" not in u
    mm = by_op["meta.merge"]
    assert mm["meta"]["agent"] == {
        "contextTokens": 72000, "maxContextTokens": 1048576}
    # 广播到 ws hub 的是同一批 ops
    assert mgr._sent and mgr._sent[-1][0] == SID
    assert [o["op"] for o in mgr._sent[-1][1]] == ["context.usage", "meta.merge"]
    # 缓存供 reset 补发
    assert mgr.get_cached_usage(SID)["usedTokens"] == 72000


def test_knws_context_unknown_tokens_null_and_no_meta_merge():
    mgr = _manager()
    ops = mgr.handle_frame({
        "type": "context", "session_id": SID,
        "context_tokens": 0, "max_context_tokens": -1,
    })
    assert len(ops) == 1
    assert ops[0]["op"] == "context.usage"
    assert ops[0]["usedTokens"] is None
    assert ops[0]["maxTokens"] is None

    ops2 = mgr.handle_frame({"type": "context", "session_id": SID})
    assert len(ops2) == 1 and ops2[0]["usedTokens"] is None

    # 仅 max 有效时只发 meta.agent.maxContextTokens
    ops3 = mgr.handle_frame({
        "type": "context", "session_id": SID, "max_context_tokens": 256000})
    by_op = {o["op"]: o for o in ops3}
    assert by_op["context.usage"]["usedTokens"] is None
    assert by_op["meta.merge"]["meta"]["agent"] == {"maxContextTokens": 256000}


def test_knws_url_and_handshake_header_fallback(monkeypatch):
    assert knws.ws_url_from_base("http://127.0.0.1:9999") == "ws://127.0.0.1:9999/api/v1/ws"
    assert knws.ws_url_from_base("https://host.example:8443/") == "wss://host.example:8443/api/v1/ws"
    assert knws.ws_url_from_base("ws://h:1/api/v1/ws") == "ws://h:1/api/v1/ws"

    monkeypatch.setattr(knp, "base_url", lambda: "http://127.0.0.1:58699")
    monkeypatch.setattr(knp, "_load_token", lambda: "tok-123")
    calls = []
    fake_ws = object()

    class _CM:
        async def __aenter__(self):
            return fake_ws

        async def __aexit__(self, *a):
            return None

    def _fake_connect(url, **kw):
        calls.append((url, kw))
        if "additional_headers" in kw:
            raise TypeError("unexpected keyword argument 'additional_headers'")
        return _CM()

    async def _run():
        mgr = knws.KimiNativeWsManager(connect_fn=_fake_connect)
        ws = await mgr._open_ws()
        assert ws is fake_ws
        await mgr.stop()

    asyncio.run(_run())
    assert len(calls) == 2
    assert "additional_headers" in calls[0][1]
    assert calls[1][1] == {"extra_headers": {"Authorization": "Bearer tok-123"}}
    assert calls[1][0] == "ws://127.0.0.1:58699/api/v1/ws"


def test_knws_ping_replies_pong_and_missing_websockets_degrades(monkeypatch, caplog):
    class FakeWS:
        def __init__(self):
            self.sent = []

        async def send(self, text):
            self.sent.append(json.loads(text))

    fws = FakeWS()
    mgr = _manager()
    mgr._ws = fws
    mgr._connected = True

    async def _ping_once():
        mgr.handle_frame({"type": "ping"})
        await asyncio.sleep(0.01)
    asyncio.run(_ping_once())
    assert {"type": "pong"} in fws.sent

    # websockets 缺包：start 记一次 warning 并返回 None，绝不抛异常
    monkeypatch.setattr(knws, "websockets", None)
    monkeypatch.setattr(knws, "_warned_no_websockets", False)
    fresh = knws.KimiNativeWsManager()
    fresh._desired_sessions.add(SID)
    with caplog.at_level("WARNING"):
        assert fresh.start() is None
        assert fresh.start() is None
    warnings = [r for r in caplog.records if "websockets" in r.getMessage()]
    assert len(warnings) == 1


def test_knws_agent_frame_state_and_session_status_flip():
    mgr = _manager()
    ops1 = mgr.handle_frame({
        "type": "agent", "session_id": SID, "status": "idle",
        "compacting": False, "pending_compaction": {"prompt_id": "p1"},
    })
    assert ops1 == []  # compacting 未翻转，不发 session.status
    st = mgr.get_agent_state(SID)
    assert st["compacting"] is False
    assert st["pending_compaction"]["prompt_id"] == "p1"
    st["compacting"] = True
    assert mgr.get_agent_state(SID)["compacting"] is False  # 返回副本

    ops2 = mgr.handle_frame({
        "type": "agent", "session_id": SID, "status": "idle",
        "compacting": True, "compacting_started_at": "2026-12-25T09:10:19.318Z",
    })
    assert len(ops2) == 1 and ops2[0]["op"] == "session.status"
    assert ops2[0]["busy"] is True and ops2[0]["driver"] == "kimi-native"

    ops3 = mgr.handle_frame({
        "type": "agent", "session_id": SID, "status": "idle", "compacting": True})
    assert ops3 == []  # 不刷屏

    ops4 = mgr.handle_frame({
        "type": "agent", "session_id": SID, "status": "idle", "compacting": False})
    assert len(ops4) == 1 and ops4[0]["busy"] is False


def test_knws_item_and_turns_and_notice_events():
    mgr = _manager()
    q = mgr.subscribe_compact_events(SID) if hasattr(mgr, "subscribe_compact_events") else mgr.subscribe_events(SID)

    assert mgr.handle_frame({"type": "item", "session_id": SID}) == []
    assert q.empty()

    mgr.handle_frame({
        "type": "item.ended", "session_id": SID,
        "item": {"type": "system", "kind": "compaction", "item_id": "it1",
                 "status": "ended", "outcome": "completed",
                 "tokens_before": 17445, "tokens_after": 30019, "compacted_count": 6},
    })
    ev = q.get_nowait()
    assert ev["item"]["item_id"] == "it1"
    assert ev["tokens_after"] == 30019
    assert ev["from_snapshot"] is False

    # turns 快照补判终态（标注 from_snapshot=True）
    mgr.handle_frame({
        "type": "turns", "session_id": SID,
        "turns": [{"items": [
            {"type": "system", "kind": "compaction", "item_id": "it0",
             "status": "ended", "outcome": "completed"},
            {"type": "text", "item_id": "msg0"},
        ]}],
    })
    ev_snap = q.get_nowait()
    assert ev_snap["item"]["item_id"] == "it0"
    assert ev_snap["from_snapshot"] is True

    # notice：cancelled warning 与 error 入队；普通 info notice 不入队
    mgr.handle_frame({"type": "notice", "session_id": SID, "level": "info", "code": "tip"})
    assert q.empty()
    mgr.handle_frame({"type": "notice", "session_id": SID, "level": "warning",
                      "code": "compaction.cancelled", "title": "Context compaction did not finish"})
    mgr.handle_frame({"type": "notice", "session_id": SID, "level": "error",
                      "code": "provider.rate_limit", "title": "APIProviderRateLimitError 429"})
    e1 = q.get_nowait()
    e2 = q.get_nowait()
    assert e1["code"] == "compaction.cancelled"
    assert e2["level"] == "error" and e2["code"] == "provider.rate_limit"
    assert len(mgr.get_recent_events(SID)) == 4


def test_knws_wire_window_and_evaluate_records(tmp_path):
    wire = tmp_path / "wire.jsonl"
    wire.write_text(json.dumps({"type": "noise"}) + "\n", encoding="utf-8")
    ino = wire.stat().st_ino
    offset0 = wire.stat().st_size

    partial = json.dumps({"type": "full_compaction.begin"})[:15]
    with wire.open("a", encoding="utf-8") as f:
        f.write(partial)  # 半行未带换行：本轮不解析、不推进 offset
    win = nte.read_compaction_window(wire, offset0, ino)
    assert win["records"] == [] and win["inconsistent"] is False
    assert win["next_offset"] == offset0

    with wire.open("a", encoding="utf-8") as f:
        rest = json.dumps({"type": "full_compaction.begin"})
        f.write(rest[len(partial):] + "\n" + json.dumps({
            "type": "context.apply_compaction",
            "tokensBefore": 100, "tokensAfter": 30, "compactedCount": 5}) + "\n")
        f.write(json.dumps({"type": "full_compaction.complete"}) + "\n")
    win = nte.read_compaction_window(wire, offset0, ino)
    assert len(win["records"]) == 3
    ev = nte.evaluate_compact_records(win["records"])
    assert ev["state"] == "succeeded"
    assert ev["result"] == {"tokensBefore": 100, "tokensAfter": 30, "compactedCount": 5}

    bad_ino = nte.read_compaction_window(wire, offset0, ino + 999)
    assert bad_ino["inconsistent"] is True
    assert nte.read_compaction_window(wire, 10_000_000, ino)["inconsistent"] is True

    amb = nte.evaluate_compact_records([
        {"type": "full_compaction.begin"},
        {"type": "full_compaction.begin"},
    ])
    assert amb["state"] == "pairing_ambiguous"
    assert amb["code"] == "compact.pairing_ambiguous"

    cancel_ok = nte.evaluate_compact_records([
        {"type": "full_compaction.begin"},
        {"type": "full_compaction.cancel"},
    ])
    assert cancel_ok["state"] == "cancelled"


def _write_wire_records(wire: Path, records: list[dict]) -> None:
    with wire.open("a", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def _feed_later(ws_mgr, sid, frames, delay=0.03):
    async def _job():
        await asyncio.sleep(delay)
        for fr in frames:
            ws_mgr.handle_frame(fr)
            await asyncio.sleep(0.01)
    return asyncio.create_task(_job())


def test_knws_driver_completed_item_with_token_increase(isolated_driver, monkeypatch):
    wire, local = isolated_driver
    monkeypatch.setattr(knp, "run_session_action",
                       lambda *a, **kw: (200, {"code": 0, "data": {
                           "accepted_as": "compact", "prompt_id": "op_x"}}))
    # 基线已有一个历史 compaction item；只认基线外的新 item
    local.handle_frame({
        "type": "turns", "session_id": SID,
        "turns": [{"items": [{"kind": "compaction", "type": "system",
                              "item_id": "old-1", "status": "ended",
                              "outcome": "completed", "tokens_after": 10}]}],
    })
    async def _run():
        # 清掉基线阶段的历史事件影响（基线里仍保留 old-1）
        meta_seen = {}

        async def _emit(kind, payload):
            if kind == "meta":
                meta_seen.update(payload)

        feeder = _feed_later(local, SID, [
            {"type": "agent", "session_id": SID, "compacting": True},
            {"type": "item.ended", "session_id": SID, "item": {
                "type": "system", "kind": "compaction", "item_id": "new-1",
                "status": "ended", "outcome": "completed",
                "tokens_before": 17445, "tokens_after": 30019, "compacted_count": 6}},
        ])
        out = await cd.run_kimi_native_compact(SID, {"operation_id": "op_new1"}, _emit)
        await feeder
        return out, meta_seen

    out, meta_seen = asyncio.run(_run())
    assert out.state == "succeeded"
    assert out.result == {"tokensBefore": 17445, "tokensAfter": 30019, "compactedCount": 6}
    assert meta_seen.get("contextTokens") == 30019
    assert "old-1" in meta_seen["baseline_item_ids"]


def test_knws_driver_warning_then_error_notice_is_failed(isolated_driver, monkeypatch):
    wire, local = isolated_driver
    monkeypatch.setattr(cd, "_COMPACT_CONVERGE_WINDOW_S", 2.0)
    monkeypatch.setattr(cd, "_CANCEL_WINDOW_S", 2.0)
    monkeypatch.setattr(knp, "run_session_action",
                       lambda *a, **kw: (200, {"code": 0, "data": {}}))

    async def _run():
        feeder = _feed_later(local, SID, [
            {"type": "agent", "session_id": SID, "compacting": True},
            {"type": "notice", "session_id": SID, "level": "warning",
             "code": "compaction.cancelled", "title": "Context compaction did not finish"},
            # error 延迟 0.15s 才到（在 2s 窗口内）：绝不能提前判 cancelled
        ], delay=0.02)

        async def _late_error():
            await asyncio.sleep(0.17)
            local.handle_frame({
                "type": "notice", "session_id": SID, "level": "error",
                "code": "provider.rate_limit", "title": "APIProviderRateLimitError 429"})

        t2 = asyncio.create_task(_late_error())
        out = await cd.run_kimi_native_compact(SID, {"operation_id": "op_rate"}, None)
        await asyncio.gather(feeder, t2)
        return out

    out = asyncio.run(_run())
    assert out.state == "failed"
    assert "429" in out.error["message"] or "APIProviderRateLimitError" in out.error["message"]
    assert out.error["providerCode"] == "provider.rate_limit"


def test_knws_driver_failed_item_after_warning_is_failed(isolated_driver, monkeypatch):
    wire, local = isolated_driver
    monkeypatch.setattr(cd, "_COMPACT_CONVERGE_WINDOW_S", 0.4)
    monkeypatch.setattr(cd, "_CANCEL_WINDOW_S", 0.4)
    monkeypatch.setattr(knp, "run_session_action",
                       lambda *a, **kw: (200, {"code": 0, "data": {}}))

    async def _run():
        feeder = _feed_later(local, SID, [
            {"type": "notice", "session_id": SID, "level": "warning",
             "code": "compaction.cancelled"},
        ], delay=0.02)

        async def _late_item():
            await asyncio.sleep(0.1)
            local.handle_frame({
                "type": "item", "session_id": SID, "item": {
                    "kind": "compaction", "item_id": "fail-it-1", "status": "ended",
                    "outcome": "failed",
                    "error": {"code": "compaction.failed",
                              "message": "APIProviderQuotaExhaustedError: weekly quota"}}})

        t2 = asyncio.create_task(_late_item())
        out = await cd.run_kimi_native_compact(SID, {"operation_id": "op_fail_it"}, None)
        await asyncio.gather(feeder, t2)
        return out

    out = asyncio.run(_run())
    assert out.state == "failed"
    assert "weekly quota" in out.error["message"]


def test_knws_driver_pure_cancel_after_window_is_cancelled(isolated_driver, monkeypatch):
    wire, local = isolated_driver
    monkeypatch.setattr(knp, "run_session_action",
                       lambda *a, **kw: (200, {"code": 0, "data": {
                           "accepted_as": "compact", "prompt_id": "op_c"}}))

    async def _run():
        feeder = _feed_later(local, SID, [
            {"type": "agent", "session_id": SID, "compacting": True},
            {"type": "notice", "session_id": SID, "level": "warning",
             "code": "compaction.cancelled", "title": "Context compaction did not finish"},
            {"type": "agent", "session_id": SID, "compacting": False},
        ], delay=0.02)
        out = await cd.run_kimi_native_compact(SID, {"operation_id": "op_cancel"}, None)
        await feeder
        return out

    out = asyncio.run(_run())
    assert out.state == "cancelled"
    assert out.error["code"] == "operation.cancelled"


def test_knws_driver_queued_pending_cleared_is_cancelled(isolated_driver, monkeypatch):
    wire, local = isolated_driver
    monkeypatch.setattr(knp, "run_session_action",
                       lambda *a, **kw: (200, {"code": 0, "data": {
                           "accepted_as": "queue", "prompt_id": "native-p-1"}}))

    async def _run():
        feeder = _feed_later(local, SID, [
            {"type": "agent", "session_id": SID, "compacting": False,
             "pending_compaction": {"prompt_id": "native-p-1"}},
        ], delay=0.01)

        async def _clear_pending():
            await asyncio.sleep(0.08)
            local.handle_frame({
                "type": "agent", "session_id": SID, "compacting": False,
                "pending_compaction": None})

        t2 = asyncio.create_task(_clear_pending())
        out = await cd.run_kimi_native_compact(SID, {"operation_id": "op_qcancel"}, None)
        await asyncio.gather(feeder, t2)
        return out

    out = asyncio.run(_run())
    assert out.state == "cancelled"
    assert "排队" in out.error["message"]


def test_knws_driver_queued_then_compacting_succeeds(isolated_driver, monkeypatch):
    wire, local = isolated_driver
    monkeypatch.setattr(knp, "run_session_action",
                       lambda *a, **kw: (200, {"code": 0, "data": {
                           "accepted_as": "queue", "prompt_id": "native-p-2"}}))

    async def _run():
        feeder = _feed_later(local, SID, [
            {"type": "agent", "session_id": SID, "compacting": False,
             "pending_compaction": {"prompt_id": "native-p-2"}},
        ], delay=0.01)

        async def _start_compact():
            await asyncio.sleep(0.08)
            local.handle_frame({
                "type": "agent", "session_id": SID, "compacting": True,
                "pending_compaction": None})
            await asyncio.sleep(0.05)
            local.handle_frame({
                "type": "item", "session_id": SID, "item": {
                    "kind": "compaction", "item_id": "q-done-1", "status": "ended",
                    "outcome": "completed", "tokens_before": 50, "tokens_after": 20,
                    "compacted_count": 3}})

        t2 = asyncio.create_task(_start_compact())
        out = await cd.run_kimi_native_compact(SID, {"operation_id": "op_qok"}, None)
        await asyncio.gather(feeder, t2)
        return out

    out = asyncio.run(_run())
    assert out.state == "succeeded"
    assert out.result["tokensAfter"] == 20


def test_knws_driver_29_wire_fallback(isolated_driver, monkeypatch):
    wire, local = isolated_driver
    monkeypatch.setattr(knws, "is_ws_connected", lambda: False)
    local._connected = False

    def _fake_action(sid, action, payload=None):
        _write_wire_records(wire, [
            {"type": "full_compaction.begin", "source": "manual"},
            {"type": "context.apply_compaction",
             "tokensBefore": 5000, "tokensAfter": 800, "compactedCount": 12},
            {"type": "full_compaction.complete"},
        ])
        return 200, {"code": 0, "data": {}}

    monkeypatch.setattr(knp, "run_session_action", _fake_action)
    out = asyncio.run(cd.run_kimi_native_compact(SID, {"operation_id": "op_29"}, None))
    assert out.state == "succeeded"
    assert out.result["tokensAfter"] == 800


def test_knws_driver_baseline_items_are_ignored(isolated_driver, monkeypatch):
    wire, local = isolated_driver
    monkeypatch.setattr(cd, "_KIMI_COMPACT_TIMEOUT_S", 0.4)
    monkeypatch.setattr(cd, "_NATIVE_COMPACT_OBSERVE_S", 0.4)
    monkeypatch.setattr(knp, "list_turns", lambda sid, **kw: [
        {"items": [{"kind": "compaction", "item_id": "hist-1", "status": "ended",
                    "outcome": "completed"}]}
    ])
    monkeypatch.setattr(knp, "run_session_action",
                       lambda *a, **kw: (200, {"code": 0, "data": {}}))

    async def _run():
        feeder = _feed_later(local, SID, [
            {"type": "turns", "session_id": SID,
             "turns": [{"items": [{"kind": "compaction", "item_id": "hist-1",
                                   "status": "ended", "outcome": "completed",
                                   "tokens_before": 1, "tokens_after": 1}]}]},
            {"type": "item.ended", "session_id": SID, "item": {
                "kind": "compaction", "item_id": "hist-new", "status": "ended",
                "outcome": "completed", "tokens_before": 100, "tokens_after": 40,
                "compacted_count": 2}},
        ], delay=0.03)
        out = await cd.run_kimi_native_compact(SID, {"operation_id": "op_base"}, None)
        await feeder
        return out

    out = asyncio.run(_run())
    assert out.state == "succeeded"
    assert out.result["tokensBefore"] == 100 and out.result["tokensAfter"] == 40


def test_knws_driver_timeout_without_evidence_unknown(isolated_driver, monkeypatch):
    wire, local = isolated_driver
    monkeypatch.setattr(cd, "_KIMI_COMPACT_TIMEOUT_S", 0.15)
    monkeypatch.setattr(cd, "_NATIVE_COMPACT_OBSERVE_S", 0.15)
    monkeypatch.setattr(knp, "run_session_action",
                       lambda *a, **kw: (200, {"code": 0, "data": {}}))
    out = asyncio.run(cd.run_kimi_native_compact(SID, {"operation_id": "op_to"}, None))
    assert out.state == "unknown"
    assert out.error["code"] == "compact.unknown_timeout"


def test_knws_driver_submit_network_error_observes_then_unknown(isolated_driver, monkeypatch):
    wire, local = isolated_driver
    monkeypatch.setattr(cd, "_KIMI_COMPACT_TIMEOUT_S", 1.0)
    monkeypatch.setattr(cd, "_NATIVE_COMPACT_OBSERVE_S", 1.0)
    monkeypatch.setattr(cd, "_KIMI_SUBMIT_UNCERTAIN_WINDOW_S", 0.15)
    monkeypatch.setattr(cd, "_UNCERTAIN_SUBMIT_WINDOW_S", 0.15)

    def _timeout_action(*a, **kw):
        raise knp.NativeProxyError(None, detail="read timed out", request_sent=True)

    monkeypatch.setattr(knp, "run_session_action", _timeout_action)
    out = asyncio.run(cd.run_kimi_native_compact(SID, {"operation_id": "op_unc"}, None))
    assert out.state == "unknown"


def test_knws_driver_recover_from_cached_snapshot_and_wire(tmp_path, monkeypatch):
    wire = tmp_path / "wire.jsonl"
    wire.write_text("", encoding="utf-8")
    offset0 = wire.stat().st_size
    ino = wire.stat().st_ino

    local = knws.KimiNativeWsManager(broadcast_fn=lambda sid, ops: None, auto_connect=False)
    monkeypatch.setattr(knws, "manager", local)
    local.handle_frame({
        "type": "turns", "session_id": SID,
        "turns": [{"items": [{"kind": "compaction", "type": "system",
                              "item_id": "rec-1", "status": "ended",
                              "outcome": "completed",
                              "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                              "tokens_before": 900, "tokens_after": 300,
                              "compacted_count": 4}]}],
    })
    rec = {
        "operation_id": "op_rec", "session_id": SID, "state": "running",
        "meta": {"driver": "kimi-native", "wire_path": str(wire),
                 "wire_inode": ino, "offset0": offset0,
                 "startedAt": time.time() - 60, "baseline_item_ids": []},
    }
    out = cd.recover_kimi_native_compact(rec)
    assert out.state == "succeeded"
    assert out.result == {"tokensBefore": 900, "tokensAfter": 300, "compactedCount": 4}

    empty = dict(rec, meta={**rec["meta"], "baseline_item_ids": ["rec-1"]})
    out2 = cd.recover_kimi_native_compact(empty)
    assert out2.state == "unknown"
