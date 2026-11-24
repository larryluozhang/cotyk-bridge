"""kimi 同店双视图：~/.kimi-code 扫描 + origin 标注 + 与 bridge_meta 去重并集。

纯 stdlib unittest 裸跑：python3 tests/test_kimi_native_listing.py
不启真桥、不启 SDK；kimi-code 档案与 session_meta 目录均指向临时目录。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from bridge import api_sessions  # noqa: F401
except Exception:
    # 裸跑（如系统 python3 + 无 fastapi）时 shim：与 test_kimi_listing 同法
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

from bridge import api_sessions, backend, kimi_native_listing, session_meta  # noqa: E402


class FakeRegistry:
    def __init__(self):
        self.sessions: dict = {}
        self.busy_ids: set = set()
        self.pending: dict = {}

    def busy(self, session_id: str) -> bool:
        return session_id in self.busy_ids

    def pending_interaction(self, session_id: str) -> str:
        return self.pending.get(session_id, "none")


def _make_native_session(root: Path, wd: str, sid: str, *,
                         title="native 会话", cwd="/tmp/proj",
                         last_prompt="hi", archived=False,
                         wire=True, state=True, updated_ms=None,
                         mtime=None) -> Path:
    """在假 ~/.kimi-code/sessions 下造一个会话目录。"""
    d = root / "sessions" / wd / sid
    d.mkdir(parents=True, exist_ok=True)
    if state:
        st = {"id": sid, "version": 2, "cwd": cwd, "title": title,
              "archived": archived, "lastPrompt": last_prompt,
              "createdAt": 1700000000000,
              "updatedAt": updated_ms or 1700000100000}
        (d / "state.json").write_text(json.dumps(st))
    if wire:
        (d / "agents" / "main").mkdir(parents=True, exist_ok=True)
        (d / "agents" / "main" / "wire.jsonl").write_text("{}\n")
    if mtime is not None:
        os.utime(d, (mtime, mtime))
    return d


class KimiNativeListingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.kimi_root = tmp / "kimi-code"
        (self.kimi_root / "sessions").mkdir(parents=True)
        self._old_dir = session_meta.SESSIONS_META_DIR
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self._old_root = kimi_native_listing._root
        session_meta.SESSIONS_META_DIR = tmp / "bridge-meta"
        session_meta.SESSIONS_META_DIR.mkdir()
        backend.BACKEND = "kimi"
        kimi_native_listing._root = lambda: self.kimi_root / "sessions"
        kimi_native_listing.invalidate()
        self.fake = FakeRegistry()
        api_sessions._registry = lambda: self.fake

    def tearDown(self):
        session_meta.SESSIONS_META_DIR = self._old_dir
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry
        kimi_native_listing._root = self._old_root
        kimi_native_listing.invalidate()
        self._tmp.cleanup()

    def list(self, **kw):
        for k in ("include_archive", "exclude_empty", "archived_only",
                  "deleted_only"):
            kw.setdefault(k, False)
        return asyncio.run(api_sessions.list_sessions(**kw))["data"]["items"]

    # ---------- 扫描 ----------

    def test_scan_finds_native_sessions(self):
        _make_native_session(self.kimi_root, "wd_proj_a1b2c3d4e5f6",
                             "session_11111111-2222-3333-4444-555555555555",
                             title="逆向 REA", last_prompt="值得装吗",
                             updated_ms=1700000200000)
        items = kimi_native_listing.scan(ttl=0)
        self.assertEqual(len(items), 1)
        n = items[0]
        self.assertEqual(n["id"],
                         "session_11111111-2222-3333-4444-555555555555")
        self.assertEqual(n["title"], "逆向 REA")
        self.assertEqual(n["cwd"], "/tmp/proj")
        self.assertEqual(n["last_prompt"], "值得装吗")

    def test_scan_ses_prefix_and_missing_wire_filtered(self):
        _make_native_session(self.kimi_root, "wd_proj_a1b2c3d4e5f6",
                             "ses_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        # 缺 wire.jsonl → 跳过（残骸/半成品）
        _make_native_session(self.kimi_root, "wd_proj_a1b2c3d4e5f6",
                             "session_99999999-0000-1111-2222-333333333333",
                             wire=False)
        # 缺 state.json → 跳过
        _make_native_session(self.kimi_root, "wd_proj_a1b2c3d4e5f6",
                             "session_88888888-0000-1111-2222-333333333333",
                             state=False)
        # 非 wd_ 工作目录不进（扫描只认 wd_*）
        _make_native_session(self.kimi_root, "other_dir",
                             "session_77777777-0000-1111-2222-333333333333")
        ids = {n["id"] for n in kimi_native_listing.scan(ttl=0)}
        self.assertEqual(ids, {"ses_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"})

    def test_scan_updated_at_sort(self):
        _make_native_session(self.kimi_root, "wd_old_111111111111",
                             "session_00000000-0000-0000-0000-00000000000a",
                             updated_ms=1700000100000, mtime=1000.0)
        _make_native_session(self.kimi_root, "wd_new_111111111111",
                             "session_00000000-0000-0000-0000-00000000000b",
                             updated_ms=1700000200000, mtime=1000.0)
        items = kimi_native_listing.scan(ttl=0)
        self.assertEqual([i["id"] for i in items],
                         ["session_00000000-0000-0000-0000-00000000000b",
                          "session_00000000-0000-0000-0000-00000000000a"])

    def test_scan_ttl_cache(self):
        _make_native_session(self.kimi_root, "wd_a_111111111111",
                             "session_00000000-0000-0000-0000-00000000000c")
        first = kimi_native_listing.scan()
        _make_native_session(self.kimi_root, "wd_b_111111111111",
                             "session_00000000-0000-0000-0000-00000000000d")
        cached = kimi_native_listing.scan()  # TTL 内：不回扫
        self.assertEqual([i["id"] for i in cached],
                         [i["id"] for i in first])
        kimi_native_listing.invalidate()
        fresh = kimi_native_listing.scan(ttl=0)
        self.assertEqual(len(fresh), 2)

    # ---------- 并集 / origin 标注 / 去重 ----------

    def test_union_origin_and_dedup(self):
        # native 存量（仅 kimi-code 档案，无 bridge meta）
        native_sid = "session_aaaaaaaa-1111-2222-3333-444444444444"
        _make_native_session(self.kimi_root, "wd_nat_111111111111", native_sid,
                             title="native 研究", last_prompt="装不装",
                             updated_ms=1700000500000)
        # 桥自建：meta 有档（origin=bridge_owned）+ kimi-code 档案同 ID
        bridge_sid = "session_bbbbbbbb-1111-2222-3333-444444444444"
        session_meta.update(bridge_sid, title="桥派工单",
                            origin="bridge_owned",
                            dispatch_id="d-9", created_at=1699999000.0)
        _make_native_session(self.kimi_root, "wd_br_111111111111", bridge_sid,
                             title="档案侧旧名", updated_ms=1700000600000)
        # 纯桥自建（meta 有档，kimi-code 无档案——如 ACP 旧时代会话）
        bridge_only = "session_cccccccc-1111-2222-3333-444444444444"
        session_meta.update(bridge_only, title="ACP 旧会话",
                            origin="bridge_owned", created_at=1699998000.0)
        # meta mtime 压到过去，避免 update() 写入时刻干扰排序
        for sid in (bridge_sid, bridge_only):
            os.utime(session_meta._path(sid),
                     (session_meta.get(sid)["created_at"],
                      session_meta.get(sid)["created_at"]))
        # 未打标但已在 SDK registry（meta 先于 ensure 落档的窗口）→ bridge
        orphan_sid = "session_dddddddd-1111-2222-3333-444444444444"
        session_meta.update(orphan_sid, title="孤儿桥会话",
                            created_at=1699997000.0)
        # meta mtime 也压到过去，保证 updated_at 排序稳定
        os.utime(session_meta._path(orphan_sid),
                 (1699997000.0, 1699997000.0))
        self.fake.sessions[orphan_sid] = object()
        self.fake.busy_ids.add(orphan_sid)
        kimi_native_listing.invalidate()

        items = {i["id"]: i for i in self.list(page_size=50)}
        # 去重：bridge_sid 只出现一次，且 meta 优先（标题/派工信息不被档案覆盖）
        self.assertEqual(list(items).count(bridge_sid), 1)
        self.assertEqual(items[bridge_sid]["title"], "桥派工单")
        self.assertEqual(items[bridge_sid]["dispatch_id"], "d-9")
        self.assertEqual(items[bridge_sid]["origin"], "bridge")
        # origin 标注
        self.assertEqual(items[native_sid]["origin"], "native")
        self.assertEqual(items[bridge_only]["origin"], "bridge")
        self.assertEqual(items[orphan_sid]["origin"], "bridge")
        self.assertTrue(items[orphan_sid]["busy"])
        # native 带出档案标题/last_prompt
        self.assertEqual(items[native_sid]["title"], "native 研究")
        self.assertEqual(items[native_sid]["last_prompt"], "装不装")
        # updatedAt 降序：native_sid(1700000500) 最前，bridge_sid(1699999000) 第二
        ordered = [i["id"] for i in self.list(page_size=50)]
        self.assertEqual(ordered[0], native_sid)
        self.assertEqual(ordered[1], bridge_sid)

    def test_archived_native_excluded_from_main_list(self):
        native_sid = "session_eeeeeeee-1111-2222-3333-444444444444"
        _make_native_session(self.kimi_root, "wd_arc_11111111111", native_sid,
                             archived=True)
        kimi_native_listing.invalidate()
        items = self.list(page_size=50)
        self.assertNotIn(native_sid, {i["id"] for i in items})
        self.assertIn(native_sid,
                      {i["id"] for i in self.list(page_size=50,
                                                 include_archive=True)})

    def test_archived_native_with_include_archive(self):
        """archived native 在 include_archive=true 时可见。"""
        native_sid = "session_ffffffff-1111-2222-3333-444444444444"
        _make_native_session(self.kimi_root, "wd_arc2_1111111111", native_sid,
                             archived=True)
        kimi_native_listing.invalidate()
        items = self.list(page_size=50, include_archive=True)
        self.assertIn(native_sid, {i["id"] for i in items})


if __name__ == "__main__":
    unittest.main()
