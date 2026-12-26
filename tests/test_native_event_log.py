"""W3-A isolated tests for unknown native event archive."""
from __future__ import annotations

import json
import threading
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from bridge import main as bridge_main
from bridge import native_event_log
from bridge.native_event_log import NativeEventLog


def test_w3_record_sync_roundtrip(tmp_path):
    event_log = NativeEventLog(tmp_path / "native.db")
    try:
        event_log.record_sync("s1", "codex-app-server", "unknown/a", {"v": 1})
        items = event_log.query("s1")
        assert len(items) == 1
        assert items[0]["sessionId"] == "s1"
        assert items[0]["driver"] == "codex-app-server"
        assert items[0]["eventType"] == "unknown/a"
        assert items[0]["payload"] == {"v": 1}
    finally:
        event_log.close()


def test_w3_large_payload_truncated(tmp_path):
    event_log = NativeEventLog(tmp_path / "native.db")
    try:
        event_log.record_sync("s1", "claude-stream-json", "big", {"data": "x" * 40000})
        item = event_log.query("s1")[0]
        assert item["payload"]["_truncated"] is True
        assert item["payload"]["preview"].startswith('{"data": "')
        assert len(item["payload"]["preview"]) <= 30000
    finally:
        event_log.close()


def test_w3_retains_latest_500(tmp_path):
    event_log = NativeEventLog(tmp_path / "native.db")
    try:
        for index in range(600):
            event_log.record_sync("s1", "kimi-native", f"event-{index}", {"index": index})
        items = event_log.query("s1", limit=500)
        assert len(items) == 500
        assert items[0]["eventType"] == "event-100"
        assert items[-1]["eventType"] == "event-599"
    finally:
        event_log.close()


def test_w3_same_type_throttled_into_summary(tmp_path):
    event_log = NativeEventLog(tmp_path / "native.db", clock=lambda: 100.0)
    try:
        for index in range(25):
            event_log.record_sync("s1", "codex-app-server", "repeat", {"index": index})
        items = event_log.query("s1", limit=500)
        summaries = [item for item in items if "_dropped_repeats" in item["payload"]]
        assert len(items) == 11
        assert len(summaries) == 1
        assert summaries[0]["payload"]["_dropped_repeats"] == 15
        assert json.loads(summaries[0]["payload"]["sample"]) == {"index": 0}
    finally:
        event_log.close()


def test_w3_async_record_flush(tmp_path):
    event_log = NativeEventLog(tmp_path / "native.db")
    try:
        event_log.record("s1", "kimi-native", "async", {"ok": True})
        assert event_log.flush(timeout=3.0)
        items = event_log.query("s1")
        assert [item["eventType"] for item in items] == ["async"]
        assert items[0]["payload"] == {"ok": True}
    finally:
        event_log.close()


def test_w3_record_failure_isolated(tmp_path):
    event_log = NativeEventLog(tmp_path / "native.db")
    event_log.record("s1", "kimi-native", "async", {"ok": True})
    event_log.flush(timeout=3.0)
    event_log._conn.close()
    event_log._conn = None
    event_log.db_path = tmp_path  # make DB open fail: tmp_path is a directory
    try:
        event_log.record("s1", "kimi-native", "async", {"ok": True})
        assert event_log.flush(timeout=0.5) is False
        with patch.object(native_event_log, "_default", event_log):
            native_event_log.record_for_session("s1", "claude:unknown", {"ok": True})
        assert event_log.flush(timeout=0.5) is False
    finally:
        event_log.close()
        native_event_log.reset_for_tests()


def test_w3_api_read_requires_auth(tmp_path, monkeypatch):
    db_path = tmp_path / "native.db"
    native_event_log.reset_for_tests(db_path)
    event_log = native_event_log._get_default()
    try:
        event_log.record("s1", "claude-stream-json", "claude:unknown", {"v": 1})
        assert event_log.flush(timeout=3.0)

        with patch.object(bridge_main.authz, "check_permission", return_value=None):
            client = TestClient(bridge_main.app, raise_server_exceptions=False)
            response = client.get(
                "/api/v1/sessions/s1/native-events?after_id=0&limit=50")
            assert response.status_code == 200
            body = response.json()
            assert body["code"] == 0
            assert body["data"]["nextAfterId"] == body["data"]["items"][-1]["id"]
            assert body["data"]["items"][0]["driver"] == "claude-stream-json"

        client = TestClient(bridge_main.app, raise_server_exceptions=False)
        response = client.get("/api/v1/sessions/s1/native-events")
        assert response.status_code == 401
        assert response.json()["code"] == 40100
    finally:
        native_event_log.reset_for_tests()


def test_w3_driver_probes_archive_unknown_events(tmp_path, monkeypatch):
    import asyncio

    from bridge import claude_proc, codex_backend, kimi_native_ws

    recorded = []
    monkeypatch.setattr(
        native_event_log, "record_for_session",
        lambda sid, event_type, payload: recorded.append(
            {"sessionId": sid, "eventType": event_type, "payload": payload}))

    async def run_reader(event):
        class Stream:
            def __init__(self):
                self._lines = iter([json.dumps(event).encode() + b"\n"])

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self._lines)
                except StopIteration:
                    raise StopAsyncIteration

        class Proc:
            returncode = 0
            stdout = Stream()
            stderr = None
            stdin = None

            async def wait(self):
                return 0

        session = claude_proc.ClaudeSession("claude-sid", type("Hub", (), {})())
        session.proc = Proc()
        await session._reader()

    asyncio.run(run_reader({"type": "hook_result", "v": 1}))
    assert recorded[-1] == {
        "sessionId": "claude-sid", "eventType": "claude:hook_result",
        "payload": {"type": "hook_result", "v": 1}}

    sess = codex_backend.CodexSession("codex-sid")
    codex_backend.registry.sessions["codex-sid"] = sess
    monkeypatch.setattr(codex_backend, "handle_compact_notification", _async_noop)
    monkeypatch.setattr(codex_backend, "_route_subagent_notification", _async_false)
    asyncio.run(codex_backend._on_notification(
        "codex/unknown", {"threadId": "codex-sid", "value": 1}))
    assert recorded[-1] == {
        "sessionId": "codex-sid", "eventType": "codex:codex/unknown",
        "payload": {"threadId": "codex-sid", "value": 1}}

    mgr = kimi_native_ws.KimiNativeWsManager(auto_connect=False)
    mgr.handle_frame({"type": "unknown_frame", "session_id": "kimi-sid"})
    assert recorded[-1] == {
        "sessionId": "kimi-sid", "eventType": "kimi_ws:unknown_frame",
        "payload": {"type": "unknown_frame", "session_id": "kimi-sid"}}
    assert mgr.handle_frame({"type": "response", "code": 0}) == []

def _async_noop(*args, **kwargs):
    async def call():
        return None
    return call()


def _async_false(*args, **kwargs):
    async def call():
        return False
    return call()


def test_w3_flush_sentinel_not_swallowed_in_batch(tmp_path):
    event_log = NativeEventLog(tmp_path / "native.db")
    records = [{
        "session_id": "s1",
        "driver": "codex-app-server",
        "event_type": f"queued-{index}",
        "payload_json": json.dumps({"index": index}, ensure_ascii=False),
        "created_at": 100.0 + index,
    } for index in range(10)]
    for record in records:
        event_log._queue.put(record)
    sentinel = threading.Event()
    event_log._queue.put({"_flush_event": sentinel})
    worker = threading.Thread(target=event_log._worker_loop, daemon=True)
    worker.start()
    try:
        assert sentinel.wait(1.0)
        items = event_log.query("s1", limit=500)
        assert [item["eventType"] for item in items] == [
            f"queued-{index}" for index in range(10)]
    finally:
        event_log._stopped = True
        worker.join(timeout=2.0)


def test_w3_codex_known_notifications_not_archived(tmp_path, monkeypatch):
    import asyncio

    from bridge import codex_backend

    calls = []
    monkeypatch.setattr(
        native_event_log, "record_for_session",
        lambda sid, event_type, payload: calls.append(
            {"sessionId": sid, "eventType": event_type, "payload": payload}))
    monkeypatch.setattr(codex_backend, "handle_compact_notification", _async_noop)
    monkeypatch.setattr(codex_backend, "_route_subagent_notification", _async_false)
    codex_backend.registry.sessions.pop("codex-ignore-sid", None)
    try:
        known_methods = [
            "item/commandExecution/outputDelta",
            "item/reasoning/textDelta",
            "turn/diff/updated",
            "process/outputDelta",
            "item/fileChange/outputDelta",
        ]
        for method in known_methods:
            asyncio.run(codex_backend._on_notification(
                method, {"threadId": "codex-ignore-sid",
                         "itemId": "i1", "delta": "x"}))
        assert calls == []

        asyncio.run(codex_backend._on_notification(
            "vendor/unknownFutureEvent",
            {"threadId": "codex-ignore-sid", "value": 1}))
        assert calls == [{
            "sessionId": "codex-ignore-sid",
            "eventType": "codex:vendor/unknownFutureEvent",
            "payload": {"threadId": "codex-ignore-sid", "value": 1},
        }]
    finally:
        codex_backend.registry.sessions.pop("codex-ignore-sid", None)
