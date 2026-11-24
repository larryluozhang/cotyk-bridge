"""FIX-6：kimi 后端 GET /sessions 独立列表（session_meta 全量列，不走 claude jsonl）。

纯 stdlib unittest 裸跑：python3 tests/test_kimi_listing.py
不启真桥、不启 ACP；meta 目录指向临时目录，registry 用假对象。
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _ensure_api_importable():
    """裸跑（如系统 python3.9 + 旧 fastapi）时跳过 fastapi 注解求值：
    测试直呼路由函数、不用 FastAPI 路由机制，装个最小 shim 即可。"""
    try:
        from bridge import api_sessions  # noqa: F401
        return
    except Exception:
        pass
    import types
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

from bridge import api_sessions, backend, kimi_native_listing, session_meta  # noqa: E402


class FakeRegistry:
    def __init__(self):
        self.busy_ids: set[str] = set()
        self.pending: dict[str, str] = {}

    def busy(self, session_id: str) -> bool:
        return session_id in self.busy_ids

    def pending_interaction(self, session_id: str) -> str:
        return self.pending.get(session_id, "none")


class KimiListingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_dir = session_meta.SESSIONS_META_DIR
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self._old_root = kimi_native_listing._root
        session_meta.SESSIONS_META_DIR = Path(self._tmp.name)
        backend.BACKEND = "kimi"
        # 隔离 native 扫描：不读真实 ~/.kimi-code（避免本机存量会话混入断言）
        kimi_native_listing._root = lambda: Path(self._tmp.name) / "kimi-code"
        kimi_native_listing.invalidate()
        self.fake = FakeRegistry()
        api_sessions._registry = lambda: self.fake
        # 四条 meta：普通 / 派工 / 归档 / 软删除；mtime 错开保证 updated_at 排序确定
        self.ids = {}
        for i, (sid, fields) in enumerate([
            ("sid-normal", {}),
            ("sid-dispatch", {"owner_agent_id": "dispatcher", "dispatch_id": "d-1"}),
            ("sid-archived", {"archived": True}),
            ("sid-deleted", {"deleted": True, "deleted_at": time.time()}),
        ]):
            session_meta.update(sid, **fields)
            p = session_meta._path(sid)
            os.utime(p, (1000.0 + i, 1000.0 + i))
            self.ids[sid] = 1000.0 + i
        self.corrupt_id = "sid-corrupt"
        session_meta.SESSIONS_META_DIR.joinpath(f"{self.corrupt_id}.json").write_text(
            "{not json")

    def tearDown(self):
        session_meta.SESSIONS_META_DIR = self._old_dir
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry
        kimi_native_listing._root = self._old_root
        kimi_native_listing.invalidate()
        self._tmp.cleanup()

    def list(self, **kw):
        # 直呼路由函数时 Query 默认参数对象为真值，必须显式传全过滤参数
        for k in ("include_archive", "exclude_empty", "archived_only", "deleted_only"):
            kw.setdefault(k, False)
        return asyncio.run(api_sessions.list_sessions(**kw))["data"]["items"]

    def test_visible_and_dispatch_mapping(self):
        items = self.list(page_size=50)
        got = {i["id"] for i in items}
        self.assertEqual(got, {"sid-normal", "sid-dispatch"})
        disp = next(i for i in items if i["id"] == "sid-dispatch")
        self.assertEqual(disp["workspace_id"], "__agent_dispatch__")
        self.assertEqual(disp["dispatch_id"], "d-1")
        normal = next(i for i in items if i["id"] == "sid-normal")
        self.assertEqual(normal["workspace_id"], "")
        self.assertEqual(normal["last_prompt"], "")
        self.assertEqual(normal["title"], "（未命名会话）")
        self.assertEqual(normal["pending_interaction"], "none")
        self.assertFalse(normal["busy"])

    def test_filter_semantics(self):
        self.assertEqual(
            {i["id"] for i in self.list(page_size=50, archived_only=True)},
            {"sid-archived"})
        self.assertEqual(
            {i["id"] for i in self.list(page_size=50, deleted_only=True)},
            {"sid-deleted"})
        self.assertEqual(
            {i["id"] for i in self.list(page_size=50, include_archive=True)},
            {"sid-normal", "sid-dispatch", "sid-archived"})

    def test_page_size_truncation_and_order(self):
        items = self.list(page_size=2)
        self.assertEqual(len(items), 2)
        # updated_at 倒序：主列表过滤掉 archived/deleted，剩余按 mtime 降序
        self.assertEqual([i["id"] for i in items], ["sid-dispatch", "sid-normal"])

    def test_corrupt_meta_skipped(self):
        items = self.list(page_size=50)
        self.assertNotIn(self.corrupt_id, {i["id"] for i in items})

    def test_busy_and_pending_from_registry(self):
        self.fake.busy_ids.add("sid-normal")
        self.fake.pending["sid-dispatch"] = "approval"
        items = {i["id"]: i for i in self.list(page_size=50)}
        self.assertTrue(items["sid-normal"]["busy"])
        self.assertEqual(items["sid-dispatch"]["pending_interaction"], "approval")

    def test_undo_unsupported(self):
        ok, msg = asyncio.run(backend.undo("sid-normal", 1))
        self.assertFalse(ok)
        self.assertIn("不支持", msg)


if __name__ == "__main__":
    unittest.main()
