"""FIX-20261130：native 会话 :abort 代理（修复假成功）。

背景：桥 :abort 只查 registry，native 会话（kimi-code CLI 原生服务）
sess=None → 返回 200 空信封假成功，原生 turn 继续跑。本单把 abort 补齐
到 steer 同构代理水平（v1.4.1 _route_native_steer 判定组件提取为
api_sessions.is_native_session 共用）。

纯 stdlib unittest 裸跑：python3 tests/test_native_abort.py
不真起原生服务：patch is_native_session / cancel_session / registry，
另单测 cancel_session 的 404→:abort 回退（patch _request）。
覆盖：native 命中转发 + aborted:true / registry 命中走 interrupt 不转发 /
原生不可达 503+50301 / 5xx→50201 / 4xx→40001 透传 msg / 非 native 未命中
保持空成功 / cancel_session 404 回退与错误语义。
"""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import api_interact, api_sessions, kimi_native_proxy
from bridge.kimi_native_proxy import NativeProxyError


def _envelope_data(resp):
    return resp


class NativeAbortRouteTests(unittest.TestCase):
    def _patch_registry(self, sessions):
        old = api_interact.backend.registry
        api_interact.backend.registry = lambda: type(
            "R", (), {"sessions": sessions})()
        self.addCleanup(setattr, api_interact.backend, "registry", old)

    def _run(self, coro):
        return asyncio.run(coro)

    def test_native_hit_forwards_cancel(self):
        calls = []

        def fake_cancel(sid):
            calls.append(sid)
            return 200, {"code": 0}

        self._patch_registry({})
        old_is = api_sessions.is_native_session
        old_cancel = kimi_native_proxy.cancel_session
        api_sessions.is_native_session = lambda sid: sid == "nat1"
        kimi_native_proxy.cancel_session = fake_cancel
        try:
            resp = self._run(api_interact.abort_session("nat1"))
        finally:
            api_sessions.is_native_session = old_is
            kimi_native_proxy.cancel_session = old_cancel
        self.assertEqual(calls, ["nat1"])
        self.assertEqual(resp, {"code": 0, "msg": "", "data": {"aborted": True}})

    def test_registry_session_interrupts_not_forwards(self):
        class Sess:
            def __init__(self):
                self.interrupted = False

            async def interrupt(self):
                self.interrupted = True

        sess = Sess()
        calls = []
        self._patch_registry({"br1": sess})
        old_is = api_sessions.is_native_session
        old_cancel = kimi_native_proxy.cancel_session
        api_sessions.is_native_session = lambda sid: False
        kimi_native_proxy.cancel_session = \
            lambda sid: calls.append(sid) or (200, {"code": 0})
        try:
            resp = self._run(api_interact.abort_session("br1"))
        finally:
            api_sessions.is_native_session = old_is
            kimi_native_proxy.cancel_session = old_cancel
        self.assertEqual(calls, [])
        self.assertTrue(sess.interrupted)
        self.assertEqual(resp, {"code": 0, "msg": "", "data": {}})

    def test_native_unreachable_503(self):
        def fake_cancel(sid):
            raise NativeProxyError(None, detail="原生服务不可达")

        self._patch_registry({})
        old_is = api_sessions.is_native_session
        old_cancel = kimi_native_proxy.cancel_session
        api_sessions.is_native_session = lambda sid: True
        kimi_native_proxy.cancel_session = fake_cancel
        try:
            resp = self._run(api_interact.abort_session("nat1"))
        finally:
            api_sessions.is_native_session = old_is
            kimi_native_proxy.cancel_session = old_cancel
        self.assertEqual(resp.status_code, 503)
        body = resp.body
        import json
        d = json.loads(body)
        self.assertEqual(d["code"], 50301)
        self.assertEqual(d["data"], {"aborted": False})

    def test_native_5xx_maps_50201(self):
        def fake_cancel(sid):
            raise NativeProxyError(500, b"", "原生服务 500")

        self._patch_registry({})
        old_is = api_sessions.is_native_session
        old_cancel = kimi_native_proxy.cancel_session
        api_sessions.is_native_session = lambda sid: True
        kimi_native_proxy.cancel_session = fake_cancel
        try:
            resp = self._run(api_interact.abort_session("nat1"))
        finally:
            api_sessions.is_native_session = old_is
            kimi_native_proxy.cancel_session = old_cancel
        self.assertEqual(resp.status_code, 500)
        import json
        d = json.loads(resp.body)
        self.assertEqual(d["code"], 50201)

    def test_native_4xx_passthrough_msg(self):
        e = NativeProxyError(400, '{"code":40001,"msg":"会话不存在"}'.encode(),
                             "会话不存在")
        e.parsed = {"code": 40001, "msg": "会话不存在"}

        def fake_cancel(sid):
            raise e

        self._patch_registry({})
        old_is = api_sessions.is_native_session
        old_cancel = kimi_native_proxy.cancel_session
        api_sessions.is_native_session = lambda sid: True
        kimi_native_proxy.cancel_session = fake_cancel
        try:
            resp = self._run(api_interact.abort_session("nat1"))
        finally:
            api_sessions.is_native_session = old_is
            kimi_native_proxy.cancel_session = old_cancel
        self.assertEqual(resp, {"code": 40001, "msg": "会话不存在",
                                "data": {}})

    def test_non_native_and_unknown_keeps_empty_success(self):
        self._patch_registry({})
        old_is = api_sessions.is_native_session
        api_sessions.is_native_session = lambda sid: False
        try:
            resp = self._run(api_interact.abort_session("ghost"))
        finally:
            api_sessions.is_native_session = old_is
        self.assertEqual(resp, {"code": 0, "msg": "", "data": {}})


class CancelSessionTests(unittest.TestCase):
    """cancel_session 本体：404 回退 :abort；5xx/4xx/200 包错误码抛错。"""

    def setUp(self):
        self._old_request = kimi_native_proxy._request

    def tearDown(self):
        kimi_native_proxy._request = self._old_request

    def _patch_request(self, handler):
        kimi_native_proxy._request = handler

    def test_cancel_200(self):
        seen = []

        def handler(method, path, payload=None, timeout=None):
            seen.append((method, path))
            return 200, b'{"code":0,"data":{}}'

        self._patch_request(handler)
        status, parsed = kimi_native_proxy.cancel_session("nat1")
        self.assertEqual(seen, [("POST", "/api/v1/sessions/nat1:cancel")])
        self.assertEqual(status, 200)
        self.assertEqual(parsed["code"], 0)

    def test_cancel_404_falls_back_to_abort(self):
        seen = []

        def handler(method, path, payload=None, timeout=None):
            seen.append(path)
            if path.endswith(":cancel"):
                return 404, b'{"code":40404,"msg":"not found"}'
            return 200, b'{"code":0,"data":{}}'

        self._patch_request(handler)
        status, parsed = kimi_native_proxy.cancel_session("nat1")
        self.assertEqual(seen,
                         ["/api/v1/sessions/nat1:cancel",
                          "/api/v1/sessions/nat1:abort"])
        self.assertEqual(status, 200)

    def test_unreachable_raises(self):
        def handler(method, path, payload=None, timeout=None):
            raise NativeProxyError(None, detail="down")

        self._patch_request(handler)
        with self.assertRaises(NativeProxyError) as ctx:
            kimi_native_proxy.cancel_session("nat1")
        self.assertIsNone(ctx.exception.status)

    def test_5xx_raises(self):
        def handler(method, path, payload=None, timeout=None):
            return 500, b'{"code":500,"msg":"boom"}'

        self._patch_request(handler)
        with self.assertRaises(NativeProxyError) as ctx:
            kimi_native_proxy.cancel_session("nat1")
        self.assertEqual(ctx.exception.status, 500)

    def test_4xx_raises_with_parsed(self):
        def handler(method, path, payload=None, timeout=None):
            return 400, b'{"code":40001,"msg":"bad"}'

        self._patch_request(handler)
        with self.assertRaises(NativeProxyError) as ctx:
            kimi_native_proxy.cancel_session("nat1")
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.parsed["msg"], "bad")


if __name__ == "__main__":
    unittest.main(verbosity=2)
