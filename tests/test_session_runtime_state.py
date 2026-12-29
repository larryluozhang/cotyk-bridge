"""session-runtime-state-01 单测：会话级运行方式（permission_mode/model）服务端真源。

背景（owner 2026-11-29 实证）：权限模式/模型此前只是各客户端本地 Prefs
档案偏好、发送时随 prompt 携带，谁发谁覆盖，多端显示各说各话。
本组测试冻结正典路线：桥出真源，所有端吃一个——

1. SDK 路径受理：POST /sessions/{id}/prompts（claude/codex/kimi 汇聚此端点）
   受理后把本次实际生效值写入 session_meta（last_permission_mode/last_model）；
2. 下发：GET /sessions 列表项与 GET /sessions/{id} 详情均返回
   permission_mode/model（取自 meta，空串=未知原样下发，客户端自行回落）；
3. 旧 meta 兼容：无 last_* 键的旧档读出空串、经 update 回写后键补齐且值仍空；
4. native 代理路径：原生服务受理后同样记录；原生拒绝/不可达不记录；
5. native 存量会话（桥从未代理过 prompt）值为空是正常态，不做臆测回填。

纯 stdlib unittest 裸跑：python3 tests/test_session_runtime_state.py
不启真桥/真原生服务；fastapi 缺失时 shim（同 test_kimi_native_proxy）。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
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

from bridge import api_sessions, backend, jsonl_store, kimi_native_listing  # noqa: E402
from bridge import kimi_native_lock, kimi_native_proxy, kimi_sdk_config  # noqa: E402
from bridge import session_meta  # noqa: E402


class FakeSession:
    def __init__(self):
        self.sent = []

    async def send(self, content, model, plan_mode, permission_mode):
        self.sent.append({"content": content, "model": model,
                          "plan_mode": plan_mode,
                          "permission_mode": permission_mode})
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


class RuntimeStateBase(unittest.TestCase):
    """meta 目录/后端/注册表/native 探测全部隔离到临时目录。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._old_meta_dir = session_meta.SESSIONS_META_DIR
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self._old_locks = kimi_native_lock._locks_root
        self._old_scan_root = kimi_native_listing._root
        session_meta.SESSIONS_META_DIR = tmp / "bridge-meta"
        session_meta.SESSIONS_META_DIR.mkdir()
        backend.BACKEND = "kimi"
        self.locks_dir = tmp / "locks"
        self.locks_dir.mkdir()
        kimi_native_lock._locks_root = lambda: self.locks_dir
        self.kimi_sessions = tmp / "kimi-sessions"
        self.kimi_sessions.mkdir()
        kimi_native_listing._root = lambda: self.kimi_sessions
        kimi_native_listing.invalidate()
        self.fake = FakeRegistry()
        api_sessions._registry = lambda: self.fake
        self.proxy_calls: list[dict] = []
        self._old_send = kimi_native_proxy.send_prompt
        self._old_get_session = kimi_native_proxy.get_session
        self._old_declared = kimi_sdk_config.kimi_declared_model_keys
        kimi_native_proxy.get_session = lambda sid: None
        kimi_sdk_config.kimi_declared_model_keys = lambda: ["kimi-k2"]

    def tearDown(self):
        session_meta.SESSIONS_META_DIR = self._old_meta_dir
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry
        kimi_native_lock._locks_root = self._old_locks
        kimi_native_listing._root = self._old_scan_root
        kimi_native_listing.invalidate()
        kimi_native_proxy.send_prompt = self._old_send
        kimi_native_proxy.get_session = self._old_get_session
        kimi_sdk_config.kimi_declared_model_keys = self._old_declared
        self._tmp.cleanup()

    def _stub_proxy_ok(self):
        def fake_send(session_id, content, model="", permission_mode=""):
            self.proxy_calls.append({
                "session_id": session_id, "content": content,
                "model": model, "permission_mode": permission_mode})
            return 200, {"code": 0, "msg": "success", "data": {
                "prompt_id": "msg_x", "status": "running"}}
        kimi_native_proxy.send_prompt = fake_send

    def _make_native_archive(self, sid: str):
        wd = self.kimi_sessions / "wd_proj_a1b2c3d4e5f6"
        sd = wd / sid
        (sd / "agents" / "main").mkdir(parents=True)
        (sd / "state.json").write_text(json.dumps(
            {"id": sid, "title": "native 会话", "cwd": "/tmp/proj",
             "createdAt": 1700000000000, "updatedAt": 1700000100000}))
        (sd / "agents" / "main" / "wire.jsonl").write_text("{}\n")
        kimi_native_listing.invalidate()

    def send(self, sid: str, body: dict):
        return asyncio.run(api_sessions.send_prompt(sid, body))

    def list_items(self, **kw):
        for k in ("include_archive", "exclude_empty", "archived_only",
                  "deleted_only"):
            kw.setdefault(k, False)
        return asyncio.run(api_sessions.list_sessions(**kw))["data"]["items"]

    def detail(self, sid: str):
        return asyncio.run(api_sessions.get_session(sid))["data"]


class TestSdkPathRecords(RuntimeStateBase):
    """1. SDK 路径受理后 meta 记录本次实际生效值。"""

    def test_explicit_values_recorded(self):
        resp = self.send("sid-sdk", {
            "content": [{"type": "text", "text": "你好"}],
            "model": "kimi-k2", "permission_mode": "yolo"})
        self.assertEqual(resp["code"], 0)
        m = session_meta.get("sid-sdk")
        self.assertEqual(m["last_permission_mode"], "yolo")
        self.assertEqual(m["last_model"], "kimi-k2")
        # 与发给后端的实收值一致
        sent = self.fake.sessions["sid-sdk"].sent[0]
        self.assertEqual(sent["model"], "kimi-k2")
        self.assertEqual(sent["permission_mode"], "yolo")

    def test_empty_permission_mode_records_manual(self):
        """body 不带 permission_mode 且 meta 未显式设置 → 实际生效 manual。"""
        self.send("sid-sdk", {"content": [{"type": "text", "text": "hi"}],
                              "model": "m1"})
        m = session_meta.get("sid-sdk")
        self.assertEqual(m["last_permission_mode"], "manual")
        self.assertEqual(m["last_model"], "m1")

    def test_meta_explicit_mode_fallback_recorded(self):
        """body 不带 mode 但 meta 有显式设置（permission_mode_set）→ 记 meta 值。"""
        session_meta.update("sid-sdk", permission_mode="auto",
                            permission_mode_set=True, origin="bridge_owned")
        self.send("sid-sdk", {"content": [{"type": "text", "text": "hi"}]})
        m = session_meta.get("sid-sdk")
        self.assertEqual(m["last_permission_mode"], "auto")
        self.assertEqual(m["last_model"], "")  # body 未带 model=服务端默认，记空

    def test_empty_content_not_recorded(self):
        resp = self.send("sid-sdk", {"content": []})
        self.assertEqual(resp["code"], 40000)
        self.assertEqual(session_meta.get("sid-sdk")["last_permission_mode"], "")


class TestServeDownstream(RuntimeStateBase):
    """2. GET 列表与详情下发 permission_mode/model。"""

    def test_list_and_detail_return_recorded_values(self):
        self.send("sid-sdk", {"content": [{"type": "text", "text": "hi"}],
                              "model": "kimi-k2", "permission_mode": "yolo"})
        items = {i["id"]: i for i in self.list_items(page_size=50)}
        self.assertEqual(items["sid-sdk"]["permission_mode"], "yolo")
        self.assertEqual(items["sid-sdk"]["model"], "kimi-k2")
        d = self.detail("sid-sdk")
        self.assertEqual(d["permission_mode"], "yolo")
        self.assertEqual(d["model"], "kimi-k2")

    def test_unknown_session_returns_empty_strings(self):
        """无 meta 档会话：两字段空串=未知，原样下发由客户端回落。"""
        d = self.detail("sid-ghost")
        self.assertEqual(d["permission_mode"], "")
        self.assertEqual(d["model"], "")


class TestLegacyMetaCompat(unittest.TestCase):
    """3. 旧 meta 文件无 last_* 键：读出空串、update 回写后补齐且值仍空。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_meta_dir = session_meta.SESSIONS_META_DIR
        session_meta.SESSIONS_META_DIR = Path(self._tmp.name)

    def tearDown(self):
        session_meta.SESSIONS_META_DIR = self._old_meta_dir
        self._tmp.cleanup()

    def _write_legacy(self, sid: str):
        """手写一份 1.2.0 之前的旧格式 meta（无 last_* 键）。"""
        legacy = {k: v for k, v in session_meta._DEFAULTS.items()
                  if k not in ("last_permission_mode", "last_model")}
        legacy["title"] = "旧会话"
        session_meta._path(sid).write_text(json.dumps(legacy))

    def test_legacy_file_reads_empty(self):
        self._write_legacy("sid-old")
        m = session_meta.get("sid-old")
        self.assertEqual(m["last_permission_mode"], "")
        self.assertEqual(m["last_model"], "")
        self.assertEqual(m["title"], "旧会话")

    def test_legacy_file_update_backfills_keys(self):
        self._write_legacy("sid-old")
        session_meta.update("sid-old", plan_mode=True)
        raw = json.loads(session_meta._path("sid-old").read_text())
        self.assertIn("last_permission_mode", raw)
        self.assertIn("last_model", raw)
        self.assertEqual(raw["last_permission_mode"], "")
        self.assertEqual(raw["last_model"], "")


class TestNativeProxyRecords(RuntimeStateBase):
    """4. native 代理路径：原生受理后同样记录；失败不记录。"""

    SID = "session_aaaabbbb-1111-2222-3333-ccccddddeeee"

    def test_native_accepted_records(self):
        self._stub_proxy_ok()
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, {
            "content": [{"type": "text", "text": "你好"}],
            "model": "kimi-k2", "permission_mode": "auto"})
        self.assertEqual(resp["code"], 0)
        m = session_meta.get(self.SID)
        self.assertEqual(m["last_permission_mode"], "auto")
        self.assertEqual(m["last_model"], "kimi-k2")
        # 与代理实收值一致（mode 经 meta 回落链后下发原生）
        self.assertEqual(self.proxy_calls[0]["permission_mode"], "auto")
        self.assertEqual(self.proxy_calls[0]["model"], "kimi-k2")

    def test_native_accepted_without_mode_records_manual(self):
        """native 受理但 body 未带 mode（桥未代发）→ 按发送侧默认记 manual。"""
        self._stub_proxy_ok()
        self._make_native_archive(self.SID)
        self.send(self.SID, {"content": [{"type": "text", "text": "你好"}]})
        m = session_meta.get(self.SID)
        self.assertEqual(m["last_permission_mode"], "manual")
        self.assertEqual(m["last_model"], "")

    def test_native_rejected_not_recorded(self):
        def boom(session_id, content, model="", permission_mode=""):
            err = kimi_native_proxy.NativeProxyError(400, b"{}", "bad input")
            err.parsed = {"code": 40001, "msg": "bad input"}
            raise err
        kimi_native_proxy.send_prompt = boom
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, {
            "content": [{"type": "text", "text": "你好"}],
            "model": "kimi-k2", "permission_mode": "yolo"})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(session_meta.get(self.SID)["last_permission_mode"], "")
        self.assertEqual(session_meta.get(self.SID)["last_model"], "")

    def test_native_unreachable_not_recorded(self):
        def boom(session_id, content, model="", permission_mode=""):
            raise kimi_native_proxy.NativeProxyError(
                None, detail="原生服务不可达")
        kimi_native_proxy.send_prompt = boom
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, {
            "content": [{"type": "text", "text": "你好"}],
            "model": "kimi-k2", "permission_mode": "yolo"})
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(session_meta.get(self.SID)["last_permission_mode"], "")


class TestNativeStockUnknown(RuntimeStateBase):
    """5. native 存量会话（桥从未代理过 prompt）：列表/详情空串，不臆测回填。"""

    SID = "session_stock-native-0000-0000-000000000000"

    def test_stock_native_list_and_detail_empty(self):
        self._make_native_archive(self.SID)
        items = {i["id"]: i for i in self.list_items(page_size=50)}
        self.assertIn(self.SID, items)
        self.assertEqual(items[self.SID]["permission_mode"], "")
        self.assertEqual(items[self.SID]["model"], "")
        d = self.detail(self.SID)
        self.assertEqual(d["permission_mode"], "")
        self.assertEqual(d["model"], "")


class TestClaudeListBranch(unittest.TestCase):
    """claude jsonl 分支：列表项带两字段（meta 记录值/空串）。"""

    SID = "sid-claude"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_meta_dir = session_meta.SESSIONS_META_DIR
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self._old_list = jsonl_store.list_sessions
        session_meta.SESSIONS_META_DIR = Path(self._tmp.name)
        backend.BACKEND = "claude"
        self.fake = FakeRegistry()
        api_sessions._registry = lambda: self.fake
        now = time.time()
        jsonl_store.list_sessions = lambda: [{
            "id": self.SID, "title": "t", "last_prompt": "p",
            "updated_at": now, "workspace_id": ""}]

    def tearDown(self):
        session_meta.SESSIONS_META_DIR = self._old_meta_dir
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry
        jsonl_store.list_sessions = self._old_list
        self._tmp.cleanup()

    def _list(self):
        return asyncio.run(api_sessions.list_sessions(
            page_size=50, include_archive=False, exclude_empty=False,
            archived_only=False, deleted_only=False))["data"]["items"]

    def test_recorded_values_served(self):
        session_meta.update(self.SID, last_permission_mode="auto",
                            last_model="opus")
        items = {i["id"]: i for i in self._list()}
        self.assertEqual(items[self.SID]["permission_mode"], "auto")
        self.assertEqual(items[self.SID]["model"], "opus")

    def test_legacy_meta_empty_strings(self):
        items = {i["id"]: i for i in self._list()}
        self.assertEqual(items[self.SID]["permission_mode"], "")
        self.assertEqual(items[self.SID]["model"], "")


class TestRequestModelResolution(unittest.TestCase):
    """6. request model resolution is shared and response echoes adopted model."""

    def test_body_model_beats_metadata_model(self):
        from bridge import request_model

        body = {"model": "  top-model ", "metadata": {"model": "meta-model"}}
        self.assertEqual(request_model.resolve_request_model(body), "top-model")

    def test_metadata_model_used_when_body_model_empty(self):
        from bridge import request_model

        body = {"metadata": {"model": "meta-model"}}
        self.assertEqual(request_model.resolve_request_model(body), "meta-model")

    def test_stored_session_model_used_when_no_request_model(self):
        from bridge import request_model

        meta = {"model": "stored-model", "last_model": "last-model"}
        self.assertEqual(
            request_model.resolve_request_model({}, meta), "stored-model")

    def test_last_model_used_when_no_top_level_model(self):
        from bridge import request_model

        meta = {"model": "", "last_model": "last-model"}
        self.assertEqual(
            request_model.resolve_request_model({}, meta), "last-model")

    def test_default_model_as_last_resort(self):
        from bridge import request_model

        self.assertEqual(
            request_model.resolve_request_model({}, None, "default-model"),
            "default-model")

    def test_whitespace_models_are_empty(self):
        from bridge import request_model

        self.assertEqual(request_model.resolve_request_model({"model": "  "}), "")

    def test_echo_adds_model_fields_and_keeps_status(self):
        from bridge import request_model

        data = request_model.add_model_echo(
            {"status": "running"}, "gw/ns-model-a")
        self.assertEqual(data["status"], "running")
        self.assertEqual(data["model"], "gw/ns-model-a")
        self.assertEqual(data["effective_model"], "gw/ns-model-a")

    def test_echo_none_when_no_model(self):
        from bridge import request_model

        data = request_model.add_model_echo({"status": "queued"}, "")
        self.assertEqual(data["status"], "queued")
        self.assertIsNone(data["model"])
        self.assertIsNone(data["effective_model"])

    def test_echo_keeps_caller_model(self):
        from bridge import request_model

        data = request_model.add_model_echo(
            {"status": "running", "model": "existing"}, "gw/ns-model-a")
        self.assertEqual(data["model"], "existing")
        self.assertEqual(data["effective_model"], "gw/ns-model-a")


class TestRegistryPromptModelResolution(RuntimeStateBase):
    """7. send_prompt uses the shared resolver and echoes model fields."""

    def _send(self, body: dict):
        return self.send("sid-sdk", {"content": [{"type": "text", "text": "hi"}], **body})

    def test_metadata_model_is_used_when_no_body_model(self):
        resp = self._send({"metadata": {"model": "gw/ns-model-a"}})
        self.assertEqual(resp["code"], 0)
        sent = self.fake.sessions["sid-sdk"].sent[0]
        self.assertEqual(sent["model"], "gw/ns-model-a")
        self.assertEqual(resp["data"]["status"], "running")
        self.assertEqual(resp["data"]["model"], "gw/ns-model-a")
        self.assertEqual(resp["data"]["effective_model"], "gw/ns-model-a")
        m = session_meta.get("sid-sdk")
        self.assertEqual(m["last_model"], "gw/ns-model-a")

    def test_body_model_beats_metadata_model(self):
        resp = self._send({
            "model": "top-model", "metadata": {"model": "meta-model"}})
        self.assertEqual(resp["code"], 0)
        sent = self.fake.sessions["sid-sdk"].sent[0]
        self.assertEqual(sent["model"], "top-model")
        self.assertEqual(resp["data"]["model"], "top-model")
        self.assertEqual(resp["data"]["effective_model"], "top-model")

    def test_no_model_stays_empty(self):
        resp = self._send({})
        self.assertEqual(resp["code"], 0)
        sent = self.fake.sessions["sid-sdk"].sent[0]
        self.assertEqual(sent["model"], "")
        self.assertIsNone(resp["data"]["model"])
        self.assertIsNone(resp["data"]["effective_model"])
        self.assertEqual(session_meta.get("sid-sdk")["last_model"], "")


if __name__ == "__main__":
    unittest.main()
