"""native-active-lock-01（2026-12-05 owner 立项）：9102 打开 native 会话
前的 :58627 原生服务活跃锁检测。

验收映射：
1. 模拟占用（锁文件持锁进程存活 / native 档案在场）且原生不可达 →
   转发优先：代理路径明确 503（code=50301），绝不回落 SDK 空壳
   （注册表不建项、meta 不落 title/last_*）；
2. 未占用（无锁无档案）→ 正常打开（SDK 路径照走）；
3. 原生可达（:58627 在册）→ 维持 kimi-native-proxy-01 代理转发语义，
   不早拦（回归保护：既有「锁持有→代理」行为不变）。

纯 stdlib unittest 裸跑：python3 tests/test_native_active_lock.py
不启真桥、不启原生服务：锁目录/档案目录/原生探针全部指向临时目录。
"""
from __future__ import annotations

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
                    kimi_native_proxy, kimi_sdk_config, session_meta)
from bridge import kimi_native_lock as L

SID = "session_dead1234-5678-9abc-def0-123456789abc"
BODY = {"content": [{"type": "text", "text": "你好"}], "model": "kimi-k2"}


class FakeSession:
    def __init__(self):
        self.sent = []

    async def send(self, content, model, plan_mode, permission_mode):
        self.sent.append({"content": content, "model": model})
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


def _http(resp):
    return resp.status_code if hasattr(resp, "status_code") else 200


def _body(resp):
    if hasattr(resp, "body"):
        return json.loads(bytes(resp.body).decode("utf-8"))
    if hasattr(resp, "content"):
        return json.loads(bytes(resp.content).decode("utf-8"))
    return resp


class NativeActiveLockTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._old = (session_meta.SESSIONS_META_DIR, backend.BACKEND,
                     api_sessions._registry, L._locks_root,
                     kimi_native_listing._root,
                     kimi_native_proxy.get_session,
                     kimi_native_proxy.send_prompt,
                     kimi_sdk_config.kimi_declared_model_keys)
        session_meta.SESSIONS_META_DIR = tmp / "meta"
        session_meta.SESSIONS_META_DIR.mkdir()
        backend.BACKEND = "kimi"
        self.locks = tmp / "locks"
        self.locks.mkdir()
        L._locks_root = lambda: self.locks
        self.sessions_root = tmp / "sessions"
        self.sessions_root.mkdir()
        kimi_native_listing._root = lambda: self.sessions_root
        kimi_native_listing.invalidate()
        import bridge.wire_canonical as wc
        self._old_wc_root = wc.SESSIONS_ROOT
        wc.SESSIONS_ROOT = self.sessions_root
        self.fake = FakeRegistry()
        api_sessions._registry = lambda: self.fake
        # 默认：原生服务不可达（早拦语义生效场景）
        kimi_native_proxy.get_session = lambda sid: None
        kimi_native_proxy.send_prompt = self._no_proxy
        # 隔离宿主真实 native 配置；BODY 的 kimi-k2 视为已声明
        kimi_sdk_config.kimi_declared_model_keys = lambda: ["kimi-k2"]

    def tearDown(self):
        (session_meta.SESSIONS_META_DIR, backend.BACKEND,
         api_sessions._registry, L._locks_root,
         kimi_native_listing._root,
         kimi_native_proxy.get_session,
         kimi_native_proxy.send_prompt,
         kimi_sdk_config.kimi_declared_model_keys) = self._old
        import bridge.wire_canonical as wc
        wc.SESSIONS_ROOT = self._old_wc_root
        kimi_native_listing.invalidate()
        self._tmp.cleanup()

    @staticmethod
    def _no_proxy(session_id, content, model="", permission_mode=""):
        raise AssertionError("不应走代理路径")

    def _write_lock(self, sid: str, pid: int):
        (self.locks / f"{sid}.lock").write_text(
            json.dumps({"pid": pid, "clientIdentity": "kimi_code_cli"}))

    def _make_native_archive(self, sid: str):
        sd = self.sessions_root / "wd_proj_a1b2c3d4e5f6" / sid
        (sd / "agents" / "main").mkdir(parents=True)
        (sd / "state.json").write_text(json.dumps(
            {"id": sid, "title": "native 会话", "cwd": "/tmp",
             "createdAt": 1, "updatedAt": 1}))
        (sd / "agents" / "main" / "wire.jsonl").write_text("{}\n")
        kimi_native_listing.invalidate()

    def send(self, sid: str, body: dict | None = None):
        return asyncio.run(api_sessions.send_prompt(sid, body or dict(BODY)))

    # ---- 1. 模拟占用 → 明确错误 + 零空壳 ----

    def test_live_lock_unreachable_returns_503_no_shell(self):
        """活跃锁被 native 持有 + 原生不可达 → 转发优先：代理路径明确
        503（替代旧 409 早拦），且绝不回落 SDK 空壳。"""
        self._write_lock(SID, os.getpid())  # 持锁进程必存活

        def boom(session_id, content, model="", permission_mode=""):
            raise kimi_native_proxy.NativeProxyError(
                None, detail="原生服务不可达")

        kimi_native_proxy.send_prompt = boom
        resp = self.send(SID)
        self.assertEqual(_http(resp), 503)
        self.assertEqual(_body(resp)["code"], 50301)
        # 绝不建空壳：SDK 注册表不建项、meta 不落档
        self.assertNotIn(SID, self.fake.sessions)
        self.assertFalse(session_meta.exists(SID))

    def test_native_archive_unreachable_returns_503_no_shell(self):
        """native 档案在场 + 原生不可达 → 代理路径明确 503（维持既有
        kimi-native-proxy-01 语义），同样零空壳（注册表/meta 不落档）。"""
        self._make_native_archive(SID)

        def boom(session_id, content, model="", permission_mode=""):
            raise kimi_native_proxy.NativeProxyError(
                None, detail="原生服务不可达")

        kimi_native_proxy.send_prompt = boom
        resp = self.send(SID)
        self.assertEqual(_http(resp), 503)
        self.assertEqual(_body(resp)["code"], 50301)
        self.assertNotIn(SID, self.fake.sessions)
        self.assertFalse(session_meta.exists(SID))

    def test_bare_uuid_normalized_then_locked(self):
        """裸 uuid 命中正典锁文件 → 归一后判持有 → 转发优先（不可达 503）。"""
        self._write_lock(SID, os.getpid())

        def boom(session_id, content, model="", permission_mode=""):
            raise kimi_native_proxy.NativeProxyError(
                None, detail="原生服务不可达")

        kimi_native_proxy.send_prompt = boom
        resp = self.send(SID.removeprefix("session_"))
        self.assertEqual(_http(resp), 503)
        self.assertEqual(_body(resp)["code"], 50301)
        self.assertNotIn(SID, self.fake.sessions)

    # ---- 2. 未占用 → 正常打开 ----

    def test_idle_session_opens_normally(self):
        resp = self.send("sid-plain")
        self.assertEqual(_http(resp), 200)
        self.assertEqual(resp["code"], 0)
        self.assertEqual(resp["data"]["status"], "running")
        self.assertEqual(len(self.fake.sessions["sid-plain"].sent), 1)

    def test_stale_lock_not_busy(self):
        """陈旧锁（持锁进程已死）→ 视为未占用，正常打开。"""
        dead = 2 ** 22 + 54321
        while True:
            try:
                os.kill(dead, 0)
                dead += 1
            except (ProcessLookupError, OverflowError):
                break
            except PermissionError:
                dead += 1
        self._write_lock(SID, dead)
        resp = self.send(SID)
        self.assertEqual(_http(resp), 200)
        self.assertEqual(resp["code"], 0)

    # ---- 3. 原生可达 → 代理语义不变（回归保护） ----

    def test_lock_with_native_reachable_proxies(self):
        """锁在场但原生服务在册 → 代理转发（原生持有=原生能续）。"""
        calls = []

        def fake_send(session_id, content, model="", permission_mode=""):
            calls.append(session_id)
            return 200, {"code": 0, "msg": "", "data": {
                "prompt_id": "msg_x", "status": "running"}}

        kimi_native_proxy.get_session = lambda sid: {"id": sid}
        kimi_native_proxy.send_prompt = fake_send
        self._write_lock(SID, os.getpid())
        resp = self.send(SID)
        self.assertEqual(_http(resp), 200)
        self.assertEqual(resp["code"], 0)
        self.assertEqual(resp["data"]["via"], "native_proxy")
        self.assertEqual(calls, [SID])
        self.assertNotIn(SID, self.fake.sessions)


if __name__ == "__main__":
    unittest.main()
