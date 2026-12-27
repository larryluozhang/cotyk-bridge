"""NATIVE-FIRST-CREATE（v1.7.12）：用户手动新建 kimi 会话优先走原生 :58627。

覆盖：
1. 原生可达 → 返回 session_<uuid>，meta.origin=bridge_native，对外 origin=native；
   后续 POST /prompts / undo / compact 走原生代理，不触 SDK _SdkHandle.ensure；
2. metadata.dispatch_id 或 worktree=true → 不调用原生 create_session，仍建 SDK 会话；
3. env KIMI_NATIVE_FIRST_CREATE=0 → 全部走 SDK 原路径（env 优先于 config.json）；
4. 连接未建立（request_sent=False）→ 安全回落 SDK（origin=bridge_owned）；
5. 5xx/超时且对账查无建档 → 不回落 SDK（防双 ID）；对账查到已建档 → 采用原生 ID；
   对账查询失败 → 503/502，不回落 SDK；
6. 原生 4xx → 透传错误，不回落 SDK；
7. GET /sessions 列表去重、合并原生状态且保留桥 meta；bridge_native 的 undo/compact
   走原生代理；
8. 存量 bridge_owned SDK 会话仍判 origin=bridge，不路由到原生。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from bridge import (api_sessions, backend, kimi_native_listing,
                    kimi_native_proxy, kimi_sdk_backend, kimi_sdk_config,
                    runtime_config, session_meta)
from bridge.kimi_native_proxy import NativeProxyError


class _FakeRegistry:
    def __init__(self):
        self.sessions: dict = {}

    def busy(self, sid: str) -> bool:
        sess = self.sessions.get(sid)
        return bool(getattr(sess, "busy", False))

    def pending_interaction(self, sid: str) -> str:
        return "none"

    def get(self, sid: str):
        return self.sessions.get(sid)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class NativeFirstCreateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._old_meta_dir = session_meta.SESSIONS_META_DIR
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self._old_scan_root = kimi_native_listing._root
        self._old_declared = kimi_sdk_config.kimi_declared_model_keys
        kimi_sdk_config.kimi_declared_model_keys = (
            lambda: ["kimi-code/k3", "kimi-k2"])
        self._old_env = {
            k: os.environ.get(k)
            for k in ("KIMI_NATIVE_FIRST_CREATE", "KIMI_NATIVE_BASE_URL")
        }
        os.environ.pop("KIMI_NATIVE_FIRST_CREATE", None)
        os.environ.pop("KIMI_NATIVE_BASE_URL", None)

        session_meta.SESSIONS_META_DIR = root / "sessions_meta"
        session_meta.SESSIONS_META_DIR.mkdir(parents=True, exist_ok=True)
        backend.BACKEND = "kimi"
        self.fake_reg = _FakeRegistry()
        api_sessions._registry = lambda: self.fake_reg
        kimi_native_listing._root = lambda: root / "kimi-code"
        kimi_native_listing.invalidate()
        kimi_native_proxy.invalidate()
        runtime_config.reset()

        # 默认桩：不触真实 ~/.kimi-code 与真实模型池
        self._old = {
            "create": kimi_native_proxy.create_session,
            "list_sessions": kimi_native_proxy.list_sessions,
            "send_prompt": kimi_native_proxy.send_prompt,
            "get_session": kimi_native_proxy.get_session,
            "states": kimi_native_proxy.list_session_states,
            "turns": kimi_native_proxy.list_turns,
            "run_action": kimi_native_proxy.run_session_action,
            "ensure": kimi_sdk_backend._SdkHandle.ensure,
        }
        from bridge import kimi_native_lock, model_pool_cache
        self._knl = kimi_native_lock
        self._mp = model_pool_cache
        self._old_holder = kimi_native_lock.native_holder
        self._old_check_model = model_pool_cache.check_model_allowed
        kimi_native_lock.native_holder = lambda sid: None
        model_pool_cache.check_model_allowed = lambda model: (True, "")

        self.native_calls: list[dict] = []
        self.native_resp: dict | Exception = {
            "id": "session_11111111-2222-3333-4444-555555555555",
            "workspace_id": "wd_tmp_abcdef123456",
            "workspace_root": str(root / "proj"),
            "title": "",
            "created_at": _iso_now(),
            "updated_at": _iso_now(),
            "activity": "idle",
            "pending_interaction": "none",
        }
        (root / "proj").mkdir()
        self.cwd = str(root / "proj")

        def fake_create(**kwargs):
            self.native_calls.append(kwargs)
            if isinstance(self.native_resp, Exception):
                raise self.native_resp
            return dict(self.native_resp)

        kimi_native_proxy.create_session = fake_create
        kimi_native_proxy.list_sessions = lambda **kw: []
        kimi_native_proxy.get_session = lambda sid: None
        kimi_native_proxy.list_session_states = lambda: {}

        self.ensure_calls: list[str] = []

        async def fake_ensure(self_handle, session_id, cwd, model, permission_mode):
            self.ensure_calls.append(session_id)

        kimi_sdk_backend._SdkHandle.ensure = fake_ensure

        self.app = FastAPI()
        self.app.include_router(api_sessions.router)
        self.client = TestClient(self.app)

    def tearDown(self):
        kimi_native_proxy.create_session = self._old["create"]
        kimi_native_proxy.list_sessions = self._old["list_sessions"]
        kimi_native_proxy.send_prompt = self._old["send_prompt"]
        kimi_native_proxy.get_session = self._old["get_session"]
        kimi_native_proxy.list_session_states = self._old["states"]
        kimi_native_proxy.list_turns = self._old["turns"]
        kimi_native_proxy.run_session_action = self._old["run_action"]
        self._knl.native_holder = self._old_holder
        self._mp.check_model_allowed = self._old_check_model
        kimi_sdk_backend._SdkHandle.ensure = self._old["ensure"]
        session_meta.SESSIONS_META_DIR = self._old_meta_dir
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry
        kimi_native_listing._root = self._old_scan_root
        kimi_native_listing.invalidate()
        kimi_native_proxy.invalidate()
        kimi_sdk_config.kimi_declared_model_keys = self._old_declared
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _post_session(self, metadata: dict | None = None, **extra):
        md = {"cwd": self.cwd, "title": "手建会话", "permission_mode": "manual"}
        md.update(metadata or {})
        body = {"metadata": md, **extra}
        return self.client.post("/api/v1/sessions", json=body)

    # 1. 原生可达 → bridge_native + 对外 native + prompt 走原生代理
    def test_manual_create_uses_native_and_routes_prompt(self):
        resp = self._post_session()
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()["data"]
        sid = data["id"]
        self.assertTrue(sid.startswith("session_"))
        self.assertEqual(len(self.native_calls), 1)
        self.assertEqual(self.native_calls[0]["workspace_root"], self.cwd)
        self.assertEqual(self.native_calls[0]["title"], "手建会话")
        self.assertEqual(self.native_calls[0]["permission_mode"], "manual")
        self.assertNotIn("workspace_id", self.native_calls[0])

        meta = session_meta.get(sid)
        self.assertEqual(meta["origin"], "bridge_native")
        self.assertEqual(meta["native_id"], sid)
        self.assertEqual(meta["native_workspace_id"], "wd_tmp_abcdef123456")
        self.assertEqual(meta["backend"], "kimi")
        self.assertEqual(api_sessions._origin_of(meta, sid), "native")
        self.assertTrue(api_sessions.is_native_session(sid))

        # 对外列表 origin 归一为 "native"
        items = self.client.get("/api/v1/sessions").json()["data"]["items"]
        row = next(i for i in items if i["id"] == sid)
        self.assertEqual(row["origin"], "native")

        # 后续 prompt 走原生代理，绝不触 SDK ensure
        sent = []

        def fake_send(session_id, content, model="", permission_mode=""):
            sent.append((session_id, content, model, permission_mode))
            return 200, {"code": 0, "data": {"prompt_id": "p1", "status": "running"}}

        kimi_native_proxy.send_prompt = fake_send
        pr = self.client.post(f"/api/v1/sessions/{sid}/prompts", json={
            "content": [{"type": "text", "text": "hello"}],
            "model": "kimi-code/k3",
        })
        self.assertEqual(pr.status_code, 200, pr.text)
        self.assertEqual(pr.json()["data"]["via"], "native_proxy")
        self.assertEqual(sent[0][0], sid)
        self.assertEqual(sent[0][2], "kimi-code/k3")
        self.assertEqual(self.ensure_calls, [])
        self.assertNotIn(sid, self.fake_reg.sessions)

        # 原生服务随后不可达：bridge_native 仍走原生代理报 503，绝不跌回 SDK
        def down_send(session_id, content, model="", permission_mode=""):
            raise NativeProxyError(None, detail="connection refused",
                                   request_sent=False)

        kimi_native_proxy.send_prompt = down_send
        pr2 = self.client.post(f"/api/v1/sessions/{sid}/prompts", json={
            "content": [{"type": "text", "text": "again"}],
        })
        self.assertEqual(pr2.status_code, 503)
        self.assertEqual(pr2.json()["code"], 50301)
        self.assertEqual(self.ensure_calls, [])

    def test_unknown_model_on_create_returns_400_without_native_call(self):
        resp = self._post_session(model="unwalled/auto:cc-main")
        self.assertEqual(resp.status_code, 400, resp.text)
        body = resp.json()
        self.assertEqual(body["code"], 40012)
        self.assertEqual(body["data"]["status"], "model_not_on_host")
        self.assertIn("unwalled/auto:cc-main", body["msg"])
        self.assertEqual(self.native_calls, [])

    # 2. 派工 / worktree → 保持 SDK
    def test_dispatch_and_worktree_stay_sdk(self):
        r1 = self._post_session({"dispatch_id": "TASK-12345678"})
        d1 = r1.json()["data"]
        self.assertFalse(d1["id"].startswith("session_"))
        self.assertEqual(session_meta.get(d1["id"])["origin"], "bridge_owned")
        self.assertEqual(session_meta.get(d1["id"])["dispatch_id"], "TASK-12345678")

        # worktree 走原逻辑（打桩 worktree.create 避免真建 git 工作树）
        from bridge import worktree
        old_create = worktree.create
        worktree.create = lambda sid, cwd: {"path": cwd}
        try:
            r2 = self._post_session({"worktree": True})
        finally:
            worktree.create = old_create
        d2 = r2.json()["data"]
        self.assertFalse(d2["id"].startswith("session_"))
        self.assertEqual(session_meta.get(d2["id"])["origin"], "bridge_owned")
        self.assertEqual(self.native_calls, [])

    # 3. 开关关闭（env 优先）→ 全走 SDK
    def test_env_kill_switch_disables_native_first(self):
        runtime_config.patch({"kimi_native_first_create": True})
        os.environ["KIMI_NATIVE_FIRST_CREATE"] = "0"
        self.assertFalse(runtime_config.kimi_native_first_create())
        resp = self._post_session()
        d = resp.json()["data"]
        self.assertFalse(d["id"].startswith("session_"))
        self.assertEqual(session_meta.get(d["id"])["origin"], "bridge_owned")
        self.assertEqual(self.native_calls, [])

    # 4. 连接未建立（未发出请求）→ 回落 SDK
    def test_connect_refused_falls_back_to_sdk(self):
        self.native_resp = NativeProxyError(
            None, detail="原生服务不可达: [Errno 61] Connection refused",
            request_sent=False)
        resp = self._post_session()
        self.assertEqual(resp.status_code, 200, resp.text)
        d = resp.json()["data"]
        self.assertFalse(d["id"].startswith("session_"))
        self.assertEqual(session_meta.get(d["id"])["origin"], "bridge_owned")
        self.assertEqual(len(self.native_calls), 1)

    def test_request_timeout_marks_request_sent(self):
        # 直接验证 _request 对超时与连接拒绝的分类
        import socket
        import urllib.error
        with unittest.mock.patch("urllib.request.urlopen",
                                 side_effect=urllib.error.URLError(socket.timeout("timed out"))):
            with self.assertRaises(NativeProxyError) as ctx:
                kimi_native_proxy._request("POST", "/api/v1/sessions", {})
            self.assertIsNone(ctx.exception.status)
            self.assertTrue(ctx.exception.request_sent)

        import errno
        with unittest.mock.patch(
                "urllib.request.urlopen",
                side_effect=urllib.error.URLError(OSError(errno.ECONNREFUSED, "refused"))):
            with self.assertRaises(NativeProxyError) as ctx2:
                kimi_native_proxy._request("POST", "/api/v1/sessions", {})
            self.assertFalse(ctx2.exception.request_sent)

    # 5a. 5xx / 读取超时且对账查无建档 → 不回落 SDK（防双 ID）
    def test_5xx_unconfirmed_does_not_fallback_sdk(self):
        self.native_resp = NativeProxyError(500, b"boom", "原生服务 500")
        kimi_native_proxy.list_sessions = lambda **kw: []
        resp = self._post_session()
        self.assertEqual(resp.status_code, 500, resp.text)
        self.assertEqual(resp.json()["code"], 50201)
        # 桥侧未新建任何 SDK meta，未调用 SDK ensure
        self.assertEqual(list(session_meta.SESSIONS_META_DIR.glob("*.json")), [])
        self.assertEqual(self.ensure_calls, [])

    def test_read_timeout_unconfirmed_returns_503_without_sdk_shell(self):
        self.native_resp = NativeProxyError(
            None, detail="read timed out", request_sent=True)
        kimi_native_proxy.list_sessions = lambda **kw: []
        resp = self._post_session()
        self.assertEqual(resp.status_code, 503, resp.text)
        self.assertEqual(resp.json()["code"], 50302)
        self.assertEqual(list(session_meta.SESSIONS_META_DIR.glob("*.json")), [])

    def test_reconcile_lookup_failure_returns_error_no_dual_id(self):
        self.native_resp = NativeProxyError(502, b"bad gateway", "网关 502")

        def fail_list(**kw):
            raise NativeProxyError(None, detail="native down", request_sent=False)

        kimi_native_proxy.list_sessions = fail_list
        resp = self._post_session()
        self.assertEqual(resp.status_code, 502, resp.text)
        self.assertIn(resp.json()["code"], (50201, 50302))
        self.assertEqual(list(session_meta.SESSIONS_META_DIR.glob("*.json")), [])

    # 5b. 5xx 后对账查到已建档 → 直接采用原生 ID
    def test_5xx_reconciles_existing_native_session(self):
        sid = "session_99999999-8888-7777-6666-555555555555"
        self.native_resp = NativeProxyError(504, b"gateway timeout", "网关超时")
        kimi_native_proxy.list_sessions = lambda **kw: [{
            "id": sid,
            "workspace_id": "wd_tmp_abcdef123456",
            "workspace_root": self.cwd,
            "title": "手建会话",
            "created_at": _iso_now(),
        }]
        resp = self._post_session()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["data"]["id"], sid)
        self.assertEqual(session_meta.get(sid)["origin"], "bridge_native")
        self.assertEqual(len(list(session_meta.SESSIONS_META_DIR.glob("*.json"))), 1)

    def test_read_timeout_reconciles_existing_native_session(self):
        sid = "session_77777777-6666-5555-4444-333333333333"
        self.native_resp = NativeProxyError(
            None, detail="read timed out", request_sent=True)
        kimi_native_proxy.list_sessions = lambda **kw: [{
            "id": sid,
            "workspace_id": "wd_tmp_abcdef123456",
            "workspace_root": self.cwd,
            "title": "手建会话",
            "created_at": _iso_now(),
        }]
        resp = self._post_session()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["data"]["id"], sid)
        self.assertEqual(session_meta.get(sid)["origin"], "bridge_native")
        self.assertEqual(len(list(session_meta.SESSIONS_META_DIR.glob("*.json"))), 1)

    # 6. 原生 4xx → 返回明确错误，不回落 SDK
    def test_4xx_returns_error_without_sdk_fallback(self):
        err = NativeProxyError(400, b'{"code":40409,"msg":"path not found"}',
                               "path not found")
        err.parsed = {"code": 40409, "msg": "path not found"}
        self.native_resp = err
        resp = self._post_session()
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["code"], 40409)
        self.assertIn("path not found", resp.json()["msg"])
        self.assertEqual(list(session_meta.SESSIONS_META_DIR.glob("*.json")), [])

    # 7. 列表去重、合并原生状态；undo / compact 对 bridge_native 走原生代理
    def test_list_dedup_and_native_state_merge(self):
        resp = self._post_session()
        sid = resp.json()["data"]["id"]
        kimi_native_proxy.list_session_states = lambda: {
            sid: {"activity": "turn", "pending_interaction": "approval",
                  "last_turn_outcome": "completed"}
        }
        # 即使 kimi_native_listing.scan() 同 ID 命中，也不得重复列出
        old_scan = kimi_native_listing.scan
        kimi_native_listing.scan = lambda: [{
            "id": sid, "title": "原生标题", "cwd": self.cwd, "archived": False,
            "last_prompt": "hi", "created_at": time.time(),
            "updated_at": time.time() + 5, "dir_mtime": time.time(),
        }]
        try:
            items = self.client.get("/api/v1/sessions").json()["data"]["items"]
        finally:
            kimi_native_listing.scan = old_scan
        matched = [i for i in items if i["id"] == sid]
        self.assertEqual(len(matched), 1)
        row = matched[0]
        self.assertEqual(row["origin"], "native")
        self.assertEqual(row["title"], "手建会话")
        self.assertTrue(row["busy"])
        self.assertEqual(row["pending_interaction"], "approval")
        self.assertEqual(row["last_turn_outcome"], "completed")
        self.assertEqual(row["last_prompt"], "hi")

    def test_soft_deleted_native_session_hidden_from_list(self):
        """软删除必须对 native 并集分支同样生效（2026-12-28 会话漂移事故）。

        `:delete` 只落桥 meta.deleted，原生档案里的 wire/state 仍在；此前
        并集分支只判 archived，已删会话照常整店端出，客户端会把它当成
        有效会话继续发消息（手机端表现为"新建的对话跑进了别的会话"）。"""
        sid = self._post_session().json()["data"]["id"]
        # 模拟原生档案仍在（该会话确实会出现在 scan 里）
        old_scan = kimi_native_listing.scan
        kimi_native_listing.scan = lambda: [{
            "id": sid, "title": "原生标题", "cwd": self.cwd, "archived": False,
            "last_prompt": "hi", "created_at": time.time(),
            "updated_at": time.time() + 5, "dir_mtime": time.time(),
        }]
        try:
            before = self.client.get("/api/v1/sessions").json()["data"]["items"]
            self.assertIn(sid, [i["id"] for i in before])

            d = self.client.post(f"/api/v1/sessions/{sid}:delete")
            self.assertEqual(d.status_code, 200, d.text)

            after = self.client.get("/api/v1/sessions").json()["data"]["items"]
            self.assertNotIn(sid, [i["id"] for i in after])
            deleted_only = self.client.get(
                "/api/v1/sessions?deleted_only=true").json()["data"]["items"]
            self.assertIn(sid, [i["id"] for i in deleted_only])
        finally:
            kimi_native_listing.scan = old_scan

    def test_native_union_row_carries_meta_workspace(self):
        """并集分支的 workspace_id 取 meta，而不是恒空（下拉框/分组依赖它）。"""
        sid = self._post_session().json()["data"]["id"]
        session_meta.update(sid, workspace_id="ws-under-test")
        # 让该会话只出现在 native scan 侧（meta 分支列不到它）
        old_scan = kimi_native_listing.scan
        kimi_native_listing.scan = lambda: [{
            "id": sid, "title": "", "cwd": self.cwd, "archived": False,
            "last_prompt": "", "created_at": time.time(),
            "updated_at": time.time(), "dir_mtime": time.time(),
        }]
        old_all = session_meta.list_all
        session_meta.list_all = lambda: []
        try:
            items = self.client.get("/api/v1/sessions").json()["data"]["items"]
        finally:
            kimi_native_listing.scan = old_scan
            session_meta.list_all = old_all
        row = [i for i in items if i["id"] == sid][0]
        self.assertEqual(row["workspace_id"], "ws-under-test")

    def test_undo_and_compact_route_to_native_for_bridge_native(self):
        sid = self._post_session().json()["data"]["id"]
        actions = []
        kimi_native_proxy.list_turns = lambda s: [{"turn_id": "t_1"}]
        kimi_native_proxy.run_session_action = \
            lambda s, action, payload=None: (
                actions.append((s, action, payload)) or (200, {"code": 0, "data": {"removed_turn_ids": ["t_1"]}}))

        u = self.client.post(f"/api/v1/sessions/{sid}:undo", json={"count": 1})
        self.assertEqual(u.status_code, 200, u.text)
        # COMPACT-P0（v1.7.22 14b5103 / v1.7.23 f0514d4）：native compact 走
        # OperationManager + 真实终态观察器（WS/wire）；这里用假 runner 模拟
        # run_kimi_native_compact——原样调用 proxy 并回执 native prompt_id。
        from bridge import compact_drivers, operation_manager as om_mod

        async def fake_runner(session_id, op, emit):
            actions.append((session_id, "compact", str(op["operation_id"])))
            return compact_drivers.CompactOutcome(
                "succeeded", result={"tokensBefore": 100, "tokensAfter": 60})

        mgr = om_mod.OperationManager(
            db_path=Path(self._tmp.name) / "operations.db",
            broadcast_fn=lambda s, ops: None,
            runner=fake_runner)
        origin = om_mod.op_manager
        om_mod.op_manager = mgr
        try:
            c = self.client.post(f"/api/v1/sessions/{sid}:compact")
            self.assertEqual(c.status_code, 200, c.text)
            self.assertEqual(c.json()["code"], 0)
            self.assertEqual(c.json()["data"]["state"], "succeeded")
        finally:
            om_mod.op_manager = origin
        self.assertEqual(actions[0], (sid, "undo", {"turn_id": "t_1"}))
        self.assertEqual(actions[1][0], sid)
        self.assertEqual(actions[1][1], "compact")
        self.assertTrue(actions[1][2].startswith("op_"))  # op_id 作为 prompt_id 回执
        self.assertEqual(self.ensure_calls, [])

    # 8. 存量 bridge_owned SDK 会话仍判 bridge，不进原生
    def test_legacy_bridge_owned_sdk_session_stays_bridge(self):
        sdk_sid = "12345678-1234-1234-1234-1234567890ab"
        session_meta.update(sdk_sid, origin="bridge_owned", cwd=self.cwd,
                            backend="kimi", title="存量 SDK")
        m = session_meta.get(sdk_sid)
        self.assertEqual(api_sessions._origin_of(m, sdk_sid), "bridge")
        self.assertFalse(api_sessions.is_native_session(sdk_sid))
        self.assertIsNone(asyncio.run(
            api_sessions._route_native_prompt(
                sdk_sid, [{"type": "text", "text": "hi"}], {})))
        items = self.client.get("/api/v1/sessions").json()["data"]["items"]
        row = next(i for i in items if i["id"] == sdk_sid)
        self.assertEqual(row["origin"], "bridge")

    def test_sdk_shell_guard_blocks_bridge_native(self):
        sid = "session_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        session_meta.update(sid, origin="bridge_native", backend="kimi")
        # 恢复真实 _SdkHandle.ensure 的空壳防御逻辑（在 SDK import 之前即抛）
        kimi_sdk_backend._SdkHandle.ensure = self._old["ensure"]
        old_holder = self._knl.native_holder
        self._knl.native_holder = lambda s: None
        try:
            with self.assertRaises(kimi_sdk_backend.NativeSessionBusyError):
                asyncio.run(kimi_sdk_backend._SdkHandle().ensure(
                    sid, self.cwd, "", "manual"))
        finally:
            self._knl.native_holder = old_holder


if __name__ == "__main__":
    unittest.main(verbosity=2)
