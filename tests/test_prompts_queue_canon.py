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
from types import SimpleNamespace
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

from bridge import api_sessions, backend, driver_router, kimi_sdk_backend, wire_canonical  # noqa: E402
from bridge import codex_backend as _codex_backend  # noqa: E402
from bridge import kimi_sdk_config as kimi_sdk_config  # noqa: E402
from bridge import kimi_native_proxy as _knp  # noqa: E402


class FakeRegistry:
    def __init__(self):
        self.sessions: dict[str, object] = {}

    def busy(self, session_id: str) -> bool:
        return False

    def get(self, session_id: str):
        return self.sessions.get(session_id)

    def pending_interaction(self, session_id: str) -> str:
        return "none"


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
        (self._sess_dir / "state.json").write_text("{}", encoding="utf-8")
        self._finder = mock.patch.object(
            wire_canonical, "find_session_dir",
            lambda sid: self._sess_dir if sid == "session_abc-123" else None,
            create=True)
        self._native_finder = mock.patch.object(
            wire_canonical, "is_native_session_dir",
            lambda sid: self._sess_dir if sid == "session_abc-123" else None,
            create=True)
        self._finder.start()
        self._native_finder.start()

    def tearDown(self):
        self._native_finder.stop()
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
        (self._sess_dir / "state.json").write_text("{}", encoding="utf-8")
        self._finder = mock.patch.object(
            wire_canonical, "find_session_dir",
            lambda sid: self._sess_dir if sid == "session_abc-123" else None,
            create=True)
        self._native_finder = mock.patch.object(
            wire_canonical, "is_native_session_dir",
            lambda sid: self._sess_dir if sid == "session_abc-123" else None,
            create=True)
        self._finder.start()
        self._native_finder.start()

    def tearDown(self):
        self._native_finder.stop()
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


class LegacySdkLayoutCanonTest(unittest.TestCase):
    """桥重启注册表为空时，旧 SDK 裸 uuid 目录绝不能被孪生 id 劫持。"""

    def setUp(self):
        self._old_root = wire_canonical.SESSIONS_ROOT
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self._old_meta_dir = api_sessions.session_meta.SESSIONS_META_DIR
        self._old_sdk_root = kimi_sdk_backend._sdk_sessions_root
        self._old_native_root = kimi_sdk_config.native_sessions_root
        self._old_sdk_share = kimi_sdk_config.sdk_share_dir

        backend.BACKEND = "kimi"
        self._root = Path(tempfile.mkdtemp())
        self._sdk_root = self._root / "sessions"
        self._meta_dir = self._root / "bridge-meta"
        self._meta_dir.mkdir(parents=True, exist_ok=True)
        self._sdk_dir = self._sdk_root / "wd_cwdhash" / "abc-123"
        self._sdk_dir.mkdir(parents=True)
        (self._sdk_dir / "context.jsonl").write_text(
            '{"role":"user","content":"存量消息"}\n', encoding="utf-8")
        api_sessions.session_meta.SESSIONS_META_DIR = self._meta_dir
        api_sessions.session_meta.ensure_dirs()
        wire_canonical.SESSIONS_ROOT = self._sdk_root
        kimi_sdk_backend._sdk_sessions_root = lambda: self._sdk_root
        kimi_sdk_config.native_sessions_root = lambda: self._sdk_root
        kimi_sdk_config.sdk_share_dir = lambda: self._root / "sdk-share"

        self._generic_finder = mock.patch.object(
            wire_canonical, "find_session_dir",
            lambda sid: self._sdk_dir if sid in ("abc-123", "session_abc-123")
            else None,
            create=True)
        self._native_finder = mock.patch.object(
            wire_canonical, "is_native_session_dir",
            lambda sid: None,
            create=True)
        self._br = mock.patch(
            "bridge.backend.registry", lambda: FakeRegistry(), create=True)
        self._generic_finder.start()
        self._native_finder.start()
        self._br.start()

    def tearDown(self):
        self._br.stop()
        self._native_finder.stop()
        self._generic_finder.stop()
        api_sessions.session_meta.SESSIONS_META_DIR = self._old_meta_dir
        kimi_sdk_backend._sdk_sessions_root = self._old_sdk_root
        kimi_sdk_config.native_sessions_root = self._old_native_root
        kimi_sdk_config.sdk_share_dir = self._old_sdk_share
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry
        wire_canonical.SESSIONS_ROOT = self._old_root

    def test_legacy_sdk_bare_id_is_not_canonicalized(self):
        """旧 SDK 裸 uuid + context.jsonl（无 state.json）必须保持裸 id 并走 SDK。"""
        self.assertEqual(api_sessions._canon_sid("abc-123"), "abc-123")
        driver = driver_router.get_driver("abc-123")
        self.assertNotEqual(type(driver).__name__, "KimiNativeDriver")
        self.assertFalse(
            (self._meta_dir / "session_abc-123.json").exists(),
            "不得生成 session_<uuid> 孪生 meta")

    def test_twin_meta_bridge_owned_wins_over_prefixed_meta(self):
        """裸 id meta 明确 bridge_owned 时，prefixed meta 不得劫持路由归属。"""
        api_sessions.session_meta.update(
            "abc-123", backend="kimi", origin="bridge_owned",
            driver="kimi-sdk-legacy", cwd="")
        api_sessions.session_meta.update(
            "session_abc-123", backend="kimi", driver="kimi-native")
        self.assertEqual(api_sessions._canon_sid("abc-123"), "abc-123")
        driver = driver_router.get_driver("abc-123")
        self.assertNotEqual(type(driver).__name__, "KimiNativeDriver")
        self.assertEqual(
            api_sessions.session_meta.get("abc-123").get("origin"),
            "bridge_owned")

    def test_strict_native_session_dir_requires_archive_feature(self):
        """严格判定必须要求 state.json 或 native wire，裸 context 目录不命中。"""
        self.assertIsNone(wire_canonical.is_native_session_dir("abc-123"))
        self.assertEqual(
            wire_canonical.find_session_dir("abc-123"), self._sdk_dir)

    def test_sdk_meta_cwd_backfilled_from_layout(self):
        """旧 SDK 布局父目录可安全参与 cwd hash 校验时，回填 meta.cwd。"""
        cwd = "/tmp/cotyk-legacy-sdk-cwd"
        import hashlib
        parent = self._sdk_root / hashlib.sha1(cwd.encode()).hexdigest()[:12]
        session_dir = parent / "abc-123"
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "context.jsonl").write_text(
            '{"role":"user","content":"存量消息","cwd":"%s"}\n' % cwd,
            encoding="utf-8")
        api_sessions.session_meta.update(
            "abc-123", backend="kimi", origin="bridge_owned", cwd="")
        api_sessions._backfill_sdk_meta_cwd(
            "abc-123", api_sessions.session_meta.get("abc-123"))
        self.assertEqual(api_sessions.session_meta.get("abc-123").get("cwd"), cwd)


class TwinIdNormalizeTest(unittest.TestCase):
    """裸 ID / session_ 前缀孪生归一（2026-12-28）：prefixed → bare 不再 40913。"""

    def setUp(self):
        self._old_root = wire_canonical.SESSIONS_ROOT
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self._old_meta_dir = api_sessions.session_meta.SESSIONS_META_DIR
        self._old_sdk_root = kimi_sdk_backend._sdk_sessions_root
        self._old_native_root = kimi_sdk_config.native_sessions_root
        self._old_sdk_share = kimi_sdk_config.sdk_share_dir

        backend.BACKEND = "kimi"
        self._root = Path(tempfile.mkdtemp())
        self._sdk_root = self._root / "sessions"
        self._meta_dir = self._root / "bridge-meta"
        self._meta_dir.mkdir(parents=True, exist_ok=True)
        self._sdk_dir = self._sdk_root / "wd_cwdhash" / "abc-123"
        self._sdk_dir.mkdir(parents=True)
        (self._sdk_dir / "context.jsonl").write_text(
            '{"role":"user","content":"存量消息"}\n', encoding="utf-8")
        api_sessions.session_meta.SESSIONS_META_DIR = self._meta_dir
        api_sessions.session_meta.ensure_dirs()
        wire_canonical.SESSIONS_ROOT = self._sdk_root
        kimi_sdk_backend._sdk_sessions_root = lambda: self._sdk_root
        kimi_sdk_config.native_sessions_root = lambda: self._sdk_root
        kimi_sdk_config.sdk_share_dir = lambda: self._root / "sdk-share"
        self._native_finder = mock.patch.object(
            wire_canonical, "is_native_session_dir", lambda sid: None, create=True)
        self._br = mock.patch(
            "bridge.backend.registry", lambda: FakeRegistry(), create=True)
        self._native_finder.start()
        self._br.start()

    def tearDown(self):
        self._br.stop()
        self._native_finder.stop()
        api_sessions.session_meta.SESSIONS_META_DIR = self._old_meta_dir
        kimi_sdk_backend._sdk_sessions_root = self._old_sdk_root
        kimi_sdk_config.native_sessions_root = self._old_native_root
        kimi_sdk_config.sdk_share_dir = self._old_sdk_share
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry
        wire_canonical.SESSIONS_ROOT = self._old_root

    def test_prefixed_twin_normalizes_to_bare_and_merges_title(self):
        api_sessions.session_meta.update(
            "abc-123", backend="kimi", origin="bridge_owned",
            driver="kimi-sdk-legacy", cwd="")
        api_sessions.session_meta.update(
            "session_abc-123", backend="kimi", driver="kimi-native",
            title="华硕笔记本检修", title_pinned=True)
        self.assertEqual(api_sessions._canon_sid("session_abc-123"), "abc-123")
        merged = api_sessions.session_meta.get("abc-123")
        self.assertEqual(merged.get("title"), "华硕笔记本检修")
        self.assertTrue(merged.get("title_pinned"))

    def test_prefixed_twin_send_routes_to_sdk_not_409(self):
        import asyncio
        api_sessions.session_meta.update(
            "abc-123", backend="kimi", origin="bridge_owned",
            driver="kimi-sdk-legacy", cwd="")
        api_sessions.session_meta.update("session_abc-123", title="任务")
        sent = []

        class FakeSdkSession:
            async def send(self, content, model, plan_mode, permission_mode):
                sent.append((content, model, plan_mode, permission_mode))
                return "running"

        api_sessions._registry = lambda: SimpleNamespace(
            sessions={"abc-123": FakeSdkSession()},
            get=lambda sid: FakeSdkSession(),
            busy=lambda sid: False,
            pending_interaction=lambda sid: "none")
        with mock.patch("bridge.driver_router.get_driver", return_value=None, create=True):
            # _send_registry_prompt 直接走 registry 路径，model_gate 桩为放行
            with mock.patch.object(api_sessions, "_model_gate",
                                   return_value=None, create=True):
                res = asyncio.run(api_sessions._send_registry_prompt(
                    "session_abc-123",
                    {"content": [{"type": "text", "text": "hello"}],
                     "model": "", "plan_mode": False,
                     "permission_mode": "auto"}))
        self.assertEqual(res.data.get("status") if hasattr(res, "data") else res.get("status"),
                         "running")
        self.assertTrue(sent, "归一后必须路由到 SDK send")

    def test_list_sessions_dedups_sdk_twin(self):
        import asyncio
        api_sessions.session_meta.update(
            "abc-123", backend="kimi", origin="bridge_owned",
            driver="kimi-sdk-legacy", cwd="", title="")
        api_sessions.session_meta.update(
            "session_abc-123", backend="kimi", driver="kimi-native",
            title="华硕笔记本检修", title_pinned=True)
        with mock.patch("bridge.kimi_native_proxy.list_session_states",
                        return_value={}, create=True), \
             mock.patch.object(api_sessions, "_registry", lambda: FakeRegistry()), \
             mock.patch("bridge.kimi_native_listing.scan", return_value=[
                 {"id": "abc-123", "title": "", "updated_at": 1.0,
                  "archived": False, "last_prompt": ""},
                 {"id": "session_abc-123", "title": "壳目录", "updated_at": 2.0,
                  "archived": False, "last_prompt": ""},
             ]):
            res = asyncio.run(api_sessions.list_sessions(
                page_size=50, include_archive=False, exclude_empty=False,
                archived_only=False, deleted_only=False))
        items = res.get("data", {}).get("items") or []
        ids = [it["id"] for it in items]
        self.assertEqual(ids.count("abc-123"), 1)
        self.assertNotIn("session_abc-123", ids)
        self.assertEqual(items[0]["title"], "华硕笔记本检修")

    def test_strict_native_prefixed_never_normalizes_to_bare(self):
        native_root = Path(tempfile.mkdtemp())
        native_dir = native_root / "wd_xxx" / "session_abc-123"
        native_dir.mkdir(parents=True)
        (native_dir / "state.json").write_text("{}", encoding="utf-8")
        (native_dir / "agents" / "main" / "wire.jsonl").parent.mkdir(parents=True)
        (native_dir / "agents" / "main" / "wire.jsonl").write_text("", encoding="utf-8")
        with mock.patch.object(
                wire_canonical, "is_native_session_dir",
                lambda sid: native_dir if sid == "session_abc-123" else None,
                create=True):
            self.assertEqual(
                api_sessions._canon_sid("session_abc-123"), "session_abc-123")

    def test_codex_read_messages_cursor_pagination_and_newest_first(self):
        import asyncio
        # Codex thread/items/list 单页上限 100；按真实 sortDirection=desc 语义，
        # 返回页序为【最新在前】（m250→m1），nextCursor 指向更旧下一页。
        total = 250
        items_by_idx = {}
        for i in range(1, total + 1):
            text = ("COTYK_DELIVERY_REPORT_V1 最终交付报告"
                    if i == total else f"agent 消息 {i}")
            items_by_idx[i] = {
                "turnId": f"t{i}", "item": {
                    "type": "agentMessage", "id": f"m{i}",
                    "text": text, "createdAt": str(1600000000000 + i * 1000)}}
        calls = []

        class FakeRpc:
            async def start(self):
                pass

            async def call(self, method, params):
                calls.append(params)
                # 模拟真实 RPC：desc 时始终按序号倒序返回
                start_at = total  # 第 1 页从最新的 m250 开始
                cur = params.get("cursor") or ""
                if cur:
                    start_at = total - int(cur)
                end_at = max(0, start_at - 99)
                data = [items_by_idx[i]
                        for i in range(start_at, end_at - 1, -1)]
                next_cursor = ""
                if end_at > 1:
                    next_cursor = str(total - end_at + 1)
                return {"data": data, "nextCursor": next_cursor}

        with mock.patch.object(_codex_backend, "rpc", FakeRpc()):
            msgs, total_ret = asyncio.run(_codex_backend.read_messages(
                "thread-x", page_size=100))
        self.assertTrue(len(calls) >= 1)
        self.assertTrue(all(c.get("sortDirection") == "desc" for c in calls),
                        "所有 RPC 请求必须带 sortDirection=desc")
        self.assertEqual(len(msgs), 100)
        self.assertEqual(msgs[0]["id"], f"m{total}", "最新（第 250 条）必须排在最前")
        self.assertEqual(msgs[0]["content"][0]["text"], "COTYK_DELIVERY_REPORT_V1 最终交付报告")
        ids = [m["id"] for m in msgs]
        self.assertEqual(len(set(ids)), len(ids), "不得有重复")
        # 最新在前：id 序号必须严格递减
        seq = [int(m["id"][1:]) for m in msgs]
        self.assertEqual(seq, sorted(seq, reverse=True), "必须严格最新在前")
        # 经 aggregate_turns 组装：turn 内 items 时间正序且最后一项是交付报告
        from bridge.api_interactions import aggregate_turns
        turns = aggregate_turns(msgs)
        last_item = turns[-1]["items"][-1]
        self.assertEqual(last_item["text"], "COTYK_DELIVERY_REPORT_V1 最终交付报告")
        self.assertEqual(total_ret, 100)

    def test_codex_read_messages_long_session_reaches_latest(self):
        import asyncio
        # 3500 条原始 item（35 页 × 100），desc 排序；page_size=100 必须取到最新
        total = 3500
        items_by_idx = {}
        for i in range(1, total + 1):
            text = ("COTYK_DELIVERY_REPORT_V1 最终交付报告"
                    if i == total else f"agent 消息 {i}")
            items_by_idx[i] = {
                "turnId": f"t{i}", "item": {
                    "type": "agentMessage", "id": f"m{i}",
                    "text": text, "createdAt": str(1600000000000 + i * 1000)}}
        calls = []

        class FakeRpc:
            async def start(self):
                pass

            async def call(self, method, params):
                calls.append(params)
                start_at = total
                cur = params.get("cursor") or ""
                if cur:
                    start_at = total - int(cur)
                end_at = max(0, start_at - 99)
                data = [items_by_idx[i]
                        for i in range(start_at, end_at - 1, -1)]
                next_cursor = ""
                if end_at > 1:
                    next_cursor = str(total - end_at + 1)
                return {"data": data, "nextCursor": next_cursor}

        with mock.patch.object(_codex_backend, "rpc", FakeRpc()):
            msgs, _ = asyncio.run(_codex_backend.read_messages(
                "thread-x", page_size=100))
        self.assertEqual(len(msgs), 100)
        self.assertEqual(msgs[0]["id"], f"m{total}",
                         "3500 条长会话必须取到最新一条（含交付报告）")
        self.assertIn("COTYK_DELIVERY_REPORT_V1",
                      msgs[0]["content"][0]["text"])
        self.assertTrue(len(calls) >= 1)

    def test_codex_read_messages_before_id_returns_older(self):
        import asyncio
        # newest-first 序列 [a5,a4,a3,a2,a1]；before_id=a3 → 取更旧 ["a2","a1"]
        items_by_idx = {}
        for i in range(1, 6):
            items_by_idx[i] = {
                "turnId": f"t{i}", "item": {
                    "type": "agentMessage", "id": f"a{i}",
                    "text": f"text{i}", "createdAt": str(1600000000000 + i * 1000)}}
        calls = []

        class FakeRpc:
            async def start(self):
                pass

            async def call(self, method, params):
                calls.append(params)
                data = [items_by_idx[i] for i in range(5, 0, -1)]
                return {"data": data, "nextCursor": ""}

        with mock.patch.object(_codex_backend, "rpc", FakeRpc()):
            msgs, _ = asyncio.run(_codex_backend.read_messages(
                "thread-x", page_size=2, before_id="a3"))
        self.assertEqual([m["id"] for m in msgs], ["a2", "a1"],
                         "before_id=a3, page_size=2 必须返回更旧的两条 a2,a1")

if __name__ == "__main__":
    unittest.main()
