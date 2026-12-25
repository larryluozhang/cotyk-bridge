"""compact 独立 turn 语义（CMP-UX-20261208-2，B 档）：压缩后不续接被打断的工作。

产品语义取 B（契约推荐）：压缩=暂停工作。压缩前若有活跃工作，压缩成功后
响应显式带 `prior_work_interrupted` + `notice`，并由桥写审计事件；不再静默
中断（此前用户以为压缩完会接着跑）。
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

from bridge import api_sessions
from bridge import operation_manager as om_mod
from bridge.compact_drivers import CompactOutcome


@pytest.fixture
def quiet(monkeypatch):
    """隔离外部依赖：不连原生服务、不写真实审计文件。"""
    monkeypatch.setattr(api_sessions, "is_native_session", lambda sid: False)
    events = []

    class _Audit:
        @staticmethod
        def log_event(**kw):
            events.append(kw)
            return kw

    import bridge.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log_event", _Audit.log_event, raising=False)
    return events


def _install_opmgr(monkeypatch):
    """P0 Wave 1：隔离 operations.db，并让 native Driver 立即返回指定结果。"""
    def _install(outcome: CompactOutcome):
        tmp = tempfile.TemporaryDirectory()
        mgr = om_mod.OperationManager(
            db_path=Path(tmp.name) / "operations.db",
            broadcast_fn=lambda sid, ops: None)
        monkeypatch.setattr(om_mod, "op_manager", mgr)

        async def _runner(session_id, op, emit):
            return outcome

        monkeypatch.setattr(
            "bridge.compact_drivers.run_compact_for_session", _runner)
        return tmp, mgr
    return _install

def _install_sess(monkeypatch, *, busy):
    sent = []

    class _Sess:
        def __init__(self):
            self.busy = busy
            self._mode = "auto"
            self._handle = type("H", (), {"cfg": ("", "auto")})()

        async def send(self, content, model, plan_mode, permission_mode):
            sent.append(content)
            return "running"

    sess = _Sess()
    monkeypatch.setattr(api_sessions, "_registry",
                        lambda: type("R", (), {"get": staticmethod(lambda sid: sess),
                                               "busy": staticmethod(lambda sid: sess.busy)})())
    return sent


class TestCompactPriorWork:
    def test_opmgr_notice_when_prior_work_active(self, quiet, monkeypatch):
        # 原生侧 activity=turn → 有活跃工作
        import bridge.kimi_native_proxy as npx
        monkeypatch.setattr(api_sessions, "is_native_session", lambda sid: True)
        monkeypatch.setattr(npx, "list_session_states",
                            lambda: {"s1": {"activity": "turn"}}, raising=False)

        async def _read(sid):
            return ([{"role": "user",
                      "content": [{"type": "text", "text": "把网关重构成 A 正典路线"}]}], 1)
        monkeypatch.setattr(api_sessions, "_read_all_messages", _read)

        install = _install_opmgr(monkeypatch)
        tmp, mgr = install(CompactOutcome(
            "succeeded", result={"tokensBefore": 9, "tokensAfter": 4,
                                 "compactedCount": 2}))
        monkeypatch.setattr(api_sessions, "backend",
                            type("B", (), {"is_codex": staticmethod(lambda: False),
                                           "is_kimi": staticmethod(lambda: True)}))
        try:
            resp = asyncio.run(api_sessions.compact_session("s1"))
        finally:
            asyncio.run(mgr.shutdown())
            tmp.cleanup()
        data = resp["data"]
        assert data["prior_work_interrupted"] is True
        assert "未继续" in data["notice"]
        assert "A 正典路线" in data["prior_instruction"]
        assert quiet and quiet[0]["event"] == "session_compact_prior_work_interrupted"

    def test_opmgr_no_notice_when_idle(self, quiet, monkeypatch):
        import bridge.kimi_native_proxy as npx
        monkeypatch.setattr(api_sessions, "is_native_session", lambda sid: True)
        monkeypatch.setattr(npx, "list_session_states",
                            lambda: {"s1": {"activity": "idle"}}, raising=False)

        install = _install_opmgr(monkeypatch)
        tmp, mgr = install(CompactOutcome(
            "succeeded", result={"tokensBefore": 9, "tokensAfter": 4,
                                 "compactedCount": 2}))
        monkeypatch.setattr(api_sessions, "backend",
                            type("B", (), {"is_codex": staticmethod(lambda: False),
                                           "is_kimi": staticmethod(lambda: True)}))
        try:
            resp = asyncio.run(api_sessions.compact_session("s1"))
        finally:
            asyncio.run(mgr.shutdown())
            tmp.cleanup()
        data = resp["data"]
        # P0 归一成功 data：压缩真实完成，与旧版空 dict 不同。
        assert data["state"] == "succeeded"
        assert quiet == []

    def test_opmgr_does_not_inject_continuation_prompt(self, quiet, monkeypatch):
        """P0：SDK 会话不支持可靠压缩，绝不注入 /compact，也绝不静默假成功。"""
        sent = _install_sess(monkeypatch, busy=False)
        monkeypatch.setattr(api_sessions, "backend",
                            type("B", (), {"is_codex": staticmethod(lambda: False),
                                           "is_kimi": staticmethod(lambda: True)}))
        install = _install_opmgr(monkeypatch)
        tmp, mgr = install(CompactOutcome(
            "failed", error={"code": "driver.capability_unsupported",
                             "message": "旧版桥内嵌 Kimi 会话不支持可靠压缩",
                             "providerCode": None}))
        try:
            resp = asyncio.run(api_sessions.compact_session("s2"))
        finally:
            asyncio.run(mgr.shutdown())
            tmp.cleanup()

        assert sent == []
        assert resp["code"] == 40911
