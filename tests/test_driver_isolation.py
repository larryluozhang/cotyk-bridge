from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from bridge import api_interactions, api_sessions, backend, compact_drivers, driver_router, session_meta
from bridge.drivers import DRIVERS, get_driver_class
from bridge.drivers.base import TurnResult


@pytest.fixture
def isolated_meta(monkeypatch, tmp_path):
    monkeypatch.setattr(session_meta, "SESSIONS_META_DIR", tmp_path)
    monkeypatch.setattr(session_meta, "ensure_dirs", lambda: None)
    monkeypatch.setattr(session_meta, "load_bridge_id", lambda: "test-bridge")
    return tmp_path


def _write_meta(tmp_path: Path, session_id: str, fields: dict) -> None:
    (tmp_path / f"{session_id}.json").write_text(
        json.dumps(fields, ensure_ascii=False))


def _ok_outcome(result=None):
    return compact_drivers.CompactOutcome("succeeded", result=result or {})


def test_w2a_compact_dispatches_by_session_driver(isolated_meta, monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "kimi")
    cases = {
        "s-claude": "claude-stream-json",
        "s-codex": "codex-app-server",
        "s-native": "kimi-native",
        "s-sdk": "kimi-sdk-legacy",
        "s-acp": "kimi-acp-legacy",
    }
    for sid, driver_id in cases.items():
        _write_meta(isolated_meta, sid, {"driver": driver_id})
        assert driver_router.resolve_driver_id(sid) == driver_id

    calls: list[tuple[str, str]] = []
    originals = {}
    for driver_id in set(cases.values()):
        cls = get_driver_class(driver_id)
        originals[driver_id] = cls.compact

        async def _compact(self, session_id, op, emit, _did=driver_id):
            calls.append((_did, session_id))
            return _ok_outcome()

        monkeypatch.setattr(cls, "compact", _compact)

    async def _emit(_kind, _payload=None):
        return None

    try:
        for sid in cases:
            out = asyncio.run(
                compact_drivers.run_compact_for_session(sid, {}, _emit))
            assert out.state == "succeeded"
    finally:
        for driver_id, fn in originals.items():
            setattr(get_driver_class(driver_id), "compact", fn)

    assert calls == [(cases[sid], sid) for sid in cases]
    assert all(driver_id != "claude-stream-json" for driver_id, sid in calls
               if sid == "s-acp")


def test_w2a_kimi_acp_compact_is_unsupported_not_claude(isolated_meta, monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "kimi")
    _write_meta(isolated_meta, "s-acp-only", {"driver": "kimi-acp-legacy"})
    called = []

    async def _claude(*_a, **_kw):
        called.append("claude")
        return _ok_outcome()

    monkeypatch.setattr(compact_drivers, "run_claude_compact", _claude)

    async def _emit(_kind, _payload=None):
        return None

    out = asyncio.run(
        compact_drivers.run_compact_for_session("s-acp-only", {}, _emit))
    assert called == []
    assert out.state == "failed"
    assert out.error["code"] == "driver.capability_unsupported"


def test_w2a_prompt_and_cancel_use_session_driver(isolated_meta, monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "kimi")
    cases = {
        "s-prompt-claude": "claude-stream-json",
        "s-prompt-codex": "codex-app-server",
        "s-cancel-native": "kimi-native",
    }
    for sid, driver_id in cases.items():
        _write_meta(isolated_meta, sid, {"driver": driver_id})

    calls: list[tuple[str, str, str]] = []

    async def _send_prompt(self, session_id, body, _did=None):
        calls.append((_did, session_id, "send_prompt"))
        return TurnResult(data={"status": "running"})

    async def _cancel(self, session_id, _did=None):
        calls.append((_did, session_id, "cancel"))
        return TurnResult(data={"ok": True})

    def _claude_send(self, session_id, body):
        return _send_prompt(self, session_id, body,
                            _did="claude-stream-json")

    def _codex_send(self, session_id, body):
        return _send_prompt(self, session_id, body,
                            _did="codex-app-server")

    def _native_cancel(self, session_id):
        return _cancel(self, session_id, _did="kimi-native")

    monkeypatch.setattr(
        get_driver_class("claude-stream-json"), "send_prompt", _claude_send)
    monkeypatch.setattr(
        get_driver_class("codex-app-server"), "send_prompt", _codex_send)
    monkeypatch.setattr(
        get_driver_class("kimi-native"), "cancel", _native_cancel)

    asyncio.run(api_sessions.send_prompt(
        "s-prompt-claude", {"content": [{"type": "text", "text": "hi"}]}))
    asyncio.run(api_sessions.send_prompt(
        "s-prompt-codex", {"content": [{"type": "text", "text": "hi"}]}))
    asyncio.run(api_interactions.cancel_turn("s-cancel-native"))

    assert calls == [
        ("claude-stream-json", "s-prompt-claude", "send_prompt"),
        ("codex-app-server", "s-prompt-codex", "send_prompt"),
        ("kimi-native", "s-cancel-native", "cancel"),
    ]


def test_w2a_unbound_legacy_meta_defaults_to_claude(isolated_meta, monkeypatch):
    monkeypatch.setattr(api_sessions, "is_native_session", lambda sid: False)
    monkeypatch.setattr(driver_router, "_native_wire_path", lambda sid: None)
    advertised = isolated_meta / ".claude-bridge" / "sessions"
    advertised.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(session_meta, "SESSIONS_META_DIR", advertised)
    _write_meta(advertised, "s-legacy", {"backend": "", "origin": ""})
    assert driver_router.resolve_driver_id("s-legacy") == "claude-stream-json"


def test_w2a_unmarked_kimi_meta_resolves_sdk(isolated_meta, monkeypatch):
    monkeypatch.setattr(api_sessions, "is_native_session", lambda sid: False)
    monkeypatch.setattr(driver_router, "_native_wire_path", lambda sid: None)
    kimi_dir = isolated_meta / ".kimi-bridge" / "sessions"
    kimi_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(session_meta, "SESSIONS_META_DIR", kimi_dir)
    _write_meta(kimi_dir, "s-kimi-legacy", {"backend": "", "origin": ""})
    assert driver_router.resolve_driver_id("s-kimi-legacy") == "kimi-sdk-legacy"


def test_w2a_create_session_rejects_cross_harness_driver(isolated_meta, monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "kimi")
    resp = asyncio.run(api_sessions.create_session({
        "driver": "claude-stream-json",
        "metadata": {"cwd": "", "title": "explicit"},
    }))
    assert resp["code"] == 40001


def test_w2a_create_session_kimi_defaults_to_sdk(isolated_meta, monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "kimi")
    created = asyncio.run(api_sessions.create_session({
        "metadata": {"cwd": "", "title": "plain", "dispatch_id": "d1"},
    }))
    sid = created["data"]["id"]
    assert session_meta.get(sid)["driver"] == "kimi-sdk-legacy"


def test_w2a_compact_native_routes_through_operation_manager(
        isolated_meta, monkeypatch):
    from bridge import operation_manager as om_mod

    sid = "s-native-compact"
    _write_meta(isolated_meta, sid, {"driver": "kimi-native"})
    mgr = om_mod.OperationManager(
        db_path=isolated_meta / f"{sid}.db",
        broadcast_fn=lambda _sid, _ops: None)

    async def _runner(_sid, _op, _emit):
        return _ok_outcome({"tokensBefore": 10, "tokensAfter": 4})

    mgr._runner = _runner
    monkeypatch.setattr(om_mod, "op_manager", mgr)
    try:
        resp = asyncio.run(api_sessions.compact_session(sid))
        # 终态经 OperationManager 统一映射：成功回 HTTP 200 + code=0。
        assert resp["code"] == 0
    finally:
        asyncio.run(mgr.shutdown())


def test_w2a_get_session_returns_driver(isolated_meta, monkeypatch):
    _write_meta(isolated_meta, "s-detail", {
        "driver": "codex-app-server",
        "backend": "codex",
    })

    class _Reg:
        sessions = {}

        def busy(self, _sid):
            return False

        def pending_interaction(self, _sid):
            return "none"

    async def _usage(sid):
        return 0, 0

    monkeypatch.setattr(backend, "is_codex", lambda: True)
    monkeypatch.setattr(api_sessions, "_registry", lambda: _Reg())
    monkeypatch.setattr(backend, "session_usage", _usage)
    # codex get_session 会读 rollout path；隔离为 None 保持辅助字段为空
    from bridge import codex_backend
    monkeypatch.setattr(codex_backend, "_find_rollout_path", lambda sid: None)

    resp = asyncio.run(api_sessions.get_session("s-detail"))
    assert resp["data"]["driver"] == "codex-app-server"


def test_w2a_compact_http_contract_codes(isolated_meta, monkeypatch):
    from bridge import operation_manager as om_mod

    async def _run_for(sid, outcome):
        _write_meta(isolated_meta, sid, {"driver": "kimi-sdk-legacy"})
        mgr = om_mod.OperationManager(
            db_path=isolated_meta / f"{sid}.db",
            broadcast_fn=lambda _sid, _ops: None)

        async def _runner(_sid, _op, _emit):
            return outcome

        mgr._runner = _runner
        monkeypatch.setattr(om_mod, "op_manager", mgr)
        try:
            return await api_sessions.compact_session(sid)
        finally:
            await mgr.shutdown()

    resp_unsupported = asyncio.run(_run_for(
        "s-http-sdk",
        compact_drivers.CompactOutcome(
            "failed",
            {"code": "driver.capability_unsupported",
             "message": "不支持可靠压缩", "providerCode": None}),
    ))
    assert resp_unsupported["code"] == 40911

    resp_empty = asyncio.run(_run_for(
        "s-http-empty",
        compact_drivers.CompactOutcome(
            "failed",
            {"code": "compact.no_work", "message": "No messages",
             "providerCode": None}),
    ))
    assert resp_empty["code"] == 40910


def test_w2a_send_prompt_model_gate_preserves_error_envelope(
        isolated_meta, monkeypatch):
    """JSONResponse(400, code=40001) 必须完整透传，不得被吞成 code=0,msg=ok。"""
    from fastapi.responses import JSONResponse

    async def _deny_gate(model):
        return JSONResponse(
            status_code=400,
            content={"code": 40001, "msg": "MODEL_DENIED by pool",
                     "data": {"status": "error"}})

    class _Sess:
        async def send(self, **_kw):
            raise AssertionError("model gate must short-circuit before send")

    class _Reg:
        sessions = {"s-gate": _Sess()}

        def get(self, sid):
            return self.sessions.get(sid)

    monkeypatch.setattr(backend, "BACKEND", "claude")
    _write_meta(isolated_meta, "s-gate",
                {"driver": "claude-stream-json", "title": "t",
                 "title_pinned": True, "permission_mode": "manual"})
    monkeypatch.setattr(api_sessions, "_registry", lambda: _Reg())
    monkeypatch.setattr(api_sessions, "_model_gate", _deny_gate)

    res = asyncio.run(api_sessions._send_registry_prompt(
        "s-gate", {"content": [{"type": "text", "text": "hi"}]},
        content=[{"type": "text", "text": "hi"}]))
    assert res.code == 40001
    assert res.http_status == 400
    assert res.msg
    assert res.data


def test_w2a_turn_result_preserves_native_jsonresponse(
        isolated_meta, monkeypatch):
    """_route_native_prompt 返回 503 JSONResponse 时应透传 code=50301。"""
    from fastapi.responses import JSONResponse

    async def _route_native(session_id, content, body):
        return JSONResponse(
            status_code=503,
            content={"code": 50301, "msg": "native unreachable",
                     "data": {"status": "native_unreachable"}})

    monkeypatch.setattr(api_sessions, "_route_native_prompt", _route_native)
    _write_meta(isolated_meta, "s-native-503", {"driver": "kimi-native"})
    from bridge import kimi_native_ws
    monkeypatch.setattr(kimi_native_ws, "ensure_subscribed", lambda sid: None)

    from bridge.drivers.kimi_native import KimiNativeDriver
    driver = KimiNativeDriver()
    res = asyncio.run(driver.send_prompt(
        "s-native-503", {"content": [{"type": "text", "text": "hi"}]}))
    assert res.code == 50301
    assert res.http_status == 503
    assert res.msg


def test_w2a_create_session_kimi_native_rejected_for_sdk_path(
        isolated_meta, monkeypatch):
    """显式 kimi-native 叠加 dispatch_id/worktree 不得冻结绑成 kimi-native。"""
    monkeypatch.setattr(backend, "BACKEND", "kimi")
    resp = asyncio.run(api_sessions.create_session({
        "driver": "kimi-native",
        "metadata": {"cwd": "", "title": "dispatch", "dispatch_id": "d1"},
    }))
    assert resp["code"] == 40001


def test_w2a_create_session_rejects_unregistered_driver(
        isolated_meta, monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "kimi")
    resp = asyncio.run(api_sessions.create_session({
        "driver": "nonexistent-driver",
        "metadata": {"cwd": "", "title": "bad"},
    }))
    assert resp["code"] == 40001


def test_w2a_claude_codex_steer_uses_queued_hint_false(
        isolated_meta, monkeypatch):
    """Claude/Codex steer 必须 queued_hint=False（仅 kimi 系为 True）。"""
    calls = []

    async def _steer_registry(session_id, prompt_ids, queued_hint):
        calls.append((session_id, queued_hint))
        return TurnResult(data={"steered": True, "prompt_ids": prompt_ids})

    monkeypatch.setattr(api_sessions, "_steer_registry", _steer_registry)

    from bridge.drivers.claude_stream_json import ClaudeStreamJsonDriver
    from bridge.drivers.codex_app_server import CodexAppServerDriver
    body = {"prompt_ids": ["p1"]}
    asyncio.run(ClaudeStreamJsonDriver().steer("s-claude", body))
    asyncio.run(CodexAppServerDriver().steer("s-codex", body))
    assert calls == [("s-claude", False), ("s-codex", False)]
