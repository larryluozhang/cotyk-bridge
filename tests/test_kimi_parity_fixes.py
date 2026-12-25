"""FIX-20261121-5/6/7/8：kimi 三后端 parity 小缺口回归测试。

纯 stdlib unittest 裸跑：python3 tests/test_kimi_parity_fixes.py
覆盖：queue_state 形状（空/有队列/active）/ _search_kimi 标题+消息档内容
/ fork、compact 显式拒绝信封 / workspaces meta cwd 兜底聚合。
不启真桥、不启 ACP；meta 目录与消息档指向临时目录。
"""
import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge.kimi_backend import KimiSession
from bridge import api_sessions, backend, session_meta, wire_canonical
from bridge import kimi_sdk_backend


class FakeHub:
    async def broadcast_ops(self, session_id, ops):
        pass

    async def work_changed(self, session_id, busy):
        pass


def _make_session(queue=None, active=None, busy=False):
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    sess = KimiSession.__new__(KimiSession)  # 跳过 hub 单例/_wire_permission
    sess.session_id = "s1"
    sess.provider = type("P", (), {"proc": None})()
    sess.hub = FakeHub()
    sess.busy = busy
    sess.queue = queue if queue is not None else []
    sess.active = active
    sess._lock = asyncio.Lock()
    return sess


class QueueStateTest(unittest.TestCase):
    def test_empty(self):
        st = _make_session().queue_state()
        self.assertEqual(st, {"queued": [], "active": None})

    def test_queued_shape(self):
        q = [{"prompt_id": "p1", "content": [{"type": "text", "text": "hi"}],
              "created_at": "2026-11-21T10:00:00+08:00"}]
        st = _make_session(queue=q).queue_state()
        self.assertEqual(st["queued"][0]["prompt_id"], "p1")
        self.assertEqual(st["queued"][0]["created_at"],
                         "2026-11-21T10:00:00+08:00")
        self.assertIn("content", st["queued"][0])

    def test_active_passthrough(self):
        st = _make_session(active={"content": []}).queue_state()
        self.assertEqual(st["active"], {"content": []})

    def test_send_enqueues_created_at(self):
        """send 入队后 queue_state 必须能读出 created_at（此前缺键）。"""
        sess = _make_session(busy=True)

        async def scenario():
            sess._lock = asyncio.Lock()  # py3.9 Lock 绑定创建时的 loop

            async def fake_run(content):
                pass
            sess._run = fake_run
            return await sess.send([{"type": "text", "text": "x"}], "",
                                   False, "manual")

        status = asyncio.run(scenario())
        self.assertEqual(status, "queued")
        st = sess.queue_state()
        self.assertEqual(len(st["queued"]), 1)
        self.assertTrue(st["queued"][0]["created_at"])


class SearchKimiTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_meta_dir = session_meta.SESSIONS_META_DIR
        session_meta.SESSIONS_META_DIR = Path(self._tmp.name)
        self._old_msg_dir = api_sessions.BRIDGE_DIR if hasattr(
            api_sessions, "BRIDGE_DIR") else None
        import bridge.config as cfg
        self._old_bridge_dir = cfg.BRIDGE_DIR
        cfg.BRIDGE_DIR = Path(self._tmp.name) / "bridge"
        (cfg.BRIDGE_DIR / "messages").mkdir(parents=True)
        session_meta.update("sa", title="部署流水线", cwd="/tmp/a",
                            created_at=time.time())
        session_meta.update("sb", title="别的会话", cwd="/tmp/b",
                            created_at=time.time())
        with (cfg.BRIDGE_DIR / "messages" / "sb.jsonl").open("w") as f:
            f.write(json.dumps({"role": "assistant", "content": [
                {"type": "text", "text": "记得跑 pytest 回归"}]}, ensure_ascii=False) + "\n")

    def tearDown(self):
        session_meta.SESSIONS_META_DIR = self._old_meta_dir
        import bridge.config as cfg
        cfg.BRIDGE_DIR = self._old_bridge_dir
        self._tmp.cleanup()

    def test_title_hit(self):
        items = api_sessions._search_kimi("流水线", 20)
        self.assertEqual([i["session_id"] for i in items], ["sa"])

    def test_content_hit(self):
        items = api_sessions._search_kimi("pytest", 20)
        self.assertEqual([i["session_id"] for i in items], ["sb"])

    def test_scope_title_skips_content(self):
        self.assertEqual(api_sessions._search_kimi("pytest", 20, "title"), [])


class ForkCompactTest(unittest.TestCase):
    def setUp(self):
        from bridge import backend
        self._backend = backend
        self._old_is_kimi = backend.is_kimi
        self._old_is_codex = backend.is_codex
        backend.is_kimi = lambda: True
        backend.is_codex = lambda: False  # py3.9 无 tomllib，避免触发 provider 注册

    def tearDown(self):
        self._backend.is_kimi = self._old_is_kimi
        self._backend.is_codex = self._old_is_codex

    def test_fork_rejected(self):
        res = asyncio.run(api_sessions.fork_session("s1"))
        self.assertEqual(res["code"], 40911)
        self.assertIn("不支持 fork", res["msg"])

    def test_compact_busy_rejected(self):
        """P0：bridge_owned SDK 会话不再走 send，直接 40911（driver 不支持）。"""
        from types import SimpleNamespace
        old_registry = self._backend.registry
        old_is_native = api_sessions.is_native_session
        self._backend.registry = lambda: SimpleNamespace(
            get=lambda sid: SimpleNamespace(busy=True, _mode="auto"))
        api_sessions.is_native_session = lambda sid: False

        async def _run():
            from bridge import operation_manager as om_mod
            origin = om_mod.op_manager
            om_mod.op_manager = om_mod.OperationManager(
                db_path=Path(tempfile.mkdtemp()) / "ops.db",
                broadcast_fn=lambda sid, ops: None)
            try:
                return await api_sessions.compact_session("s1")
            finally:
                await om_mod.op_manager.shutdown()
                om_mod.op_manager = origin

        try:
            res = asyncio.run(_run())
        finally:
            self._backend.registry = old_registry
            api_sessions.is_native_session = old_is_native
        self.assertEqual(res["code"], 40911)
        self.assertIn("不支持", res["msg"])


class GetMessagesNoArchiveTest(unittest.TestCase):
    """get_messages 对 find_session_dir 返回 None 的会话不得 500
    （X1 实证 TypeError: None / 'agents'）——应回落 SDK 转录/空页。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._old_backend = backend.BACKEND
        self._old_root = wire_canonical.SESSIONS_ROOT
        backend.BACKEND = "kimi"
        wire_canonical.SESSIONS_ROOT = tmp / "nativesessions"  # 空 → None
        wire_canonical.SESSIONS_ROOT.mkdir()
        self._old_meta_dir = session_meta.SESSIONS_META_DIR
        session_meta.SESSIONS_META_DIR = tmp / "meta"
        session_meta.SESSIONS_META_DIR.mkdir()
        # SDK 转录造在临时 sdk-share（_sdk_context_path 直返，绕开真目录扫描）
        self.ctx = tmp / "sdk" / "context.jsonl"
        self.ctx.parent.mkdir(parents=True)
        self.ctx.write_text(
            json.dumps({"role": "_usage", "token_count": 8981}) + "\n"
            + json.dumps({"role": "user", "content": "ping"}) + "\n"
            + json.dumps({"role": "assistant",
                          "content": [{"type": "text", "text": "pong"}]})
            + "\n" + json.dumps({"role": "_usage", "token_count": 9028}) + "\n",
            encoding="utf-8")
        self._old_ctx = kimi_sdk_backend._sdk_context_path
        kimi_sdk_backend._sdk_context_path = (
            lambda sid: self.ctx if sid in ("abc-123", "session_abc-123") else None)

    def tearDown(self):
        backend.BACKEND = self._old_backend
        wire_canonical.SESSIONS_ROOT = self._old_root
        session_meta.SESSIONS_META_DIR = self._old_meta_dir
        kimi_sdk_backend._sdk_context_path = self._old_ctx
        self._tmp.cleanup()

    def test_messages_fall_back_to_sdk_context(self):
        resp = asyncio.run(api_sessions.get_messages(
            "abc-123", page_size=10, before_id=None))
        self.assertEqual(resp["code"], 0)
        roles = [i["role"] for i in resp["data"]["items"]]
        self.assertIn("user", roles)
        self.assertIn("assistant", roles)

    def test_messages_empty_when_no_context(self):
        resp = asyncio.run(api_sessions.get_messages(
            "no-such-session", page_size=10, before_id=None))
        self.assertEqual(resp["code"], 0)
        self.assertEqual(resp["data"]["items"], [])

    def test_session_usage_from_sdk_context(self):
        resp = asyncio.run(api_sessions.get_session("abc-123"))
        self.assertEqual(resp["data"]["usage"]["context_tokens"], 9028)



class OperationManagerUnitTest(unittest.TestCase):
    """P0 Wave 1：OperationManager 状态机 / 幂等 / WS 帧形。"""

    def _mgr(self, runner=None, broadcast=None):
        from bridge import operation_manager as om_mod
        import tempfile
        calls = []

        from bridge.compact_drivers import CompactOutcome

        async def _default_runner(session_id, op, emit):
            calls.append(session_id)
            await asyncio.sleep(0.01)
            return CompactOutcome(
                "succeeded", result={"tokensBefore": 10, "tokensAfter": 3})

        db = Path(tempfile.mkdtemp()) / "operations.db"
        mgr = om_mod.OperationManager(
            db_path=db, broadcast_fn=broadcast or (lambda sid, ops: None),
            runner=runner or _default_runner)
        mgr._calls = calls
        return mgr

    def test_opmgr_state_machine_transitions(self):
        mgr = self._mgr()
        try:
            op = mgr.create_operation("s-state", meta={"driver": "x"})

            async def _run():
                oid = op["operation_id"]
                await mgr.update_state(oid, "queued")
                await mgr.update_state(oid, "running")
                done = await mgr.update_state(
                    oid, "succeeded", result={"tokensAfter": 1})
                self.assertEqual(done["state"], "succeeded")
                # 终态不得跳回 running
                with self.assertRaises(ValueError):
                    await mgr.update_state(oid, "running")
                # queued 不能直接 succeeded（必须经 running）
                op2 = mgr.create_operation("s-state-2")
                await mgr.update_state(op2["operation_id"], "queued")
                with self.assertRaises(ValueError):
                    await mgr.update_state(op2["operation_id"], "succeeded")
                # unknown 只能改判终态，不能回 running
                op3 = mgr.create_operation("s-state-3")
                await mgr.update_state(op3["operation_id"], "queued")
                await mgr.update_state(op3["operation_id"], "unknown")
                with self.assertRaises(ValueError):
                    await mgr.update_state(op3["operation_id"], "running")
                fixed = await mgr.update_state(op3["operation_id"], "failed")
                self.assertEqual(fixed["state"], "failed")
        finally:
            asyncio.run(mgr.shutdown())

    def test_opmgr_idempotency_and_active_reuse(self):
        mgr = self._mgr()
        try:
            async def _run():
                # 同 session 无 key 活跃复用：底层任务只跑一次
                a = await mgr.get_or_create_compact("s-idem")
                b = await mgr.get_or_create_compact("s-idem")
                self.assertEqual(a["operation_id"], b["operation_id"])
                await asyncio.wait_for(
                    mgr.get_terminal_future(a["operation_id"]), timeout=3)
                self.assertEqual(len(mgr._calls), 1)
                # 同 idempotency key 严格幂等（即使已成功）
                c = await mgr.get_or_create_compact("s-idem-2", idempotency_key="k1")
                await asyncio.wait_for(
                    mgr.get_terminal_future(c["operation_id"]), timeout=3)
                d = await mgr.get_or_create_compact("s-idem-2", idempotency_key="k1")
                self.assertEqual(c["operation_id"], d["operation_id"])
                self.assertEqual(d["state"], "succeeded")
                self.assertEqual(len(mgr._calls), 2)
                # unknown 未解决：复用且绝不启动新任务
                e = mgr.create_operation("s-unknown")
                await mgr.update_state(e["operation_id"], "queued")
                await mgr.update_state(e["operation_id"], "unknown")
                f = await mgr.get_or_create_compact("s-unknown")
                self.assertEqual(f["operation_id"], e["operation_id"])
                self.assertEqual(f["state"], "unknown")
                self.assertEqual(len(mgr._calls), 2)
            asyncio.run(_run())
        finally:
            asyncio.run(mgr.shutdown())

    def test_opmgr_sequence_and_ws_ops_envelope(self):
        from bridge import ws as ws_mod
        from bridge import operation_manager as om_mod
        mgr = self._mgr()
        origin = om_mod.op_manager
        om_mod.op_manager = mgr
        sent = []

        class FakeWs:
            async def send_text(self, payload):
                sent.append(json.loads(payload))

        sid = "s-ws-seq"
        sub = ws_mod.Sub(FakeWs(), "v2")
        ws_mod.hub.subs[sid].append(sub)
        try:
            async def _run():
                await ws_mod.hub.broadcast_session_ops(sid, [
                    {"op": "operation.updated", "operationId": "op_a",
                     "sessionId": sid, "kind": "compact", "state": "queued",
                     "createdAt": "t0", "updatedAt": "t1", "error": None,
                     "result": None},
                ])
                await ws_mod.hub.broadcast_session_ops(sid, [
                    {"op": "operation.updated", "operationId": "op_a",
                     "sessionId": sid, "kind": "compact", "state": "running",
                     "createdAt": "t0", "updatedAt": "t2", "error": None,
                     "result": None},
                ])
                await asyncio.sleep(0)
            asyncio.run(_run())
            self.assertTrue(sent)
            frames = [f for f in sent if f.get("type") == "transcript.ops"]
            self.assertEqual(len(frames), 2)
            op0 = frames[0]["payload"]["ops"][0]
            op1 = frames[1]["payload"]["ops"][0]
            self.assertEqual(op0["op"], "operation.updated")
            self.assertEqual(op0["operationId"], "op_a")
            self.assertEqual(op0["sessionId"], sid)
            self.assertLess(op0["sequence"], op1["sequence"])
            self.assertIsInstance(op0["sequence"], int)
            self.assertIn("createdAt", op0)
            self.assertIn("updatedAt", op0)
        finally:
            ws_mod.hub.subs[sid].remove(sub)
            om_mod.op_manager = origin
            asyncio.run(mgr.shutdown())


class CompactDriverWireObserverTest(unittest.TestCase):
    """Kimi native 过渡终态观察器：只凭本次 wire 区间的
    full_compaction.begin→complete/cancel 判终态（绝不假成功）。"""

    def _run(self, events, tmp, cancel_exc=None):
        import bridge.compact_drivers as cd

        wire = tmp / "wire.jsonl"
        wire.write_text("", encoding="utf-8")

        def _fake_action(session_id, action):
            if cancel_exc is not None:
                raise cancel_exc
            with wire.open("a", encoding="utf-8") as f:
                for ev in events:
                    f.write(json.dumps(ev) + "\n")
            return 0, {"code": 0}

        import bridge.kimi_native_proxy as knp
        old_action = knp.run_session_action
        old_wire = cd._wire_path_for
        old_poll = cd._NATIVE_COMPACT_POLL_S
        knp.run_session_action = _fake_action
        cd._wire_path_for = lambda sid: wire
        cd._NATIVE_COMPACT_POLL_S = 0.01

        async def _emit(kind, payload):
            return None

        try:
            return asyncio.run(cd.run_kimi_native_compact("s-wire", {}, _emit))
        finally:
            knp.run_session_action = old_action
            cd._wire_path_for = old_wire
            cd._NATIVE_COMPACT_POLL_S = old_poll

    def test_opmgr_native_wire_success_and_cancel(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            ok = self._run([
                {"type": "full_compaction.begin", "source": "manual"},
                {"type": "full_compaction.complete",
                 "result": {"tokensBefore": 9, "tokensAfter": 4,
                            "compactedCount": 2}},
            ], tmp)
            self.assertEqual(ok.state, "succeeded")
            self.assertEqual(ok.result["tokensAfter"], 4)

            bad = self._run([
                {"type": "full_compaction.begin", "source": "manual"},
                {"type": "full_compaction.cancel",
                 "error": {"code": "compaction.failed",
                           "message": "APIProviderRateLimitError: 429",
                           "cause": {"code": "provider.rate_limit"}}},
            ], tmp)
            self.assertEqual(bad.state, "failed")
            self.assertIn("APIProviderRateLimitError", bad.error["message"])
            self.assertEqual(bad.error["providerCode"], "provider.rate_limit")

            # cancel 无 error → cancelled（不是 failed）
            cancelled = self._run([
                {"type": "full_compaction.begin"},
                {"type": "full_compaction.cancel"},
            ], tmp)
            self.assertEqual(cancelled.state, "cancelled")

    def test_opmgr_native_unsupported_sdk(self):
        import bridge.compact_drivers as cd
        import bridge.backend as backend_mod
        import bridge.api_sessions as api_sessions_mod
        old_kimi, old_codex = backend_mod.is_kimi, backend_mod.is_codex
        old_native = api_sessions_mod.is_native_session
        backend_mod.is_kimi = lambda: True
        backend_mod.is_codex = lambda: False
        api_sessions_mod.is_native_session = lambda sid: False

        async def _emit(kind, payload):
            return None

        try:
            out = asyncio.run(cd.run_compact_for_session("s-sdk", {}, _emit))
        finally:
            backend_mod.is_kimi, backend_mod.is_codex = old_kimi, old_codex
            api_sessions_mod.is_native_session = old_native
        self.assertEqual(out.state, "failed")
        self.assertEqual(out.error["code"], "driver.capability_unsupported")

if __name__ == "__main__":
    unittest.main(verbosity=2)
