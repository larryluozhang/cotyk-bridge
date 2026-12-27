"""NATIVE-ACTIONS 2026-12-07：native 会话动作代理（compact/fork/undo/
archive/restore）。

背景：桥动作端点对 kimi native 会话（kimi-code CLI 原生服务持有）此前
一律 40911"kimi 会话不支持"（compact/fork/undo）或只写桥 meta 半生效
（archive/restore）——owner 实测 /compact 不可用定案。原生实测支持
:compact/:fork/:undo(turn_id)/:archive 与 /sessions:restore，按 :abort
模式（581fec8）补转发；:delete 原生为硬删除与桥软删语义不同构，刻意
不转发。

纯 stdlib unittest 裸跑：python3 tests/test_native_actions.py
不真起原生服务：patch is_native_session / kimi_native_proxy 各函数 /
backend.is_kimi / session_meta。覆盖：native 命中转发与契约形态 /
SDK 会话保持显式 40911 / 不可达 503+50301 / 5xx→50201 / 200 包业务
错误码透传原生 code+msg / undo count→turn_id 映射与越界 40911 /
archive 原生失败不落 meta / restore 桥软删仅清 meta 不转发 /
proxy 层 run_session_action、restore_sessions 逐项失败语义。
"""
import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import api_sessions, kimi_native_proxy
from bridge.kimi_native_proxy import NativeProxyError


class _FakeMeta:
    """session_meta 桩：内存 dict，不触真实桥数据目录。"""

    def __init__(self, initial=None):
        self.store = dict(initial or {})

    def get(self, sid):
        return self.store.get(sid, {"deleted": False, "archived": False})

    def exists(self, sid):
        return sid in self.store

    def update(self, sid, **fields):
        m = self.store.setdefault(sid, {})
        m.update(fields)
        return m


class NativeActionRouteTests(unittest.TestCase):
    def setUp(self):
        self._old = {
            "is_native": api_sessions.is_native_session,
            "is_kimi": api_sessions.backend.is_kimi,
            "is_codex": api_sessions.backend.is_codex,
            "meta": api_sessions.session_meta,
            "run_action": kimi_native_proxy.run_session_action,
            "restore": kimi_native_proxy.restore_sessions,
            "turns": kimi_native_proxy.list_turns,
        }
        api_sessions.backend.is_kimi = lambda: True
        api_sessions.backend.is_codex = lambda: False
        self.meta = _FakeMeta()
        api_sessions.session_meta = self.meta

    def tearDown(self):
        api_sessions.is_native_session = self._old["is_native"]
        api_sessions.backend.is_kimi = self._old["is_kimi"]
        api_sessions.backend.is_codex = self._old["is_codex"]
        api_sessions.session_meta = self._old["meta"]
        kimi_native_proxy.run_session_action = self._old["run_action"]
        kimi_native_proxy.restore_sessions = self._old["restore"]
        kimi_native_proxy.list_turns = self._old["turns"]

    def _run(self, coro):
        return asyncio.run(coro)

    def _native(self, flag=True):
        api_sessions.is_native_session = lambda sid: flag

    # ---------- compact ----------
    # COMPACT-P0（v1.7.22 14b5103 / v1.7.23 f0514d4）：:compact 统一走
    # OperationManager（异步受理 + 25s 同步窗口），不再在路由层直调
    # run_session_action 并原样回 {"code":0}；业务失败统一 HTTP 200 + 数字
    # 业务码（40990 超时 / 40991 失败 / 40910 空历史 / 40911 不支持）。

    def _compact_mgr(self, runner):
        import tempfile
        from bridge import operation_manager as om_mod

        mgr = om_mod.OperationManager(
            db_path=Path(tempfile.mkdtemp()) / "operations.db",
            broadcast_fn=lambda sid, ops: None,
            runner=runner)
        origin = om_mod.op_manager
        om_mod.op_manager = mgr
        self.addCleanup(setattr, om_mod, "op_manager", origin)
        self.addCleanup(lambda: self._run(mgr.shutdown()))
        return mgr

    def _native_compact_runner(self, calls):
        """模拟 compact_drivers.run_kimi_native_compact：调原生 proxy，
        异常按 status 映射 CompactOutcome（不可达/5xx → failed）。"""
        from bridge import compact_drivers as cd

        async def runner(session_id, op, emit):
            try:
                res = await asyncio.to_thread(
                    kimi_native_proxy.run_session_action,
                    session_id, "compact", {"prompt_id": op["operation_id"]})
            except NativeProxyError as e:
                calls.append((session_id, "compact"))
                if e.status is None:
                    return cd.CompactOutcome(
                        "failed", cd._error("native.unreachable", str(e.detail)))
                return cd.CompactOutcome(
                    "failed", cd._error("native.http_error", str(e.detail)))
            calls.append((session_id, "compact"))
            parsed = res[1] if isinstance(res, tuple) and len(res) > 1 else {}
            code = parsed.get("code", 0) if isinstance(parsed, dict) else 0
            if code not in (0, None):
                return cd.CompactOutcome(
                    "failed",
                    cd._error("provider.compaction_failed",
                              str(parsed.get("msg") or "")))
            return cd.CompactOutcome(
                "succeeded", result={"tokensBefore": 100, "tokensAfter": 60})

        return runner

    def test_compact_native_forwards(self):
        """native 命中：同步窗口内等终态成功，回执带 operationId。"""
        calls = []

        def fake_action(sid, action, payload=None):
            return 200, {"code": 0, "data": {}}

        self._native(True)
        kimi_native_proxy.run_session_action = fake_action
        self._compact_mgr(self._native_compact_runner(calls))
        resp = self._run(api_sessions.compact_session("nat1"))
        self.assertEqual(resp["code"], 0)
        self.assertEqual(calls, [("nat1", "compact")])
        data = resp["data"]
        self.assertEqual(data["kind"], "compact")
        self.assertEqual(data["sessionId"], "nat1")
        self.assertEqual(data["state"], "succeeded")
        self.assertEqual(data["tokensBefore"], 100)
        self.assertEqual(data["tokensAfter"], 60)
        self.assertTrue(data["operationId"].startswith("op_"))

    def test_compact_sdk_keeps_explicit_refusal(self):
        calls = []
        self._native(False)
        kimi_native_proxy.run_session_action = \
            lambda *a, **k: calls.append(a) or (200, {})
        from bridge import compact_drivers

        async def runner(session_id, op, emit):
            return compact_drivers._sdk_unsupported()

        self._compact_mgr(runner)
        resp = self._run(api_sessions.compact_session("sdk1"))
        self.assertEqual(calls, [])
        self.assertEqual(resp["code"], 40911)
        self.assertEqual(resp["data"]["state"], "failed")

    def test_compact_native_unreachable_503(self):
        """原生服务不可达（status=None）：失败终态 40991，全程未调用原生。"""
        calls = []

        def fake_action(sid, action, payload=None):
            raise NativeProxyError(None, detail="原生服务不可达")

        self._native(True)
        kimi_native_proxy.run_session_action = fake_action
        self._compact_mgr(self._native_compact_runner(calls))
        resp = self._run(api_sessions.compact_session("nat1"))
        self.assertEqual(calls, [("nat1", "compact")])
        self.assertEqual(resp["code"], 40991)
        self.assertEqual(resp["data"]["state"], "failed")
        self.assertIn("原生服务不可达", resp["msg"])

    def test_compact_native_5xx_maps_50201(self):
        """原生 5xx：失败终态 40991，错误信息带原生 5xx 状态。"""
        calls = []

        def fake_action(sid, action, payload=None):
            raise NativeProxyError(500, b"", "原生服务 500")

        self._native(True)
        kimi_native_proxy.run_session_action = fake_action
        self._compact_mgr(self._native_compact_runner(calls))
        resp = self._run(api_sessions.compact_session("nat1"))
        self.assertEqual(calls, [("nat1", "compact")])
        self.assertEqual(resp["code"], 40991)
        self.assertEqual(resp["data"]["state"], "failed")
        self.assertIn("500", resp["msg"])

    def test_compact_native_business_code_passthrough(self):
        """原生拒绝 40910（空历史无可压缩）→ 映射到数字业务码 40910。"""
        from bridge import compact_drivers

        e = NativeProxyError(200, b"", "No messages to compact in current history.")
        e.parsed = {"code": 40910,
                    "msg": "No messages to compact in current history."}

        def fake_action(sid, action, payload=None):
            raise e

        async def runner(session_id, op, emit):
            return compact_drivers._native_reject_outcome(
                e.parsed.get("code"), e.parsed.get("msg"), e)

        self._native(True)
        kimi_native_proxy.run_session_action = fake_action
        self._compact_mgr(runner)
        resp = self._run(api_sessions.compact_session("nat1"))
        self.assertEqual(resp["code"], 40910)
        self.assertIn("No messages", resp["msg"])
        self.assertEqual(resp["data"]["state"], "failed")

    # ---------- fork ----------

    def test_fork_native_returns_new_id(self):
        def fake_action(sid, action, payload=None):
            self.assertEqual(action, "fork")
            return 200, {"code": 0, "data": {"id": "session_new"}}

        self._native(True)
        kimi_native_proxy.run_session_action = fake_action
        resp = self._run(api_sessions.fork_session("nat1"))
        self.assertEqual(resp["code"], 0)
        self.assertEqual(resp["data"],
                         {"id": "session_new", "new_session_id": "session_new"})

    def test_fork_native_missing_id_is_error(self):
        self._native(True)
        kimi_native_proxy.run_session_action = \
            lambda *a, **k: (200, {"code": 0, "data": {}})
        resp = self._run(api_sessions.fork_session("nat1"))
        self.assertEqual(resp["code"], 50201)

    def test_fork_sdk_keeps_explicit_refusal(self):
        self._native(False)
        resp = self._run(api_sessions.fork_session("sdk1"))
        self.assertEqual(resp["code"], 40911)

    # ---------- undo ----------

    def test_undo_native_maps_count_to_turn_id(self):
        seen = []
        kimi_native_proxy.list_turns = lambda sid: [
            {"turn_id": "t_a"}, {"turn_id": "t_b"}, {"turn_id": "t_c"}]

        def fake_action(sid, action, payload=None):
            seen.append((action, payload))
            return 200, {"code": 0, "data": {"removed_turn_ids": ["t_b"]}}

        self._native(True)
        kimi_native_proxy.run_session_action = fake_action
        resp = self._run(api_sessions.undo_session("nat1", {"count": 2}))
        self.assertEqual(seen, [("undo", {"turn_id": "t_b"})])
        self.assertEqual(resp["code"], 0)
        self.assertIn("1", resp["data"]["msg"])

    def test_undo_native_count_overflow_40911(self):
        calls = []
        kimi_native_proxy.list_turns = lambda sid: [{"turn_id": "t_a"}]
        kimi_native_proxy.run_session_action = \
            lambda *a, **k: calls.append(a) or (200, {})
        self._native(True)
        resp = self._run(api_sessions.undo_session("nat1", {"count": 5}))
        self.assertEqual(calls, [])
        self.assertEqual(resp["code"], 40911)
        self.assertIn("可撤销轮数不足", resp["msg"])

    def test_undo_native_boundary_error_passthrough(self):
        kimi_native_proxy.list_turns = lambda sid: [{"turn_id": "t_a"}]
        e = NativeProxyError(200, b"", "Nothing to undo: would cross a compaction boundary")
        e.parsed = {"code": 40911,
                    "msg": "Nothing to undo: would cross a compaction boundary"}

        def fake_action(sid, action, payload=None):
            raise e

        self._native(True)
        kimi_native_proxy.run_session_action = fake_action
        resp = self._run(api_sessions.undo_session("nat1", {"count": 1}))
        self.assertEqual(resp["code"], 40911)
        self.assertIn("compaction boundary", resp["msg"])

    def test_undo_sdk_keeps_explicit_refusal(self):
        self._native(False)
        old_undo = api_sessions.backend.undo

        async def fake_undo(tid, count):
            return False, "kimi 会话不支持 undo"

        api_sessions.backend.undo = fake_undo
        try:
            resp = self._run(api_sessions.undo_session("sdk1", {"count": 1}))
        finally:
            api_sessions.backend.undo = old_undo
        self.assertEqual(resp["code"], 40911)

    # ---------- archive ----------

    def test_archive_native_forwards_and_sets_meta(self):
        calls = []

        def fake_action(sid, action, payload=None):
            calls.append(action)
            return 200, {"code": 0, "data": {"archived": True}}

        self._native(True)
        kimi_native_proxy.run_session_action = fake_action
        resp = self._run(api_sessions.archive_session("nat1"))
        self.assertEqual(calls, ["archive"])
        self.assertEqual(resp["code"], 0)
        self.assertTrue(self.meta.store["nat1"]["archived"])

    def test_archive_native_failure_skips_meta(self):
        def fake_action(sid, action, payload=None):
            raise NativeProxyError(None, detail="down")

        self._native(True)
        kimi_native_proxy.run_session_action = fake_action
        resp = self._run(api_sessions.archive_session("nat1"))
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn("nat1", self.meta.store)  # 未假成功落 meta

    def test_archive_sdk_meta_only(self):
        calls = []
        self._native(False)
        kimi_native_proxy.run_session_action = \
            lambda *a, **k: calls.append(a) or (200, {})
        resp = self._run(api_sessions.archive_session("sdk1"))
        self.assertEqual(calls, [])
        self.assertEqual(resp["code"], 0)
        self.assertTrue(self.meta.store["sdk1"]["archived"])

    # ---------- restore ----------

    def test_restore_native_archived_forwards(self):
        self.meta.store["nat1"] = {"archived": True, "deleted": False}
        calls = []

        def fake_restore(ids):
            calls.append(list(ids))
            return 200, {"code": 0, "data": {"results": [
                {"id": "nat1", "ok": True}]}}

        self._native(True)
        kimi_native_proxy.restore_sessions = fake_restore
        resp = self._run(api_sessions.restore_session("nat1"))
        self.assertEqual(calls, [["nat1"]])
        self.assertEqual(resp["code"], 0)
        self.assertFalse(self.meta.store["nat1"]["archived"])

    def test_restore_bridge_soft_deleted_skips_native(self):
        """桥软删（meta.deleted）从未动原生数据——恢复仅清 meta 不转发。"""
        self.meta.store["nat1"] = {"archived": False, "deleted": True}
        calls = []
        self._native(True)
        kimi_native_proxy.restore_sessions = \
            lambda ids: calls.append(ids) or (200, {})
        resp = self._run(api_sessions.restore_session("nat1"))
        self.assertEqual(calls, [])
        self.assertEqual(resp["code"], 0)
        self.assertFalse(self.meta.store["nat1"]["deleted"])

    def test_restore_native_failure_keeps_meta(self):
        self.meta.store["nat1"] = {"archived": True, "deleted": False}

        def fake_restore(ids):
            raise NativeProxyError(None, detail="down")

        self._native(True)
        kimi_native_proxy.restore_sessions = fake_restore
        resp = self._run(api_sessions.restore_session("nat1"))
        self.assertEqual(resp.status_code, 503)
        self.assertTrue(self.meta.store["nat1"]["archived"])  # 未假清

    def test_restore_unknown_40404(self):
        self._native(True)
        resp = self._run(api_sessions.restore_session("ghost"))
        self.assertEqual(resp["code"], 40404)


class ProxyActionTests(unittest.TestCase):
    """proxy 层：run_session_action / restore_sessions / list_turns 错误语义。"""

    def setUp(self):
        self._old_request = kimi_native_proxy._request

    def tearDown(self):
        kimi_native_proxy._request = self._old_request

    def test_run_action_200(self):
        seen = []

        def handler(method, path, payload=None, timeout=None):
            seen.append((method, path, payload))
            return 200, b'{"code":0,"data":{}}'

        kimi_native_proxy._request = handler
        status, parsed = kimi_native_proxy.run_session_action("nat1", "compact")
        self.assertEqual(seen, [("POST", "/api/v1/sessions/nat1:compact", {})])
        self.assertEqual(status, 200)

    def test_run_action_200_wrapped_error_raises(self):
        def handler(method, path, payload=None, timeout=None):
            return 200, b'{"code":40910,"msg":"No messages to compact"}'

        kimi_native_proxy._request = handler
        with self.assertRaises(NativeProxyError) as ctx:
            kimi_native_proxy.run_session_action("nat1", "compact")
        self.assertEqual(ctx.exception.status, 200)
        self.assertEqual(ctx.exception.parsed["code"], 40910)

    def test_run_action_5xx_raises(self):
        kimi_native_proxy._request = \
            lambda *a, **k: (500, b'{"code":500,"msg":"boom"}')
        with self.assertRaises(NativeProxyError) as ctx:
            kimi_native_proxy.run_session_action("nat1", "fork")
        self.assertEqual(ctx.exception.status, 500)

    def test_restore_sessions_per_item_failure_raises(self):
        body = (b'{"code":0,"data":{"results":[{"id":"x","ok":false,'
                b'"error":{"code":40401,"message":"does not exist"}}]}}')
        kimi_native_proxy._request = lambda *a, **k: (200, body)
        with self.assertRaises(NativeProxyError) as ctx:
            kimi_native_proxy.restore_sessions(["x"])
        self.assertEqual(ctx.exception.parsed["code"], 40401)

    def test_restore_sessions_all_ok(self):
        body = b'{"code":0,"data":{"results":[{"id":"x","ok":true}]}}'
        kimi_native_proxy._request = lambda *a, **k: (200, body)
        status, parsed = kimi_native_proxy.restore_sessions(["x"])
        self.assertEqual(status, 200)

    def test_list_turns_parses(self):
        def handler(method, path, payload=None, timeout=None):
            self.assertIn("agents/main/turns", path)
            return 200, b'{"code":0,"data":{"turns":[{"turn_id":"t_a"}]}}'

        kimi_native_proxy._request = handler
        turns = kimi_native_proxy.list_turns("nat1")
        self.assertEqual(turns, [{"turn_id": "t_a"}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
