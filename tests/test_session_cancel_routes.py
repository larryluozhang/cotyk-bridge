"""会话 cancel 路由回归：`:cancel` 与 `/cancel` 同 handler 同语义。

背景（2026-12-07 桌面端「中断会话」HTTP 405 事故）：桌面 Api.abortSession
先 POST /api/v1/sessions/{id}:cancel（v2.7.0 首选），仅 404 回退 :abort，
405 直接抛错。桥此前无 `:cancel` 会话级路由——Starlette 将路径按
GET /api/v1/sessions/{session_id}（路径参数 [^/]+ 吞冒号后缀）部分匹配，
方法不符回 405（Allow: GET 实证）。修复：cancel_turn 同函数挂两个式
的 @router.post；native 会话先行判定并代理转发原生 :cancel
（kimi_native_proxy.cancel_session 内部对老版 CLI 回退原生 :abort），
bridge/SDK 会话保持 registry interrupt 原语义（修复前 /cancel 对 native
会话恒 ok:false 的假成功一并根治）。

纯 stdlib unittest 裸跑：python3 tests/test_session_cancel_routes.py
不真起原生服务/不触真实桥数据：patch is_native_session /
kimi_native_proxy.cancel_session / api_interactions._registry。
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import api_interactions, api_sessions, authz, kimi_native_proxy
from bridge.kimi_native_proxy import NativeProxyError


class FakeSession:
    def __init__(self, busy: bool = False):
        self.session_id = "s1"
        self.busy = busy
        self.interrupted = False

    async def interrupt(self) -> None:
        self.interrupted = True


class Registry:
    def __init__(self, *sessions):
        self.sessions = {getattr(s, "session_id", "s1"): s for s in sessions}


class CancelTurnHandlerTests(unittest.IsolatedAsyncioTestCase):
    """handler 级：同函数双路由背后的实现语义。"""

    async def test_bridge_busy_interrupts(self):
        sess = FakeSession(busy=True)
        with patch.object(api_sessions, "is_native_session",
                          lambda sid: False), \
             patch.object(api_interactions, "_registry",
                          return_value=Registry(sess)):
            data = (await api_interactions.cancel_turn("s1"))["data"]
        self.assertTrue(data["ok"])
        self.assertTrue(sess.interrupted)

    async def test_bridge_idle_idempotent(self):
        sess = FakeSession(busy=False)
        with patch.object(api_sessions, "is_native_session",
                          lambda sid: False), \
             patch.object(api_interactions, "_registry",
                          return_value=Registry(sess)):
            data = (await api_interactions.cancel_turn("s1"))["data"]
        self.assertFalse(data["ok"])
        self.assertFalse(sess.interrupted)

    async def test_bridge_unknown_session(self):
        with patch.object(api_sessions, "is_native_session",
                          lambda sid: False), \
             patch.object(api_interactions, "_registry",
                          return_value=Registry()):
            data = (await api_interactions.cancel_turn("ghost"))["data"]
        self.assertFalse(data["ok"])

    async def test_native_forwards_and_reports_ok(self):
        calls = []

        def fake_cancel(sid):
            calls.append(sid)
            return 200, {"code": 0, "data": {"cancelled": True}}

        with patch.object(api_sessions, "is_native_session",
                          lambda sid: True), \
             patch.object(kimi_native_proxy, "cancel_session", fake_cancel):
            resp = await api_interactions.cancel_turn("n1")
        self.assertEqual(calls, ["n1"])
        self.assertEqual(resp["code"], 0)
        self.assertTrue(resp["data"]["ok"])

    async def test_native_unreachable_503(self):
        def boom(sid):
            raise NativeProxyError(None, b"", "connection refused")

        with patch.object(api_sessions, "is_native_session",
                          lambda sid: True), \
             patch.object(kimi_native_proxy, "cancel_session", boom):
            resp = await api_interactions.cancel_turn("n1")
        self.assertEqual(resp.status_code, 503)
        self.assertIn("50301", resp.body.decode())

    async def test_native_5xx_passthrough(self):
        def boom(sid):
            raise NativeProxyError(502, b"{}", "原生服务 502")

        with patch.object(api_sessions, "is_native_session",
                          lambda sid: True), \
             patch.object(kimi_native_proxy, "cancel_session", boom):
            resp = await api_interactions.cancel_turn("n1")
        self.assertEqual(resp.status_code, 502)

    async def test_native_rejection_passthrough_code_msg(self):
        err = NativeProxyError(200, b"", "No messages to cancel")
        err.parsed = {"code": 40910, "msg": "No messages to cancel"}

        def boom(sid):
            raise err

        with patch.object(api_sessions, "is_native_session",
                          lambda sid: True), \
             patch.object(kimi_native_proxy, "cancel_session", boom):
            resp = await api_interactions.cancel_turn("n1")
        self.assertEqual(resp["code"], 40910)
        self.assertEqual(resp["msg"], "No messages to cancel")
        self.assertFalse(resp["data"]["ok"])


class CancelRouteTests(unittest.TestCase):
    """路由级：两式共存、:cancel 不再落入 GET 会话详情路由的 405。"""

    @classmethod
    def setUpClass(cls):
        from bridge import main as m
        cls._authz_patch = patch.object(authz, "check_permission",
                                        return_value=None)
        cls._authz_patch.start()
        cls.addClassCleanup(cls._authz_patch.stop)
        from fastapi.testclient import TestClient
        cls.client = TestClient(m.app, raise_server_exceptions=False,
                                base_url="http://localhost")

    def test_openapi_has_both_cancel_routes(self):
        spec = self.client.get("/openapi.json").json()
        post_paths = {p for p, ops in spec["paths"].items()
                      if "post" in ops}
        self.assertIn("/api/v1/sessions/{session_id}/cancel", post_paths)
        self.assertIn("/api/v1/sessions/{session_id}:cancel", post_paths)

    def test_colon_cancel_no_longer_405(self):
        with patch.object(api_sessions, "is_native_session",
                          lambda sid: False), \
             patch.object(api_interactions, "_registry",
                          return_value=Registry()):
            colon = self.client.post(
                "/api/v1/sessions/ghost_x:cancel")
            slash = self.client.post(
                "/api/v1/sessions/ghost_x/cancel")
        self.assertEqual(colon.status_code, 200)
        self.assertEqual(slash.status_code, 200)
        self.assertEqual(colon.json(), slash.json())
        self.assertFalse(colon.json()["data"]["ok"])

    def test_colon_and_slash_match_busy_bridge_session(self):
        sess = FakeSession(busy=True)
        with patch.object(api_sessions, "is_native_session",
                          lambda sid: False), \
             patch.object(api_interactions, "_registry",
                          return_value=Registry(sess)):
            colon = self.client.post("/api/v1/sessions/s1:cancel")
            sess.interrupted = False
            slash = self.client.post("/api/v1/sessions/s1/cancel")
        self.assertEqual(colon.status_code, 200)
        self.assertEqual(slash.status_code, 200)
        self.assertTrue(colon.json()["data"]["ok"])
        self.assertTrue(slash.json()["data"]["ok"])
        self.assertTrue(sess.interrupted)

    def test_other_colon_actions_still_postable(self):
        # 回归护栏：App 会调的其余冒号动作必须保持 POST 路由存在
        # （405 即缺失；422 为 undo 缺 body 的正常校验）。
        with patch.object(api_sessions, "is_native_session",
                          lambda sid: False), \
             patch.object(api_interactions, "_registry",
                          return_value=Registry()):
            for action in ("abort", "compact", "fork", "archive",
                           "restore", "delete"):
                r = self.client.post(
                    f"/api/v1/sessions/ghost_x:{action}")
                self.assertNotEqual(r.status_code, 405, action)


if __name__ == "__main__":
    unittest.main()
