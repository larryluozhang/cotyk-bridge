"""FED-0：kimi 后端 steer（排队注入：turn 结束自动续发）。

协议事实（2026-11-18 主控实证 + 工人复核实验，kimi-code CLI 2.3.2）：
kimi ACP 无 mid-turn 注入——turn 运行中 session/prompt 返回
{"code":-32600,"message":"Invalid request: another turn is already in
progress","data":{"code":"turn.agent_busy"}}；亦无 session/cancel
（"Method not found"）。capabilities 有 loadSession/fork，无 cancel/steer。
→ steer = 排队语义：标记 steered 提到队首，当前轮结束后 _turn flush
自动续发（前导标记【实时注入·当前轮已结束】），非 mid-turn 即时生效。
session/load 跨进程重启已实测可用（new→terminate→respawn→load→prompt，
两轮落同一会话 wire.jsonl turnId 0/1），为后续"立即执行"重启续跑留路
（本轮未实现，无 API 面）。

纯 stdlib unittest 裸跑：python3 tests/test_kimi_steer.py
不真起 kimi CLI，fake ACP provider/hub 覆盖：steer 成功（标记+提队首+
回执广播）/ 队列空与未知 prompt_id 拒绝 / 非 busy 拒绝 / flush 前缀标记 /
队列上限 / 重复 steer 幂等。
"""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge.kimi_backend import QUEUE_LIMIT, KimiSession, _inject_prefix


class FakeStdin:
    async def drain(self):
        pass


class FakeProvider:
    def __init__(self):
        self.proc = type("P", (), {"returncode": 0, "stdin": FakeStdin()})()
        self.sent = []

    async def send(self, content):
        self.sent.append(content)
        return "end_turn"


class FakeHub:
    def __init__(self):
        self.ops = []

    async def broadcast_ops(self, session_id, ops):
        self.ops.extend(ops)

    async def work_changed(self, session_id, busy):
        pass


def _make_session(provider=None, hub=None):
    sess = KimiSession.__new__(KimiSession)  # 跳过 hub 单例/_wire_permission
    sess.session_id = "s1"
    sess.provider = provider or FakeProvider()
    sess.hub = hub or FakeHub()
    sess.busy = True
    sess.active = {"content": [{"type": "text", "text": "旧轮"}]}
    sess.queue = []
    sess.pending_approvals = {}
    sess.pending_questions = {}
    sess._lock = asyncio.Lock()
    sess._proc_cfg = None
    sess.last_touch = 0.0
    sess._mode = "auto"

    async def _noop(*args, **kwargs):
        pass
    sess.ensure_proc = _noop  # flush 路径不真起进程（FakeProvider 无 spawn）
    return sess


def _entry(pid, text="m", steered=False):
    e = {"prompt_id": pid,
         "content": [{"type": "text", "text": text}],
         "model": "", "plan_mode": False, "permission_mode": "auto"}
    if steered:
        e["steered"] = True
    return e


class TestKimiSteer(unittest.TestCase):
    def _run(self, coro):
        return asyncio.new_event_loop().run_until_complete(coro)

    def test_steer_success_marks_and_promotes(self):
        sess = _make_session()
        sess.queue = [_entry("p1", "a"), _entry("p2", "b")]
        steered, msg = self._run(sess.steer(["p2"]))
        self.assertEqual(steered, ["p2"])
        self.assertIn("已排队注入", msg)
        self.assertIn("当前轮结束后自动续发", msg)
        self.assertEqual([q["prompt_id"] for q in sess.queue], ["p2", "p1"])
        self.assertTrue(sess.queue[0]["steered"])
        self.assertEqual(sess.hub.ops[0]["op"], "steer.queued")
        self.assertEqual(sess.hub.ops[0]["position"], 1)
        self.assertTrue(sess.busy)  # 不打断当前轮

    def test_steer_missing_prompt_id_rejected(self):
        sess = _make_session()
        sess.queue = [_entry("p1")]
        steered, msg = self._run(sess.steer(["nope"]))
        self.assertEqual(steered, [])
        self.assertIn("not found", msg)
        self.assertEqual([q["prompt_id"] for q in sess.queue], ["p1"])
        self.assertFalse(sess.queue[0].get("steered", False))

    def test_steer_empty_queue_rejected(self):
        sess = _make_session()
        steered, msg = self._run(sess.steer(["p1"]))
        self.assertEqual(steered, [])
        self.assertIn("not found", msg)
        self.assertEqual(sess.hub.ops, [])

    def test_steer_no_active_turn(self):
        sess = _make_session()
        sess.busy = False
        sess.active = None
        steered, msg = self._run(sess.steer(["p1"]))
        self.assertEqual(steered, [])
        self.assertEqual(msg, "no active turn to steer")

    def test_steer_repeat_is_idempotent(self):
        sess = _make_session()
        sess.queue = [_entry("p1")]
        steered1, _ = self._run(sess.steer(["p1"]))
        steered2, msg2 = self._run(sess.steer(["p1"]))
        self.assertEqual(steered1, ["p1"])
        self.assertEqual(steered2, ["p1"])
        self.assertIn("已排队注入", msg2)
        self.assertEqual([q["prompt_id"] for q in sess.queue], ["p1"])

    def test_inject_prefix_first_text_block(self):
        content = [{"type": "text", "text": "hi"},
                   {"type": "image", "source": {}}]
        out = _inject_prefix(content)
        self.assertTrue(out[0]["text"].startswith("【实时注入·当前轮已结束】hi"))
        self.assertEqual(len(out), 2)  # 只改首个 text 块，不增删块

    def test_inject_prefix_no_text_block(self):
        out = _inject_prefix([{"type": "image", "source": {}}])
        self.assertEqual(out[0], {"type": "text",
                                  "text": "【实时注入·当前轮已结束】"})

    def test_turn_flush_sends_steered_with_prefix(self):
        async def scenario():
            sess = _make_session()
            sess.queue = [_entry("p1", "注入内容", steered=True),
                          _entry("p2", "普通排队")]
            await sess._turn({"content": [{"type": "text", "text": "旧轮"}]})
            await asyncio.sleep(0.05)  # 等嵌套续跑轮（p2）落定
            return sess
        sess = self._run(scenario())
        # sent[0] 为旧轮入参；sent[1] 是 flush 的 steered 消息（带前缀续发）
        first = sess.provider.sent[1][0]["text"]
        self.assertTrue(first.startswith("【实时注入·当前轮已结束】注入内容"))
        self.assertEqual([q["prompt_id"] for q in sess.queue], [])
        self.assertFalse(sess.busy)  # p2 也已续跑完毕

    def test_turn_flush_plain_queue_no_prefix(self):
        async def scenario():
            sess = _make_session()
            sess.queue = [_entry("p1", "普通")]
            await sess._turn({"content": [{"type": "text", "text": "旧轮"}]})
            await asyncio.sleep(0.05)
            return sess
        sess = self._run(scenario())
        self.assertEqual(sess.provider.sent[1][0]["text"], "普通")

    def test_send_queue_limit(self):
        async def scenario():
            sess = _make_session()
            sess.queue = [_entry(f"p{i}") for i in range(QUEUE_LIMIT)]
            return await sess.send([], "", False, "auto")
        self.assertEqual(self._run(scenario()), "queue_full")


if __name__ == "__main__":
    unittest.main()
