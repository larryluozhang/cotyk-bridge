"""kimi-native-proxy-01 单测：native 会话代理转发路由 + 空壳防御。

覆盖（任务验收四条）：
1. 代理转发：origin=native 会话 POST prompts → 转发原生服务，透传
   content/model/permission_mode，回传原生响应；
2. 原生不可达 → HTTP 503 明确报错；原生 5xx → 同状态透传；原生 4xx →
   502 带原生 msg——均不回落 SDK；
3. 空壳防御断言：native 会话进 _SdkHandle.ensure → NativeSessionBusyError
   （RuntimeError 子类，api 层映射 40913），
   Session.resume/create 零调用；
4. origin=bridge（SDK 自建）会话不受影响：仍走 SDK 注册表路径。

纯 stdlib unittest 裸跑：python3 tests/test_kimi_native_proxy.py
不启真桥/真原生服务；fastapi 缺失时 shim（同 test_kimi_native_listing）。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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

from bridge import api_sessions, backend, kimi_native_listing, session_meta  # noqa: E402
from bridge import kimi_native_lock, kimi_native_proxy, kimi_sdk_config  # noqa: E402


def _http_status(resp) -> int:
    """真 fastapi JSONResponse 与 shim 统一取状态码。"""
    return resp.status_code


def _http_content(resp) -> dict:
    if hasattr(resp, "content"):
        return resp.content
    return json.loads(bytes(resp.body).decode("utf-8"))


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
        self.get_calls: list[str] = []

    def get(self, session_id: str):
        self.get_calls.append(session_id)
        s = self.sessions.get(session_id)
        if not s:
            s = FakeSession()
            self.sessions[session_id] = s
        return s

    def busy(self, session_id: str) -> bool:
        return False

    def pending_interaction(self, session_id: str) -> str:
        return "none"


class ProxyRouteBase(unittest.TestCase):
    SID = "session_aaaabbbb-1111-2222-3333-ccccddddeeee"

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
        # 默认原生服务可达性桩：各用例覆写
        self.proxy_calls: list[dict] = []
        self._old_send = kimi_native_proxy.send_prompt
        self._old_get_session = kimi_native_proxy.get_session
        self._old_declared = kimi_sdk_config.kimi_declared_model_keys
        kimi_native_proxy.get_session = lambda sid: None
        # 缺省声明常见测试模型，避免宿主真实 ~/.kimi-code 配置影响用例
        kimi_sdk_config.kimi_declared_model_keys = (
            lambda: ["kimi-k2", "auto:cc-main"])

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

    def _write_lock(self, sid: str, pid: int):
        (self.locks_dir / f"{sid}.lock").write_text(
            json.dumps({"pid": pid, "clientIdentity": "kimi_code_cli"}))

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

    BODY = {"content": [{"type": "text", "text": "你好"}],
            "model": "kimi-k2", "permission_mode": "auto"}


class TestProxyForward(ProxyRouteBase):
    """1. 代理转发：native 会话走原生服务，透传三字段，回传原生响应。"""

    def test_native_archive_session_proxied(self):
        self._stub_proxy_ok()
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, dict(self.BODY))
        self.assertEqual(len(self.proxy_calls), 1)
        call = self.proxy_calls[0]
        self.assertEqual(call["session_id"], self.SID)
        self.assertEqual(call["content"],
                         [{"type": "text", "text": "你好"}])
        self.assertEqual(call["model"], "kimi-k2")
        self.assertEqual(call["permission_mode"], "auto")
        # 回传原生响应 data
        self.assertEqual(resp["code"], 0)
        self.assertEqual(resp["data"]["prompt_id"], "msg_x")
        self.assertEqual(resp["data"]["status"], "running")
        self.assertEqual(resp["data"]["via"], "native_proxy")
        # 未触碰 SDK 注册表
        self.assertEqual(self.fake.get_calls, [])

    def test_native_lock_holder_proxied_not_409(self):
        """活跃锁语义修正：锁被 native 持有且原生可达 → 走代理，不再 409。"""
        self._stub_proxy_ok()
        # 锁在场即原生服务在场——早拦探针口径同步（原生在册→代理）
        kimi_native_proxy.get_session = lambda sid: {"id": sid}
        self._write_lock(self.SID, os.getpid())  # 当前进程必存活
        resp = self.send(self.SID, dict(self.BODY))
        self.assertEqual(len(self.proxy_calls), 1)
        self.assertEqual(resp["code"], 0)
        self.assertEqual(resp["data"]["via"], "native_proxy")
        self.assertEqual(self.fake.get_calls, [])

    def test_meta_tagged_native_proxied_via_server_check(self):
        """meta 打标 native + 档案扫描未命中 → 问原生服务确认后代理。"""
        self._stub_proxy_ok()
        session_meta.update(self.SID, origin="native", title="旧 native")
        kimi_native_proxy.get_session = lambda sid: {"id": sid}
        resp = self.send(self.SID, dict(self.BODY))
        self.assertEqual(len(self.proxy_calls), 1)
        self.assertEqual(resp["data"]["via"], "native_proxy")


class TestProxyFailures(ProxyRouteBase):
    """2. 原生不可达/5xx/4xx：明确报错，绝不回落 SDK。"""

    def test_unreachable_503(self):
        def boom(session_id, content, model="", permission_mode=""):
            raise kimi_native_proxy.NativeProxyError(
                None, detail="原生服务不可达: connection refused")
        kimi_native_proxy.send_prompt = boom
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, dict(self.BODY))
        self.assertEqual(_http_status(resp), 503)
        content = _http_content(resp)
        self.assertEqual(content["code"], 50301)
        self.assertIn("不可达", content["msg"])
        self.assertEqual(self.fake.get_calls, [])  # 未回落 SDK

    def test_native_5xx_passthrough(self):
        def boom(session_id, content, model="", permission_mode=""):
            raise kimi_native_proxy.NativeProxyError(500, b"{}", "原生服务 500")
        kimi_native_proxy.send_prompt = boom
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, dict(self.BODY))
        self.assertEqual(_http_status(resp), 500)
        content = _http_content(resp)
        self.assertEqual(content["code"], 50201)
        self.assertEqual(content["data"]["native_status"], 500)
        self.assertEqual(self.fake.get_calls, [])

    def test_native_4xx_rejected_with_native_msg(self):
        def boom(session_id, content, model="", permission_mode=""):
            err = kimi_native_proxy.NativeProxyError(
                400, b"{}", "content: Invalid input")
            err.parsed = {"code": 40001, "msg": "content: Invalid input"}
            raise err
        kimi_native_proxy.send_prompt = boom
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, dict(self.BODY))
        self.assertEqual(_http_status(resp), 502)
        content = _http_content(resp)
        self.assertEqual(content["code"], 50202)
        self.assertIn("content: Invalid input", content["msg"])
        self.assertEqual(self.fake.get_calls, [])


class TestProxyModelPreflight(ProxyRouteBase):
    """Part A：未配置到目标机的显式模型 → 明确 400，绝不转发原生（502）。"""

    def test_unknown_model_returns_400_without_forward(self):
        kimi_sdk_config.kimi_declared_model_keys = lambda: ["kimi-k2"]
        self._stub_proxy_ok()
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, {"content": [{"type": "text", "text": "hi"}],
                                    "model": "unwalled/auto:cc-main"})
        self.assertEqual(_http_status(resp), 400)
        content = _http_content(resp)
        self.assertEqual(content["code"], 40012)
        self.assertEqual(content["data"]["status"], "model_not_on_host")
        self.assertIn("unwalled/auto:cc-main", content["msg"])
        self.assertEqual(self.proxy_calls, [])
        self.assertEqual(self.fake.get_calls, [])

    def test_auto_alias_not_blocked_and_proxy_still_strips(self):
        kimi_sdk_config.kimi_declared_model_keys = lambda: ["kimi-k2"]
        self._stub_proxy_ok()
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, {"content": [{"type": "text", "text": "hi"}],
                                    "model": "auto:cc-main"})
        self.assertEqual(resp["code"], 0)
        self.assertEqual(len(self.proxy_calls), 1)
        # 路由层不剥别名，剥离仍由 kimi_native_proxy.send_prompt 负责
        self.assertEqual(self.proxy_calls[0]["model"], "auto:cc-main")

    def test_declared_none_stays_permissive(self):
        kimi_sdk_config.kimi_declared_model_keys = lambda: None
        self._stub_proxy_ok()
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, {"content": [{"type": "text", "text": "hi"}],
                                    "model": "unwalled/auto:cc-main"})
        self.assertEqual(resp["code"], 0)
        self.assertEqual(len(self.proxy_calls), 1)

    def test_bare_official_name_matches_prefixed_declared_key(self):
        kimi_sdk_config.kimi_declared_model_keys = (
            lambda: ["kimi-code/kimi-for-coding"])
        self._stub_proxy_ok()
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, {"content": [{"type": "text", "text": "hi"}],
                                    "model": "kimi-for-coding"})
        self.assertEqual(resp["code"], 0)
        self.assertEqual(len(self.proxy_calls), 1)

class TestBridgeSessionUnaffected(ProxyRouteBase):
    """4. origin=bridge（SDK 自建）会话不受影响：仍走 SDK 注册表。"""

    def test_bridge_owned_session_uses_registry(self):
        self._stub_proxy_ok()
        session_meta.update(self.SID, origin="bridge_owned",
                            kimi_adapter="kimi-agent-sdk", title="桥自建")
        # 即使原生档案里也有同 ID（同店），bridge_owned 打标优先
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, dict(self.BODY))
        self.assertEqual(self.proxy_calls, [])       # 未走代理
        self.assertEqual(self.fake.get_calls, [self.SID])
        self.assertEqual(resp["code"], 0)
        self.assertEqual(resp["data"]["status"], "running")
        sess = self.fake.sessions[self.SID]
        self.assertEqual(sess.sent[0]["model"], "kimi-k2")
        self.assertEqual(sess.sent[0]["permission_mode"], "auto")

    def test_unknown_session_uses_registry(self):
        """无任何 native 证据的新会话：维持 SDK 路径（新建场景）。"""
        self._stub_proxy_ok()
        resp = self.send("session_brand-new", dict(self.BODY))
        self.assertEqual(self.proxy_calls, [])
        self.assertEqual(self.fake.get_calls, ["session_brand-new"])
        self.assertEqual(resp["data"]["status"], "running")

    def test_registered_sdk_session_not_proxied(self):
        """meta 未打标但已被 SDK 注册表接管（bridge 会话）→ 不代理。"""
        self._stub_proxy_ok()
        self.fake.sessions[self.SID] = FakeSession()
        self._make_native_archive(self.SID)
        resp = self.send(self.SID, dict(self.BODY))
        self.assertEqual(self.proxy_calls, [])
        self.assertEqual(resp["data"]["status"], "running")
        self.assertNotIn("via", resp["data"])


class TestShellGuard(unittest.TestCase):
    """3. 空壳防御断言：native 会话进 SDK ensure → RuntimeError，零 SDK 调用。"""

    def setUp(self):
        import bridge.kimi_sdk_backend as ksb
        self.ksb = ksb
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._old_meta_dir = session_meta.SESSIONS_META_DIR
        self._old_locks = kimi_native_lock._locks_root
        self._old_scan_root = kimi_native_listing._root
        session_meta.SESSIONS_META_DIR = tmp / "bridge-meta"
        session_meta.SESSIONS_META_DIR.mkdir()
        self.locks_dir = tmp / "locks"
        self.locks_dir.mkdir()
        kimi_native_lock._locks_root = lambda: self.locks_dir
        self.kimi_sessions = tmp / "kimi-sessions"
        self.kimi_sessions.mkdir()
        kimi_native_listing._root = lambda: self.kimi_sessions
        kimi_native_listing.invalidate()
        # wire_canonical.find_session_dir 直查 SESSIONS_ROOT，一并指向临时目录
        import bridge.wire_canonical as wc
        self._old_wc_root = wc.SESSIONS_ROOT
        wc.SESSIONS_ROOT = self.kimi_sessions

    def tearDown(self):
        import bridge.wire_canonical as wc
        session_meta.SESSIONS_META_DIR = self._old_meta_dir
        kimi_native_lock._locks_root = self._old_locks
        kimi_native_listing._root = self._old_scan_root
        kimi_native_listing.invalidate()
        wc.SESSIONS_ROOT = self._old_wc_root
        self._tmp.cleanup()

    def _make_native_archive(self, sid: str):
        sd = self.kimi_sessions / "wd_proj_a1b2c3d4e5f6" / sid
        (sd / "agents" / "main").mkdir(parents=True)
        (sd / "state.json").write_text(json.dumps(
            {"id": sid, "title": "n", "cwd": "/tmp",
             "createdAt": 1, "updatedAt": 1}))
        (sd / "agents" / "main" / "wire.jsonl").write_text("{}\n")
        kimi_native_listing.invalidate()

    def _ensure(self, sid: str):
        handle = self.ksb._SdkHandle()
        return asyncio.run(handle.ensure(sid, "/tmp", "", "manual"))

    def test_native_archive_raises_before_sdk(self):
        sid = "session_deadbeef-0000-1111-2222-333344445555"
        self._make_native_archive(sid)
        with patch.object(self.ksb, "_sdk") as sdk_mock:
            with self.assertRaises(RuntimeError) as ctx:
                self._ensure(sid)
        self.assertIn("Native 活跃", str(ctx.exception))
        sdk_mock.Session.resume.assert_not_called()
        sdk_mock.Session.create.assert_not_called()

    def test_native_lock_holder_raises_before_sdk(self):
        sid = "session_cafebabe-0000-1111-2222-333344445555"
        (self.locks_dir / f"{sid}.lock").write_text(
            json.dumps({"pid": os.getpid(),
                        "clientIdentity": "kimi_code_cli"}))
        with patch.object(self.ksb, "_sdk") as sdk_mock:
            with self.assertRaises(RuntimeError) as ctx:
                self._ensure(sid)
        self.assertIn("Native 活跃", str(ctx.exception))
        sdk_mock.Session.resume.assert_not_called()
        sdk_mock.Session.create.assert_not_called()

    def test_bridge_owned_passes_guard(self):
        """bridge_owned 会话过防御（SDK 缺失时落到原 ImportError 路径，
        证明未被防御拦截）。"""
        sid = "session_bridge-0000-1111-2222-333344445555"
        session_meta.update(sid, origin="bridge_owned")
        try:
            self._ensure(sid)
        except RuntimeError as e:
            self.assertNotIn("Native 活跃", str(e))
        except Exception:
            pass  # SDK 未装/其他环境错误均可，关键是非防御拦截


class TestProxyClient(unittest.TestCase):
    """代理客户端本身：payload 构造（空 model 省略）与错误映射。"""

    def setUp(self):
        self._old_request = kimi_native_proxy._request
        self.requests: list[dict] = []

    def tearDown(self):
        kimi_native_proxy._request = self._old_request

    def _stub(self, status: int, body: bytes):
        def fake(method, path, payload=None, timeout=0):
            self.requests.append({"method": method, "path": path,
                                  "payload": payload})
            return status, body
        kimi_native_proxy._request = fake

    def test_empty_model_omitted(self):
        self._stub(200, b'{"code":0,"data":{"status":"running"}}')
        kimi_native_proxy.send_prompt("session_x",
                                      [{"type": "text", "text": "hi"}],
                                      model="", permission_mode="manual")
        payload = self.requests[0]["payload"]
        self.assertNotIn("model", payload)  # 原生 schema 拒空串 model（实测 40001）
        self.assertEqual(payload["permission_mode"], "manual")
        self.assertEqual(self.requests[0]["path"],
                         "/api/v1/sessions/session_x/prompts")

    def test_model_included_when_set(self):
        self._stub(200, b'{"code":0,"data":{"status":"running"}}')
        kimi_native_proxy.send_prompt("session_x",
                                      [{"type": "text", "text": "hi"}],
                                      model="kimi-k2", permission_mode="auto")
        self.assertEqual(self.requests[0]["payload"]["model"], "kimi-k2")

    def test_auto_alias_omitted(self):
        # MODEL-ALIAS 2026-12-07：账本模型池路由别名（auto:*）原生不认识，
        # 剥掉后不传 model → 原生默认路由（防 50202 "Model ... not configured"）。
        self._stub(200, b'{"code":0,"data":{"status":"running"}}')
        kimi_native_proxy.send_prompt(
            "session_x", [{"type": "text", "text": "hi"}],
            model="auto:kimi", permission_mode="manual")
        payload = self.requests[0]["payload"]
        self.assertNotIn("model", payload)
        self.assertEqual(payload["permission_mode"], "manual")

    def test_5xx_raises(self):
        self._stub(503, b"{}")
        with self.assertRaises(kimi_native_proxy.NativeProxyError) as ctx:
            kimi_native_proxy.send_prompt("session_x", [])
        self.assertEqual(ctx.exception.status, 503)

    def test_4xx_raises_with_parsed(self):
        self._stub(400, '{"code":40001,"msg":"bad"}'.encode())
        with self.assertRaises(kimi_native_proxy.NativeProxyError) as ctx:
            kimi_native_proxy.send_prompt("session_x", [])
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.parsed["msg"], "bad")


class TestNativeSteerClient(unittest.TestCase):
    """代理客户端 steer_prompts：请求构造与错误映射（同 send_prompt 口径）。"""

    def setUp(self):
        self._old_request = kimi_native_proxy._request
        self.requests: list[dict] = []

    def tearDown(self):
        kimi_native_proxy._request = self._old_request

    def _stub(self, status: int, body: bytes):
        def fake(method, path, payload=None, timeout=0):
            self.requests.append({"method": method, "path": path,
                                  "payload": payload})
            return status, body
        kimi_native_proxy._request = fake

    def test_request_shape(self):
        self._stub(200, b'{"code":0,"msg":"success","data":{"prompt_id":"m1"}}')
        status, parsed = kimi_native_proxy.steer_prompts(
            "session_x", ["m1", "m2"])
        self.assertEqual(status, 200)
        self.assertEqual(self.requests[0]["method"], "POST")
        self.assertEqual(self.requests[0]["path"],
                         "/api/v1/sessions/session_x/prompts:steer")
        self.assertEqual(self.requests[0]["payload"],
                         {"prompt_ids": ["m1", "m2"]})
        self.assertEqual(parsed["data"]["prompt_id"], "m1")

    def test_5xx_raises(self):
        self._stub(503, b"{}")
        with self.assertRaises(kimi_native_proxy.NativeProxyError) as ctx:
            kimi_native_proxy.steer_prompts("session_x", ["m1"])
        self.assertEqual(ctx.exception.status, 503)

    def test_4xx_raises_with_parsed(self):
        self._stub(400, '{"code":40001,"msg":"no active turn"}'.encode())
        with self.assertRaises(kimi_native_proxy.NativeProxyError) as ctx:
            kimi_native_proxy.steer_prompts("session_x", ["m1"])
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.parsed["msg"], "no active turn")

    def test_200_wrapped_error_raises(self):
        self._stub(200, '{"code":40001,"msg":"no active turn to steer"}'.encode())
        with self.assertRaises(kimi_native_proxy.NativeProxyError) as ctx:
            kimi_native_proxy.steer_prompts("session_x", ["m1"])
        self.assertEqual(ctx.exception.status, 200)
        self.assertEqual(ctx.exception.parsed["msg"], "no active turn to steer")


class SteerableSession(FakeSession):
    def __init__(self):
        super().__init__()
        self.queue: list = []
        self.steer_calls: list[list] = []

    async def steer(self, prompt_ids):
        self.steer_calls.append(list(prompt_ids))
        return list(prompt_ids), ""


class TestNativeSteerRoute(ProxyRouteBase):
    """native steer 路由：代理成功映射 / 原生拒绝透传 / SDK 路径不回归。"""

    def setUp(self):
        super().setUp()
        self._old_steer = kimi_native_proxy.steer_prompts
        self.steer_calls: list[dict] = []

    def tearDown(self):
        kimi_native_proxy.steer_prompts = self._old_steer
        super().tearDown()

    def _stub_steer_ok(self):
        def fake_steer(session_id, prompt_ids):
            self.steer_calls.append({"session_id": session_id,
                                     "prompt_ids": list(prompt_ids)})
            return 200, {"code": 0, "msg": "success", "data": {
                "prompt_id": prompt_ids[0], "status": "steered"}}
        kimi_native_proxy.steer_prompts = fake_steer

    def _stub_steer_reject(self):
        def fake_steer(session_id, prompt_ids):
            err = kimi_native_proxy.NativeProxyError(
                200, '{"code":40001,"msg":"no active turn to steer"}'.encode(),
                "no active turn to steer")
            err.parsed = {"code": 40001, "msg": "no active turn to steer"}
            raise err
        kimi_native_proxy.steer_prompts = fake_steer

    def steer(self, sid: str, body: dict):
        return asyncio.run(api_sessions.steer_prompts(sid, body))

    def test_native_session_steered_via_proxy(self):
        self._stub_steer_ok()
        self._make_native_archive(self.SID)
        resp = self.steer(self.SID, {"prompt_ids": ["msg_1"]})
        self.assertEqual(len(self.steer_calls), 1)
        self.assertEqual(self.steer_calls[0]["session_id"], self.SID)
        self.assertEqual(self.steer_calls[0]["prompt_ids"], ["msg_1"])
        self.assertEqual(resp["code"], 0)
        self.assertTrue(resp["data"]["steered"])
        self.assertEqual(resp["data"]["prompt_ids"], ["msg_1"])
        # 不进 SDK registry
        self.assertEqual(self.fake.get_calls, [])

    def test_native_reject_msg_passthrough(self):
        self._stub_steer_reject()
        self._make_native_archive(self.SID)
        resp = self.steer(self.SID, {"prompt_ids": ["msg_1"]})
        self.assertEqual(resp["code"], 40001)
        self.assertEqual(resp["msg"], "no active turn to steer")

    def test_sdk_session_path_unchanged(self):
        sess = SteerableSession()
        self.fake.sessions[self.SID] = sess
        # 无 native 档案/锁 → 走 registry，不碰代理 steer
        resp = self.steer(self.SID, {"prompt_ids": ["msg_1"]})
        self.assertEqual(sess.steer_calls, [["msg_1"]])
        self.assertEqual(resp["code"], 0)
        self.assertTrue(resp["data"]["steered"])
        self.assertEqual(resp["data"]["prompt_ids"], ["msg_1"])
        self.assertEqual(self.steer_calls, [])


if __name__ == "__main__":
    unittest.main()
