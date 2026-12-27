"""kimi-native REST 上下文用量与重命名同步原生回归测试（v1.7.35）。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import api_sessions, driver_router, session_meta  # noqa: E402
from bridge.drivers.base import TurnResult  # noqa: E402
from bridge.drivers.kimi_native import KimiNativeDriver  # noqa: E402


class NativeUsageAndRenameTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_dir = session_meta.SESSIONS_META_DIR
        session_meta.SESSIONS_META_DIR = Path(self.tmp.name) / "meta"
        session_meta.SESSIONS_META_DIR.mkdir(parents=True)
        self.sid = "session_testnative123"
        session_meta.update(self.sid, backend="kimi", origin="bridge_native", title="原名")
        self._registry_patch = mock.patch.object(api_sessions, "_registry")
        reg = self._registry_patch.start()
        reg.return_value.busy.return_value = False

    def tearDown(self):
        self._registry_patch.stop()
        session_meta.SESSIONS_META_DIR = self._old_dir
        self.tmp.cleanup()

    async def test_get_session_uses_driver_context_usage(self):
        with mock.patch.object(api_sessions.jsonl_store, "session_usage", return_value=(0, 0)), \
             mock.patch.object(KimiNativeDriver, "read_context_usage",
                               new=mock.Mock(return_value=(60187, 1048576))), \
             mock.patch("bridge.kimi_native_proxy.list_session_states", return_value={}):
            r = await api_sessions.get_session(self.sid)
        d = r["data"] if "data" in r else r
        self.assertEqual(d["usage"], {"context_tokens": 60187, "context_limit": 1048576})

    async def test_driver_context_usage_prefers_cache(self):
        drv = KimiNativeDriver()
        with mock.patch.object(api_sessions, "_cached_context_usage", return_value=(60187, 1048576)), \
             mock.patch("bridge.kimi_native_proxy._request") as req:
            got = drv.read_context_usage(self.sid)
        self.assertEqual(got, (60187, 1048576))
        req.assert_not_called()

    async def test_driver_context_usage_falls_back_to_summary(self):
        drv = KimiNativeDriver()
        payload = json.dumps({"code": 0, "data": {"tokens": {"used": 206728, "max": 1048576}}}).encode()
        with mock.patch.object(api_sessions, "_cached_context_usage", return_value=(0, 0)), \
             mock.patch("bridge.kimi_native_proxy._request", return_value=(200, payload)) as req:
            got = drv.read_context_usage(self.sid)
        self.assertEqual(got, (206728, 1048576))
        self.assertTrue(req.call_args[0][1].endswith("/context/summary"))

    async def test_rename_title_syncs_native(self):
        with mock.patch("bridge.kimi_native_proxy._request",
                        return_value=(200, json.dumps({"code": 0, "data": {}}).encode())) as req:
            r = api_sessions.rename_session_title(self.sid, {"title": "  新标题  "})
        d = r["data"] if isinstance(r, dict) and "data" in r else r
        self.assertEqual(d["title"], "新标题")
        self.assertTrue(d["title_pinned"])
        self.assertTrue(session_meta.get(self.sid)["title_pinned"])
        args, kwargs = req.call_args
        self.assertEqual(args[0], "POST")
        self.assertTrue(args[1].endswith(f"/api/v1/sessions/{self.sid}/profile"))
        self.assertEqual(kwargs["payload"], {"title": "新标题"})

    async def test_profile_rename_uses_same_pinned_and_native_sync(self):
        with mock.patch("bridge.kimi_native_proxy._request",
                        return_value=(200, json.dumps({"code": 0}).encode())) as req:
            r = api_sessions.update_profile(self.sid, {"title": "通过profile改名"})
        d = r["data"] if isinstance(r, dict) and "data" in r else r
        self.assertEqual(d["title"], "通过profile改名")
        self.assertTrue(session_meta.get(self.sid)["title_pinned"])
        self.assertEqual(req.call_count, 1)

    async def test_native_sync_failure_reports_native_synced_false(self):
        with mock.patch("bridge.kimi_native_proxy._request",
                        return_value=(500, b'{"msg":"boom"}')):
            r = api_sessions.rename_session_title(self.sid, {"title": "同步失败名"})
        d = r["data"]
        self.assertEqual(d["title"], "同步失败名")
        self.assertTrue(d["title_pinned"])
        self.assertFalse(d["native_synced"])
        self.assertTrue(session_meta.get(self.sid)["title_pinned"])

    async def test_unpin_empty_title_does_not_call_native_profile(self):
        with mock.patch("bridge.kimi_native_proxy._request") as req:
            r = api_sessions.rename_session_title(self.sid, {"title": ""})
        d = r["data"] if isinstance(r, dict) and "data" in r else r
        self.assertEqual(d["title"], "")
        self.assertFalse(d["title_pinned"])
        req.assert_not_called()


if __name__ == "__main__":
    unittest.main()
