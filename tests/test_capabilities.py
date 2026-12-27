from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path

import pytest

from bridge import api_interactions, api_sessions, backend, capabilities, driver_router, operation_manager, session_meta, ws
from bridge.drivers.base import ProviderDriver


@pytest.fixture
def isolated_meta(monkeypatch, tmp_path):
    monkeypatch.setattr(session_meta, "SESSIONS_META_DIR", tmp_path)
    monkeypatch.setattr(session_meta, "ensure_dirs", lambda: None)
    monkeypatch.setattr(session_meta, "load_bridge_id", lambda: "test-bridge")
    capabilities._version_cache.clear()
    return tmp_path


def _write_meta(tmp_path: Path, session_id: str, fields: dict) -> None:
    (tmp_path / f"{session_id}.json").write_text(
        json.dumps(fields, ensure_ascii=False))


@pytest.mark.parametrize("driver_id,provider,compact,steer,context_usage", [
    ("kimi-native", "kimi", "supported", "supported", "degraded"),
    ("kimi-sdk-legacy", "kimi", "unsupported", "supported", "supported"),
    ("kimi-acp-legacy", "kimi", "unsupported", "supported", "unsupported"),
    ("claude-stream-json", "claude", "degraded", "unsupported", "supported"),
    ("codex-app-server", "codex", "supported", "supported", "supported"),
])
def test_w2b_capability_matrix_and_values(
        isolated_meta, driver_id, provider, compact, steer, context_usage):
    sid = f"s-{driver_id}"
    _write_meta(isolated_meta, sid, {"driver": driver_id, "driver_version": "9.9.9"})
    info = capabilities.capabilities_for(sid)
    caps = info["capabilities"]
    assert info["driver"] == driver_id
    assert info["provider"] == provider
    assert info["harnessVersion"] == "9.9.9"
    assert caps["compact"] == compact
    assert caps["steer"] == steer
    assert caps["contextUsage"] == context_usage
    if driver_id == "kimi-native":
        assert set(caps["nativeCommands"]) == {"kimi.session.get_raw_state"}
    else:
        assert caps["nativeCommands"] == {}
    assert set(caps) == {
        "compact", "steer", "cancel", "fork", "undo", "contextUsage",
        "subagent", "interactions", "nativeCommands",
    }
    for key in set(caps) - {"nativeCommands"}:
        assert caps[key] in {"supported", "degraded", "unsupported"}


def test_w2b_unknown_values_normalize_to_unsupported(isolated_meta, monkeypatch):
    class FakeDriver(ProviderDriver):
        driver_id = "fake-cap"
        provider_name = "fake"

        def capabilities(self, session_id: str) -> dict:
            return {"compact": "unknown", "steer": "SUPPORTED", "cancel": "wat"}

        async def send_prompt(self, session_id, body):
            raise NotImplementedError

        async def steer(self, session_id, body):
            raise NotImplementedError

        async def cancel(self, session_id):
            raise NotImplementedError

        async def compact(self, session_id, op, emit):
            raise NotImplementedError

        async def undo(self, session_id, body):
            raise NotImplementedError

        async def fork(self, session_id, body):
            raise NotImplementedError

    monkeypatch.setattr(driver_router, "resolve_driver_id", lambda sid: "fake-cap")
    monkeypatch.setattr(driver_router, "get_driver_by_id", lambda did: FakeDriver())
    caps = capabilities.capabilities_for("s-fake")["capabilities"]
    assert caps["compact"] == "unsupported"
    assert caps["steer"] == "supported"
    assert caps["cancel"] == "unsupported"


def test_w2b_deleted_session_write_caps_unsupported(isolated_meta):
    sid = "s-deleted"
    _write_meta(isolated_meta, sid, {
        "driver": "kimi-native", "deleted": True, "driver_version": "2.0.0"})
    caps = capabilities.capabilities_for(sid)["capabilities"]
    for key in ("steer", "cancel", "compact", "fork", "undo"):
        assert caps[key] == "unsupported"
    assert caps["contextUsage"] == "degraded"
    assert caps["subagent"] == "supported"


def test_w2b_status_op_flat_fields_match_capabilities(isolated_meta):
    sid = "s-status"
    _write_meta(isolated_meta, sid, {"driver": "codex-app-server", "driver_version": "0.51.0"})
    op = operation_manager._status_op(sid, True, "codex-app-server")
    expected = capabilities.capabilities_for(sid)
    assert op["op"] == "session.status"
    assert op["sessionId"] == sid
    assert op["status"] == "running"
    assert op["busy"] is True
    assert op["externalActive"] is False
    assert op["driver"] == expected["driver"] == "codex-app-server"
    assert op["provider"] == expected["provider"] == "codex"
    assert op["harnessVersion"] == expected["harnessVersion"] == "0.51.0"
    assert op["capabilities"] == expected["capabilities"]
    assert "unknown" not in {v for k, v in op["capabilities"].items()
                             if k != "nativeCommands"}


def test_w2b_get_session_detail_includes_driver_and_capabilities(
        isolated_meta, monkeypatch):
    sid = "s-detail"
    _write_meta(isolated_meta, sid, {"driver": "claude-stream-json", "backend": "claude"})

    class Reg:
        sessions = {}

        def busy(self, _sid):
            return False

    monkeypatch.setattr(api_sessions, "_registry", lambda: Reg())
    monkeypatch.setattr(api_sessions.jsonl_store, "session_usage", lambda _sid: (0, 0))

    data = asyncio.run(api_sessions.get_session(sid))["data"]
    assert data["driver"] == "claude-stream-json"
    assert data["capabilities"] == capabilities.capabilities_for(sid)["capabilities"]
    assert set(data["capabilities"]) >= {
        "compact", "steer", "cancel", "fork", "undo", "contextUsage"}


def test_w2b_create_native_binds_native(isolated_meta, monkeypatch, tmp_path):
    from bridge import kimi_native_proxy, runtime_config

    monkeypatch.setattr(backend, "BACKEND", "kimi")
    monkeypatch.setattr(runtime_config, "kimi_native_first_create", lambda: True)
    async def _ok(*_a, **_kw):
        return None
    monkeypatch.setattr(api_sessions, "_native_model_availability_gate", _ok)
    monkeypatch.setattr(kimi_native_proxy, "create_session", lambda **_kw: {
        "id": "session_native_bind", "workspace_id": "wd_x",
        "workspace_root": str(tmp_path), "title": "native",
    })
    resp = asyncio.run(api_sessions.create_session({
        "metadata": {"cwd": str(tmp_path), "title": "native"}}))
    assert resp["code"] == 0, resp
    sid = resp["data"]["id"]
    assert sid == "session_native_bind"
    assert session_meta.get(sid)["driver"] == "kimi-native"


def test_w2b_create_native_fallback_binds_sdk(isolated_meta, monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "kimi")

    async def _fallback(*_a, **_kw):
        return None, True
    monkeypatch.setattr(api_sessions, "_try_create_native_kimi_session", _fallback)

    resp = asyncio.run(api_sessions.create_session({
        "metadata": {"cwd": "/tmp/project", "title": "sdk"}}))
    assert resp["code"] == 0, resp
    sid = resp["data"]["id"]
    assert session_meta.get(sid)["driver"] == "kimi-sdk-legacy"
    assert session_meta.get(sid)["origin"] == "bridge_owned"


def test_w2b_create_claude_binds_claude(isolated_meta, monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "claude")
    resp = asyncio.run(api_sessions.create_session({
        "metadata": {"cwd": "/tmp/project", "title": "claude"}}))
    assert resp["code"] == 0, resp
    assert session_meta.get(resp["data"]["id"])["driver"] == "claude-stream-json"


def test_w2b_create_codex_binds_codex(isolated_meta, monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "codex")

    async def _create(_cwd, _workspace_id):
        return {"id": "codex-tid", "title": "codex"}
    monkeypatch.setattr(api_sessions.backend, "create_session", _create)

    resp = asyncio.run(api_sessions.create_session({
        "metadata": {"cwd": "/tmp/project", "title": "codex"}}))
    assert resp["code"] == 0, resp
    assert resp["data"]["id"] == "codex-tid"
    assert session_meta.get("codex-tid")["driver"] == "codex-app-server"


class _FakeWs:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


def test_w2b_subscribe_v3_sends_status_with_capabilities(isolated_meta):
    sid = "s-sub"
    _write_meta(isolated_meta, sid, {"driver": "kimi-native"})
    fake_ws = _FakeWs()
    sub = ws.Sub(fake_ws, "v3")
    asyncio.run(ws._handle_subscribe_v3(fake_ws, sub, sid, None))
    assert fake_ws.sent[0]["type"] == "subscribed"
    status_frames = [
        f for f in fake_ws.sent
        if f.get("type") == "transcript.ops"
        for op in f.get("payload", {}).get("ops", [])
        if op.get("op") == "session.status"
    ]
    assert status_frames
    op = status_frames[-1]["payload"]["ops"][0]
    assert op["sessionId"] == sid
    assert op["driver"] == "kimi-native"
    assert "capabilities" in op
    assert op["capabilities"]["compact"] == "supported"


def test_w2b_subscribe_v2_status_after_reset_does_not_change_reset_frame(isolated_meta):
    sid = "s-reset"
    _write_meta(isolated_meta, sid, {"driver": "claude-stream-json"})
    fake_ws = _FakeWs()
    asyncio.run(ws._send_reset(fake_ws, sid))
    assert fake_ws.sent[0]["type"] == "transcript.reset"
    assert "snapshot" in fake_ws.sent[0]["payload"]
    status_ops = [
        op for f in fake_ws.sent
        for op in f.get("payload", {}).get("ops", [])
        if op.get("op") == "session.status"
    ]
    assert status_ops and status_ops[0]["capabilities"]["compact"] == "degraded"


def test_w2b_api_interactions_has_zero_backend_special_cases():
    src = Path("bridge/api_interactions.py").read_text(encoding="utf-8")
    assert src.count("backend.is_codex(") == 0
    assert src.count("backend.is_kimi(") == 0


def test_w2b_api_sessions_special_cases_are_whitelisted():
    src = Path("bridge/api_sessions.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    markers = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = ast.get_source_segment(src, node) or ""
            count = body.count("is_kimi(") + body.count("is_codex(")
            if count:
                markers[node.name] = count
    assert set(markers) <= api_sessions._LEGACY_AGGREGATE_EXEMPT
    for name in ("create_session", "get_session", "get_messages", "send_prompt",
                 "steer_prompts", "list_approvals", "list_questions"):
        assert name not in markers
