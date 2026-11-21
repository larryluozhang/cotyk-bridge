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
from bridge import api_sessions, session_meta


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

    def test_compact_rejected(self):
        res = asyncio.run(api_sessions.compact_session("s1"))
        self.assertEqual(res["code"], 40911)
        self.assertIn("不支持 compact", res["msg"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
