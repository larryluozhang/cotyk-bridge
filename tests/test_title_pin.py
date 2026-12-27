"""标题首锁（2026-11-27）：播种 / 首锁不跟随 / 显式重命名覆盖一切 /
解锁回落 / 自动命名防污染断言。

背景：kimi CLI 周期性重写 native 会话标题（state.json custom_title），
桥列表此前直接透传 native 标题 → app 对话名说变就变；另有空壳 bug
期间用户命令文本被写进 meta 标题的污染前科。

纯 stdlib unittest 裸跑：python3 tests/test_title_pin.py
不启真桥；fastapi 缺失时 shim（同 test_kimi_native_proxy）。
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from bridge import api_sessions  # noqa: F401
except Exception:
    import types
    fastapi = types.ModuleType("fastapi")

    class APIRouter:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, *args, **kwargs):
            return lambda fn: fn

        def post(self, *args, **kwargs):
            return lambda fn: fn

        def patch(self, *args, **kwargs):
            return lambda fn: fn

        def websocket(self, *args, **kwargs):
            return lambda fn: fn

    class Query:
        def __init__(self, default=None, **kwargs):
            self.default = default

    class JSONResponse:
        def __init__(self, status_code=200, content=None):
            self.status_code = status_code
            self.content = content

    fastapi.APIRouter = APIRouter
    fastapi.Query = Query
    for name in ("WebSocket", "WebSocketDisconnect", "Request", "FastAPI"):
        setattr(fastapi, name, object)
    responses = types.ModuleType("fastapi.responses")
    responses.Response = object
    responses.JSONResponse = JSONResponse
    fastapi.responses = responses
    sys.modules["fastapi"] = fastapi
    sys.modules["fastapi.responses"] = responses

from bridge import (api_sessions, backend, kimi_native_listing,  # noqa: E402
                   kimi_sdk_backend as ksb, kimi_sdk_config as ksc,
                   session_meta, wire_canonical)


class FakeSession:
    def __init__(self):
        self.sent = []

    async def send(self, content, model, plan_mode, permission_mode):
        self.sent.append({"content": content})
        return "running"


class FakeRegistry:
    def __init__(self):
        self.sessions: dict = {}

    def get(self, session_id: str):
        s = self.sessions.get(session_id)
        if not s:
            s = FakeSession()
            self.sessions[session_id] = s
        return s

    def busy(self, session_id: str) -> bool:
        return False

    def pending_interaction(self, session_id: str) -> str:
        return "none"


class TitlePinBase(unittest.TestCase):
    SID = "session_aaaabbbb-1111-2222-3333-ccccddddeeee"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._old_meta_dir = session_meta.SESSIONS_META_DIR
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self._old_scan_root = kimi_native_listing._root
        self._old_wc_root = wire_canonical.SESSIONS_ROOT
        self._old_msg_dir = ksb._MSG_DIR
        self._old_native_sessions_root = ksc.native_sessions_root
        self._old_sdk_share_dir = ksc.sdk_share_dir
        self._old_sdk_sessions_root = ksb._sdk_sessions_root
        # meta 目录名保留 .kimi-bridge 指纹：_meta_dir_provider（v1.7.29
        # 429348a）按目录名判 provider，tempfile 通用名会让无标存量旧会话
        # 兜底成 claude-stream-json，旧档续聊（TestLegacyCarry）不再走 SDK。
        session_meta.SESSIONS_META_DIR = tmp / ".kimi-bridge" / "sessions"
        session_meta.SESSIONS_META_DIR.mkdir(parents=True)
        backend.BACKEND = "kimi"
        self.kimi_sessions = tmp / "kimi-sessions"
        self.kimi_sessions.mkdir()
        kimi_native_listing._root = lambda: self.kimi_sessions
        # 档案目录两处真源同桩（旧档续聊断言/路由经 wire_canonical 查目录，
        # 只桩 listing 根会让用例泄漏查真实 ~/.kimi-code）
        wire_canonical.SESSIONS_ROOT = self.kimi_sessions
        ksb._MSG_DIR = tmp / "messages"
        ksb._MSG_DIR.mkdir()
        # 旧档续聊短路判定（adopt_legacy）三处根全部同桩到临时目录，否则
        # 命中本机真实 ~/.kimi-code/sessions，已有同名 context.jsonl 的会话
        # 会被判「已是 SDK 会话」而不携带转录（v1.6.5 SDK 短路）。
        self.native_sessions_root = self.kimi_sessions
        self.sdk_share_dir = tmp / "sdk-share"
        ksc.native_sessions_root = lambda: self.native_sessions_root
        ksc.sdk_share_dir = lambda: self.sdk_share_dir
        ksb._sdk_sessions_root = lambda: self.native_sessions_root
        kimi_native_listing.invalidate()
        self.fake = FakeRegistry()
        api_sessions._registry = lambda: self.fake

    def tearDown(self):
        session_meta.SESSIONS_META_DIR = self._old_meta_dir
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry
        kimi_native_listing._root = self._old_scan_root
        wire_canonical.SESSIONS_ROOT = self._old_wc_root
        ksb._MSG_DIR = self._old_msg_dir
        ksc.native_sessions_root = self._old_native_sessions_root
        ksc.sdk_share_dir = self._old_sdk_share_dir
        ksb._sdk_sessions_root = self._old_sdk_sessions_root
        kimi_native_listing.invalidate()
        self._tmp.cleanup()

    def _make_native_archive(self, sid: str, title: str):
        sd = self.kimi_sessions / "wd_proj_a1b2c3d4e5f6" / sid
        (sd / "agents" / "main").mkdir(parents=True, exist_ok=True)
        (sd / "state.json").write_text(json.dumps(
            {"id": sid, "title": title, "cwd": "/tmp/proj",
             "createdAt": 1700000000000, "updatedAt": 1700000100000}))
        (sd / "agents" / "main" / "wire.jsonl").write_text("{}\n")
        kimi_native_listing.invalidate()

    def _set_native_title(self, sid: str, title: str):
        """模拟 kimi CLI 重写 native 标题。"""
        self._make_native_archive(sid, title)

    def list(self, **kw):
        kw.setdefault("page_size", 50)
        for k in ("include_archive", "exclude_empty", "archived_only",
                  "deleted_only"):
            kw.setdefault(k, False)
        return asyncio.run(api_sessions.list_sessions(**kw))["data"]["items"]

    def rename(self, sid: str, title):
        return api_sessions.rename_session_title(sid, {"title": title})

    def send(self, sid: str, body: dict):
        return asyncio.run(api_sessions.send_prompt(sid, body))


class TestSeedOnFirstListing(TitlePinBase):
    """1. 播种：native 首次进列表 → 当时标题进 meta（title_pinned=false）。"""

    def test_first_listing_seeds_meta(self):
        self._make_native_archive(self.SID, "openclaw作主控可行性台研究")
        items = self.list()
        self.assertEqual(items[0]["title"], "openclaw作主控可行性台研究")
        meta = session_meta.get(self.SID)
        self.assertEqual(meta["title"], "openclaw作主控可行性台研究")
        self.assertFalse(meta["title_pinned"])

    def test_seeded_meta_marks_session_seen(self):
        """播种后 meta 有档（exists），后续列表不再重复播种。"""
        self._make_native_archive(self.SID, "初名")
        self.assertFalse(session_meta.exists(self.SID))
        self.list()
        self.assertTrue(session_meta.exists(self.SID))


class TestFirstLockNoFollow(TitlePinBase):
    """2. 首锁不跟随：CLI 改 native 标题后，桥列表标题不变。"""

    def test_cli_rename_not_followed(self):
        self._make_native_archive(self.SID, "初名")
        self.assertEqual(self.list()[0]["title"], "初名")
        self._set_native_title(self.SID, "CLI 自动改写的新名")
        items = self.list()
        self.assertEqual(items[0]["title"], "初名")  # 不跟随
        self.assertEqual(session_meta.get(self.SID)["title"], "初名")

    def test_meta_without_title_falls_back_to_native(self):
        """meta 无标题（未播种成功的旧档）时回落 native 当前值。"""
        session_meta.update(self.SID, origin="", title="")
        self._make_native_archive(self.SID, "native 现名")
        self.assertEqual(self.list()[0]["title"], "native 现名")


class TestExplicitRenameWins(TitlePinBase):
    """3. 显式重命名覆盖一切：pinned 后任何自动路径不得覆盖。"""

    def test_rename_sets_pinned_and_list_returns_new(self):
        self._make_native_archive(self.SID, "native 名")
        self.list()  # 播种
        resp = self.rename(self.SID, "用户钦定名")
        self.assertEqual(resp["data"]["title"], "用户钦定名")
        self.assertTrue(resp["data"]["title_pinned"])
        meta = session_meta.get(self.SID)
        self.assertEqual(meta["title"], "用户钦定名")
        self.assertTrue(meta["title_pinned"])
        # CLI 再改名 → 列表仍返回用户钦定名
        self._set_native_title(self.SID, "CLI 又改")
        self.assertEqual(self.list()[0]["title"], "用户钦定名")

    def test_rename_before_first_listing_not_overwritten_by_seed(self):
        """先 PATCH 再首次进列表：播种不得覆盖显式命名。"""
        self._make_native_archive(self.SID, "native 名")
        self.rename(self.SID, "先钦定")
        self.assertEqual(self.list()[0]["title"], "先钦定")

    def test_auto_name_does_not_override_pinned(self):
        """桥自建会话：pinned 后发首条 prompt 不触发自动命名覆盖。"""
        sid = "session_bridge000-1111-2222-3333-ccccddddeeee"
        session_meta.update(sid, origin="bridge_owned", title="钦定",
                            title_pinned=True)
        self.send(sid, {"content": [{"type": "text", "text": "帮我写代码"}]})
        self.assertEqual(session_meta.get(sid)["title"], "钦定")


class TestUnlockFallback(TitlePinBase):
    """4. 解锁回落：空 title=解除锁定，回落自动。"""

    def test_unlock_reseeds_native_title(self):
        self._make_native_archive(self.SID, "初名")
        self.list()  # 播种
        self.rename(self.SID, "钦定")
        self._set_native_title(self.SID, "CLI 新名")
        self.assertEqual(self.list()[0]["title"], "钦定")  # pinned 不跟随
        resp = self.rename(self.SID, "")  # 解锁
        self.assertEqual(resp["data"]["title"], "")
        self.assertFalse(resp["data"]["title_pinned"])
        # 解锁后下次列表重新播种 native 当前标题
        self.assertEqual(self.list()[0]["title"], "CLI 新名")
        meta = session_meta.get(self.SID)
        self.assertEqual(meta["title"], "CLI 新名")
        self.assertFalse(meta["title_pinned"])

    def test_unlock_whitespace_only_treated_as_empty(self):
        self._make_native_archive(self.SID, "初名")
        self.list()
        self.rename(self.SID, "钦定")
        resp = self.rename(self.SID, "   ")
        self.assertFalse(resp["data"]["title_pinned"])


class TestAutoNameGuard(TitlePinBase):
    """5. 防污染：自动命名仅 title 空且非 native 生效。"""

    def test_auto_name_on_empty_bridge_session(self):
        sid = "session_bridge111-1111-2222-3333-ccccddddeeee"
        session_meta.update(sid, origin="bridge_owned")
        self.send(sid, {"content": [{"type": "text", "text": "第一行标题\n第二行"}]})
        self.assertEqual(session_meta.get(sid)["title"], "第一行标题")

    def test_auto_name_skipped_when_title_set(self):
        sid = "session_bridge222-1111-2222-3333-ccccddddeeee"
        session_meta.update(sid, origin="bridge_owned", title="已有名")
        self.send(sid, {"content": [{"type": "text", "text": "用户命令文本"}]})
        self.assertEqual(session_meta.get(sid)["title"], "已有名")

    def test_defensive_assertion_on_native(self):
        """防御断言：native 会话漏过代理路由到达自动命名 → AssertionError。

        正常路径 native 在 _route_native_prompt 已 return（本测试桩掉
        路由模拟"漏判"），断言保证自动命名绝不写 native 会话。
        """
        self._make_native_archive(self.SID, "native 名")
        self.list()  # 播种建 meta（native 会话在桥有档）

        async def no_route(session_id, content, body):
            return None

        old_route = api_sessions._route_native_prompt
        api_sessions._route_native_prompt = no_route
        try:
            with self.assertRaises(AssertionError):
                self.send(self.SID, {"content": [{"type": "text",
                                                  "text": "用户命令文本"}]})
        finally:
            api_sessions._route_native_prompt = old_route
        # 污染未发生：meta 标题仍是播种值，用户命令文本未写入
        self.assertEqual(session_meta.get(self.SID)["title"], "native 名")


if __name__ == "__main__":
    unittest.main()


class TestLegacyCarry(TitlePinBase):
    """旧档续聊（2026-12-05）：ACP 时代桥自建旧会话（桥 messages 有档、
    ~/.kimi-code 两处皆无）——origin 兜底判 native，旧口径 auto-name 断言
    500；应走 SDK 续聊并把旧转录前置进首条 prompt。"""

    def _make_legacy(self, sid, n=3):
        path = ksb._MSG_DIR / f"{sid}.jsonl"
        with open(path, "w", encoding="utf-8") as f:
            for i in range(n):
                f.write(json.dumps({"role": "user" if i % 2 == 0 else "assistant",
                                    "content": f"旧消息{i}",
                                    "created_at": f"2026-11-20T10:0{i}:00Z"}) + "\n")

    def test_adopt_migrates_and_returns_carry(self):
        sid = "3072a197-01e3-488a-a807-5cc83a7ceda0"
        self._make_legacy(sid)
        carry = ksb.adopt_legacy(sid)
        self.assertIn("旧消息0", carry)
        self.assertIn("旧消息2", carry)
        self.assertFalse((ksb._MSG_DIR / f"{sid}.jsonl").exists())
        self.assertTrue((ksb._MSG_DIR / f"{sid}.legacy.jsonl").is_file())
        # 只携带一次：已迁出后再调不动文件、回空
        self.assertEqual(ksb.adopt_legacy(sid), "")
        self.assertEqual([r["content"][0]["text"]
                          for r in ksb.legacy_records(sid)],
                         ["旧消息0", "旧消息1", "旧消息2"])

    def test_adopt_noop_without_archive(self):
        self.assertEqual(ksb.adopt_legacy("no-such-session"), "")
        self.assertEqual(ksb.legacy_records("no-such-session"), [])

    def test_send_carries_transcript_and_names(self):
        sid = "fc8d07b7-ffb8-4dac-8b96-41575e5e8122"
        self._make_legacy(sid)
        session_meta.update(sid, origin="")
        # 路由漏不到代理（两处皆无档案）→ 原生路径不接
        self.assertIsNone(asyncio.run(api_sessions._route_native_prompt(
            sid, [{"type": "text", "text": "hi"}], {})))
        r = self.send(sid, {"content": [{"type": "text", "text": "继续上次的工作"}]})
        self.assertEqual(r["data"]["status"], "running")  # 不再 AssertionError
        sent = self.fake.sessions[sid].sent[0]["content"][0]["text"]
        self.assertIn("<历史记录>", sent)
        self.assertIn("[user]\n旧消息0", sent)
        self.assertTrue(sent.endswith("以下是我的新消息：\n继续上次的工作"))
        self.assertEqual(session_meta.get(sid)["title"], "继续上次的工作")
        # 续聊后：SDK context 与旧档合并可读；首条 carry 只剥包裹、
        # 用户原文保留
        sess = self.fake.sessions[sid]
        _old_ctx = ksb.read_sdk_context
        ksb.read_sdk_context = lambda _sid: [
            {"id": "sdk0", "role": "user", "content": [{"type": "text",
              "text": ksb.LEGACY_CARRY_HEAD + "x" + ksb.LEGACY_CARRY_TAIL
                     + "继续上次的工作"}]},
            {"id": "sdk2", "role": "assistant",
             "content": [{"type": "text", "text": "收到"}]}]
        self.addCleanup(setattr, ksb, "read_sdk_context", _old_ctx)
        real = ksb.KimiSdkSession(sid)
        items, total = asyncio.run(real.read_messages(page_size=100))
        self.assertEqual(total, 5)  # 旧档 3 + 用户原文 1 + 回复 1
        texts = [i["content"][0]["text"] for i in items]
        self.assertEqual(texts[:2], ["收到", "继续上次的工作"])
        self.assertNotIn("【会话历史迁入】", "".join(texts))
