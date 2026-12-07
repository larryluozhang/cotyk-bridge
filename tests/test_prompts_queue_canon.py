"""list_prompts / get_session 的会话 id 归一（_canon_sid）回归。

背景（owner 2026-12-07 立项：native 会话经桥发消息提示"未送达，客户端已丢弃"）：
POST /prompts 端用 _canon_sid 把裸 uuid → session_ 前缀（原生真身），而
GET /sessions/{id}/prompts（list_prompts）与 GET /sessions/{id}（get_session）
此前直接拿 session_id 用——裸 id 访问 native 会话时：registry 查无此键、
转发原生 GET 404 → 队列空 / active null / busy false，客户端 reconcile 把
实际已入原生队列的 prompt 误标"未送达（服务端已丢弃）"，调度器/详情页误判
空闲。归一 _canon_sid 后与 POST 端、与直连原生一致。

纯 stdlib unittest 裸跑：python3 tests/test_prompts_queue_canon.py
直呼路由函数、用假 registry + 假原生 proxy，不启真桥。
"""
from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _ensure_api_importable():
    try:
        from bridge import api_sessions  # noqa: F401
        return
    except Exception:
        pass
    fastapi = types.ModuleType("fastapi")

    class APIRouter:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, *args, **kwargs):
            return lambda fn: fn

        def post(self, *args, **kwargs):
            return lambda fn: fn

        def websocket(self, *args, **kwargs):
            return lambda fn: fn

    class Query:
        def __init__(self, default=None, **kwargs):
            self.default = default

    fastapi.APIRouter = APIRouter
    fastapi.Query = Query
    for name in ("WebSocket", "WebSocketDisconnect", "Request", "FastAPI"):
        setattr(fastapi, name, object)
    responses = types.ModuleType("fastapi.responses")
    responses.Response = object
    responses.JSONResponse = object
    fastapi.responses = responses
    sys.modules["fastapi"] = fastapi
    sys.modules["fastapi.responses"] = responses


_ensure_api_importable()

from bridge import api_sessions, backend, wire_canonical  # noqa: E402
from bridge import kimi_native_proxy as _knp  # noqa: E402


class FakeRegistry:
    def __init__(self):
        self.sessions: dict[str, object] = {}

    def busy(self, session_id: str) -> bool:
        return False

    def get(self, session_id: str):
        return self.sessions.get(session_id)


class PromptsQueueCanonTest(unittest.TestCase):
    """list_prompts 对裸 uuid native 会话归一 session_ 前缀后转发原生。"""

    def setUp(self):
        self._old_root = wire_canonical.SESSIONS_ROOT
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self.fake = FakeRegistry()
        api_sessions._registry = lambda: self.fake
        backend.BACKEND = "kimi"
        # _canon_sid 早退分支查 backend.registry()（非 api_sessions._registry）：
        # 全量跑时该全局可能被其他测试污染成含 abc-123 的真注册表，导致早退不归一。
        # 显式桩成空注册表，隔离测试。
        self._br = mock.patch("bridge.backend.registry", lambda: self.fake, create=True)
        self._br.start()
        # 造原生会话目录 session_abc-123；直桩 find_session_dir 返回它，
        # 不受其他测试对 SESSIONS_ROOT 全局的污染（_canon_sid 内部就是调它）
        self._sess_dir = Path(tempfile.mkdtemp()) / "session_abc-123"
        self._sess_dir.mkdir(parents=True)
        self._finder = mock.patch.object(
            wire_canonical, "find_session_dir",
            lambda sid: self._sess_dir if sid == "session_abc-123" else None,
            create=True)
        self._finder.start()

    def tearDown(self):
        self._finder.stop()
        self._br.stop()
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry
        wire_canonical.SESSIONS_ROOT = self._old_root

    def test_list_prompts_bare_id_forward_native_with_canon(self):
        """裸 uuid 访问 native 会话：_canon_sid 归一后转发原生，原生队列透传。"""
        seen = {}

        def fake_get_prompts(sid):
            seen["sid"] = sid
            return (200, {"data": {"queued": [{
                "prompt_id": "q1", "status": "queued",
                "content": [{"type": "text", "text": "排队中"}]}],
                "active": None}})

        with mock.patch.object(_knp, "get_prompts", fake_get_prompts, create=True):
            res = api_sessions.list_prompts("abc-123", status="queued")
        self.assertEqual(seen["sid"], "session_abc-123",
                         "list_prompts 必须把裸 uuid 归一成 session_ 前缀再转发原生")
        data = res.get("data") or {}
        self.assertEqual(len(data.get("queued") or []), 1,
                         "原生队列必须原样透传，客户端才能看到排队消息，不再误标已丢弃")
        self.assertEqual(data["queued"][0]["prompt_id"], "q1")

    def test_list_prompts_other_status_not_canonicalized(self):
        """status != queued 时直接空态，不触发归一/原生查询（不改变既有语义）。"""
        called = []

        def fake_get_prompts(sid):
            called.append(sid)
            return (200, {"data": {"queued": [], "active": None}})

        with mock.patch.object(_knp, "get_prompts", fake_get_prompts, create=True):
            res = api_sessions.list_prompts("abc-123", status="done")
        self.assertIsNone((res.get("data") or {}).get("active"))
        self.assertEqual(called, [], "status!=queued 不得触发原生查询")

    def test_list_prompts_prefixed_id_unchanged(self):
        """已是 session_ 前缀的 id 原样转发原生（归一幂等）。"""
        seen = {}

        def fake_get_prompts(sid):
            seen["sid"] = sid
            return (200, {"data": {"queued": [], "active": None}})

        with mock.patch.object(_knp, "get_prompts", fake_get_prompts, create=True):
            api_sessions.list_prompts("session_abc-123", status="queued")
        self.assertEqual(seen["sid"], "session_abc-123")


class GetSessionCanonTest(unittest.TestCase):
    """get_session 对裸 uuid native 会话归一 session_ 前缀，busy 以原生 activity 为准。"""

    def setUp(self):
        self._old_root = wire_canonical.SESSIONS_ROOT
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self.fake = FakeRegistry()
        api_sessions._registry = lambda: self.fake
        backend.BACKEND = "kimi"
        # 与 PromptsQueueCanonTest 同口径：桩 backend.registry 隔离全量跑污染
        self._br = mock.patch("bridge.backend.registry", lambda: self.fake, create=True)
        self._br.start()
        self._sess_dir = Path(tempfile.mkdtemp()) / "session_abc-123"
        self._sess_dir.mkdir(parents=True)
        self._finder = mock.patch.object(
            wire_canonical, "find_session_dir",
            lambda sid: self._sess_dir if sid == "session_abc-123" else None,
            create=True)
        self._finder.start()

    def tearDown(self):
        self._finder.stop()
        self._br.stop()
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry
        wire_canonical.SESSIONS_ROOT = self._old_root

    def test_get_session_bare_id_busy_from_native_activity(self):
        """裸 uuid 详情：归一后 busy 反映原生 activity（不再恒 false）。"""
        import asyncio
        with mock.patch.object(
                _knp, "list_session_states",
                lambda: {"session_abc-123": {"activity": "turn",
                                             "pending_interaction": "none"}},
                create=True):
            res = asyncio.run(api_sessions.get_session("abc-123"))
        data = res.get("data") or {}
        self.assertEqual(data["id"], "session_abc-123")
        self.assertTrue(data["busy"], "裸 uuid native 会话详情 busy 必须为 true")


if __name__ == "__main__":
    unittest.main()
