"""compact 独立 turn 语义（CMP-UX-20261208-2，B 档）：压缩后不续接被打断的工作。

产品语义取 B（契约推荐）：压缩=暂停工作。压缩前若有活跃工作，压缩成功后
响应显式带 `prior_work_interrupted` + `notice`，并由桥写审计事件；不再静默
中断（此前用户以为压缩完会接着跑）。
"""
from __future__ import annotations

import asyncio

import pytest

from bridge import api_sessions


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
    def test_notice_when_prior_work_active(self, quiet, monkeypatch):
        # 原生侧 activity=turn → 有活跃工作
        import bridge.kimi_native_proxy as npx
        monkeypatch.setattr(api_sessions, "is_native_session", lambda sid: True)
        monkeypatch.setattr(npx, "list_session_states",
                            lambda: {"s1": {"activity": "turn"}}, raising=False)

        async def _read(sid):
            return ([{"role": "user",
                      "content": [{"type": "text", "text": "把网关重构成 A 正典路线"}]}], 1)
        monkeypatch.setattr(api_sessions, "_read_all_messages", _read)

        class _OK:
            @staticmethod
            def run_session_action(sid, action):
                return (200, {"code": 0, "data": {}})
        monkeypatch.setattr(npx, "run_session_action",
                            _OK.run_session_action, raising=False)
        monkeypatch.setattr(api_sessions, "backend",
                            type("B", (), {"is_codex": staticmethod(lambda: False),
                                           "is_kimi": staticmethod(lambda: True)}))

        resp = asyncio.run(api_sessions.compact_session("s1"))
        data = resp["data"]
        assert data["prior_work_interrupted"] is True
        assert "未继续" in data["notice"]
        assert "A 正典路线" in data["prior_instruction"]
        assert quiet and quiet[0]["event"] == "session_compact_prior_work_interrupted"

    def test_no_notice_when_idle(self, quiet, monkeypatch):
        import bridge.kimi_native_proxy as npx
        monkeypatch.setattr(api_sessions, "is_native_session", lambda sid: True)
        monkeypatch.setattr(npx, "list_session_states",
                            lambda: {"s1": {"activity": "idle"}}, raising=False)

        class _OK:
            @staticmethod
            def run_session_action(sid, action):
                return (200, {"code": 0, "data": {}})
        monkeypatch.setattr(npx, "run_session_action",
                            _OK.run_session_action, raising=False)
        monkeypatch.setattr(api_sessions, "backend",
                            type("B", (), {"is_codex": staticmethod(lambda: False),
                                           "is_kimi": staticmethod(lambda: True)}))

        resp = asyncio.run(api_sessions.compact_session("s1"))
        assert resp["data"] == {}
        assert quiet == []

    def test_does_not_inject_continuation_prompt(self, quiet, monkeypatch):
        """B 档语义：绝不自动注入「继续：xxx」隐式 prompt。"""
        sent = _install_sess(monkeypatch, busy=False)
        monkeypatch.setattr(api_sessions, "backend",
                            type("B", (), {"is_codex": staticmethod(lambda: False),
                                           "is_kimi": staticmethod(lambda: True)}))

        asyncio.run(api_sessions.compact_session("s2"))

        assert sent == [[{"type": "text", "text": "/compact"}]]
