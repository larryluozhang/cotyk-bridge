"""网关冷却守门单测（2026-11-28 夜间战役第二道防线）。

覆盖：
- 503 尾行识别（task_complete + 各种 error.message 变体；正常交付/代码失败不触发）
- 退避抖动范围（75±15s）
- 单 session 连续死亡 5 次上限（放弃并上报，防无限循环）
- 并发闸：>2 个等待重试时排队错峰（间隔 ≥30s）
- on_turn_end 全流程：冷却死亡 → 退避后自动 resume 续跑原 prompt
所有外部依赖（rollout 档 / resume send / 审计落盘 / registry._emit）mock。
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="gateway-guard-test-")
os.environ.setdefault("CLAUDE_BRIDGE_DIR", _TMP)
os.environ.setdefault("BRIDGE_BACKEND", "codex")

from bridge import gateway_guard as gg  # noqa: E402


def _task_complete_line(message: str | None) -> str:
    payload = {"type": "task_complete", "turn_id": "t1"}
    if message is not None:
        payload["error"] = {"message": message}
    return json.dumps({"timestamp": "2026-11-28T02:00:00Z",
                       "type": "response_item", "payload": payload})


class _RolloutDirMixin:
    """临时 CODEX_SESSIONS_DIR，写入指定尾行的 rollout 档。"""

    def make_rollout(self, thread_id: str, lines: list[str]) -> Path:
        d = Path(self._sessions_dir)
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"rollout-2026-11-28T02-00-00-{thread_id}.jsonl"
        p.write_text("\n".join(lines) + "\n")
        return p


class TailRecognitionTest(unittest.TestCase, _RolloutDirMixin):
    """503 尾行识别：各种 error.message 变体 + 非冷却场景不误判。"""

    def setUp(self):
        self._sessions_dir = tempfile.mkdtemp(prefix="gg-rollout-")
        self._env = mock.patch.dict(os.environ,
                                    {"CODEX_SESSIONS_DIR": self._sessions_dir})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_503_message_detected(self):
        self.make_rollout("s1", [
            json.dumps({"type": "response_item",
                        "payload": {"type": "message", "role": "user"}}),
            _task_complete_line(
                "unexpected status 503 Service Unavailable: "
                "All models exhausted, retry later"),
        ])
        r = gg.check_rollout_tail("s1")
        self.assertTrue(r["cooldown"])
        self.assertIn("503", r["message"])

    def test_all_models_exhausted_variant(self):
        self.make_rollout("s2", [_task_complete_line("All models exhausted")])
        self.assertTrue(gg.check_rollout_tail("s2")["cooldown"])

    def test_rate_limited_cooldown_variant(self):
        self.make_rollout("s3", [_task_complete_line(
            "stream error: rate-limited or on cooldown, giving up")])
        self.assertTrue(gg.check_rollout_tail("s3")["cooldown"])

    def test_case_insensitive(self):
        self.make_rollout("s4", [_task_complete_line(
            "HTTP/1.1 503 SERVICE UNAVAILABLE")])
        self.assertTrue(gg.check_rollout_tail("s4")["cooldown"])

    def test_real_gateway_429_text_detected(self):
        # 2026-12-04 实证原文：单路由 429 + 冷却提示 + 无可用 key + 上游下架。
        # 缺这些特征时守卫永不触发（cooldown_deaths 恒 0），turn 卡死无人接管。
        for sid, msg in (
            ("g1", "Custom (OpenAI-compatible) API error 429: Too many requests for "
                   "qiniu/conatus-free; Soonest cooldown reset ~72s"),
            ("g2", "No candidate model has a configured, usable provider key. "
                   "All models exhausted: 1 route checked (1 rate-limited or on cooldown)."),
            ("g3", "Every routed provider reports the model as not found or "
                   "removed upstream (1 attempt(s))"),
        ):
            with self.subTest(msg=msg[:40]):
                self.make_rollout(sid, [_task_complete_line(msg)])
                self.assertTrue(gg.check_rollout_tail(sid)["cooldown"])

    def test_normal_delivery_not_cooldown(self):
        # 正常交付：task_complete 无 error → 不触发
        self.make_rollout("s5", [_task_complete_line(None)])
        r = gg.check_rollout_tail("s5")
        self.assertFalse(r["cooldown"])
        self.assertEqual(r["reason"], "task_complete_no_cooldown")

    def test_code_failure_not_cooldown(self):
        # 代码失败：error.message 无冷却特征 → 不触发
        self.make_rollout("s6", [_task_complete_line(
            "SyntaxError: invalid syntax at line 42")])
        r = gg.check_rollout_tail("s6")
        self.assertFalse(r["cooldown"])

    def test_no_task_complete_tail(self):
        self.make_rollout("s7", [
            json.dumps({"type": "response_item",
                        "payload": {"type": "message", "role": "assistant",
                                    "content": [{"type": "output_text",
                                                 "text": "done"}]}})])
        r = gg.check_rollout_tail("s7")
        self.assertFalse(r["cooldown"])
        self.assertEqual(r["reason"], "no_task_complete")

    def test_missing_rollout(self):
        r = gg.check_rollout_tail("no-such-session")
        self.assertFalse(r["cooldown"])
        self.assertEqual(r["reason"], "no_rollout")

    def test_tail_uses_latest_task_complete(self):
        # 尾行取最新一条 task_complete：旧的 503 已被新一轮正常完成覆盖 → 不触发
        self.make_rollout("s8", [
            _task_complete_line("503 All models exhausted"),
            _task_complete_line(None),
        ])
        self.assertFalse(gg.check_rollout_tail("s8")["cooldown"])


class BackoffTest(unittest.TestCase):
    """退避抖动范围：75±15s，且多次采样不越界。"""

    def test_backoff_within_jitter_range(self):
        with mock.patch.object(gg, "BACKOFF_BASE_S", 75.0), \
             mock.patch.object(gg, "BACKOFF_JITTER_S", 15.0):
            samples = [gg.pick_backoff() for _ in range(500)]
        self.assertTrue(all(60.0 <= s <= 90.0 for s in samples),
                        f"backoff out of range: min={min(samples)} max={max(samples)}")
        # 抖动确实生效（不是定值）
        self.assertGreater(max(samples) - min(samples), 1.0)


class _GuardAsyncBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        gg._reset_for_tests()
        self.events: list[dict] = []
        self.sends: list[tuple[str, str]] = []   # (session_id, prompt text)
        self.emitted: list[tuple[str, dict]] = []
        self._patches = [
            mock.patch.object(gg, "_save_event",
                              lambda sid, v: self.events.append(v)),
            # 错峰间隔默认 30s 会拖慢 revive task；测试默认压到 0.01s，
            # 并发闸专项用例自行覆盖 MIN_INTERVAL_S
            mock.patch.object(gg, "MIN_INTERVAL_S", 0.01),
        ]
        for p in self._patches:
            p.start()
        # mock resume 通道：backend.registry().get(sid).send(...)
        guard = self

        class _Sess:
            def __init__(self, sid):
                self.sid = sid

            async def send(self, content, model, plan_mode, permission_mode):
                guard.sends.append(
                    (self.sid, "\n".join(b.get("text", "") for b in content)))
                return "running"

        class _Reg:
            def get(self, sid):
                return _Sess(sid)

        class _ExecReg:
            class registry:  # noqa: D106 - stub
                @staticmethod
                async def _emit(rec, event, payload):
                    guard.emitted.append((event, payload))

        self._patches.append(mock.patch("bridge.backend.registry",
                                        lambda: _Reg()))
        self._patches.append(mock.patch("bridge.execution_registry.registry",
                                        _ExecReg.registry))
        for p in self._patches[2:]:
            p.start()

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        gg._reset_for_tests()

    async def _wait_revive(self, sid: str, timeout: float = 2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            t = gg._revive_tasks.get(sid)
            if t is None or t.done():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"revive task for {sid} did not finish in {timeout}s")


class OnTurnEndTest(_GuardAsyncBase):
    """on_turn_end 全流程：冷却死亡 → 退避后自动 resume；正常/失败不触发。"""

    def _cooldown_tail(self, msg="503 All models exhausted"):
        return mock.patch.object(
            gg, "check_rollout_tail",
            lambda sid: {"cooldown": True, "message": msg, "reason": "cooldown"})

    async def test_cooldown_death_schedules_revive(self):
        with self._cooldown_tail(), \
             mock.patch.object(gg, "BACKOFF_BASE_S", 0.05), \
             mock.patch.object(gg, "BACKOFF_JITTER_S", 0.0):
            v = await gg.on_turn_end("sess-1", "修复登录接口的 500 错误")
            self.assertEqual(v["action"], "revive_scheduled")
            self.assertEqual(v["deaths"], 1)
            await self._wait_revive("sess-1")
        self.assertEqual(self.sends, [("sess-1", "修复登录接口的 500 错误")])
        self.assertEqual(gg.stats()["cooldown_deaths"], 1)
        self.assertEqual(gg.stats()["cooldown_revives"], 1)
        actions = [e["action"] for e in self.events]
        self.assertEqual(actions, ["cooldown_death", "cooldown_revive"])

    async def test_normal_delivery_no_revive(self):
        with mock.patch.object(gg, "check_rollout_tail",
                               lambda sid: {"cooldown": False, "message": "",
                                            "reason": "task_complete_no_cooldown"}):
            v = await gg.on_turn_end("sess-ok", "prompt")
        self.assertEqual(v["action"], "none")
        self.assertEqual(self.sends, [])
        self.assertEqual(gg.stats()["cooldown_deaths"], 0)

    async def test_code_failure_no_revive(self):
        with mock.patch.object(gg, "check_rollout_tail",
                               lambda sid: {"cooldown": False,
                                            "message": "SyntaxError",
                                            "reason": "task_complete_no_cooldown"}):
            v = await gg.on_turn_end("sess-fail", "prompt")
        self.assertEqual(v["action"], "none")
        self.assertEqual(self.sends, [])

    async def test_giveup_after_max_consecutive_deaths(self):
        with self._cooldown_tail(), \
             mock.patch.object(gg, "BACKOFF_BASE_S", 0.01), \
             mock.patch.object(gg, "BACKOFF_JITTER_S", 0.0), \
             mock.patch.object(gg, "MAX_CONSECUTIVE_DEATHS", 3):
            for i in range(3):
                v = await gg.on_turn_end("sess-x", "prompt")
                if i < 2:
                    self.assertEqual(v["action"], "revive_scheduled")
                    await self._wait_revive("sess-x")
                else:
                    self.assertEqual(v["action"], "cooldown_giveup")
        # 前 2 次续跑，第 3 次放弃并上报
        self.assertEqual(len(self.sends), 2)
        self.assertEqual(gg.stats()["cooldown_giveups"], 1)
        self.assertEqual(self.emitted[-1][0], "gateway_cooldown_giveup")
        self.assertEqual(self.emitted[-1][1]["deaths"], 3)

    async def test_success_resets_consecutive_count(self):
        with self._cooldown_tail(), \
             mock.patch.object(gg, "BACKOFF_BASE_S", 0.01), \
             mock.patch.object(gg, "BACKOFF_JITTER_S", 0.0):
            await gg.on_turn_end("sess-r", "prompt")
            await self._wait_revive("sess-r")
        self.assertEqual(gg._consecutive.get("sess-r"), 1)
        with mock.patch.object(gg, "check_rollout_tail",
                               lambda sid: {"cooldown": False, "message": "",
                                            "reason": "task_complete_no_cooldown"}):
            await gg.on_turn_end("sess-r", "prompt")
        self.assertIsNone(gg._consecutive.get("sess-r"))

    async def test_duplicate_revive_not_scheduled_twice(self):
        with self._cooldown_tail(), \
             mock.patch.object(gg, "BACKOFF_BASE_S", 5.0), \
             mock.patch.object(gg, "BACKOFF_JITTER_S", 0.0):
            v1 = await gg.on_turn_end("sess-dup", "prompt")
            v2 = await gg.on_turn_end("sess-dup", "prompt")
            self.assertEqual(v1["action"], "revive_scheduled")
            self.assertEqual(v2["action"], "revive_already_scheduled")

    async def test_no_prompt_skips_revive(self):
        with self._cooldown_tail():
            v = await gg.on_turn_end("sess-noprompt", "")
        self.assertEqual(v["action"], "no_prompt_skip")
        self.assertEqual(self.sends, [])


class ConcurrencyGateTest(_GuardAsyncBase):
    """并发闸：同时等待重试的 session >2 时，后续排队错峰（间隔 ≥30s）。"""

    async def test_third_waiter_is_throttled(self):
        launches: list[str] = []
        launch_times: list[float] = []

        async def _fake_revive_body(sid):
            launches.append(sid)
            launch_times.append(time.monotonic())

        with mock.patch.object(gg, "MIN_INTERVAL_S", 0.05), \
             mock.patch.object(gg, "MAX_WAITING", 2):
            # 直接打闸：前两个立即放行，第三个必须等 ≥MIN_INTERVAL_S
            await gg._gate_acquire("a")
            t0 = time.monotonic()
            await gg._gate_acquire("b")
            await gg._gate_acquire("c")   # over-limit → 排队错峰
            dt = time.monotonic() - t0
            self.assertGreaterEqual(dt, 0.05)
            self.assertEqual(gg.stats()["cooldown_throttled"], 1)

    async def test_min_interval_between_launches(self):
        with mock.patch.object(gg, "MIN_INTERVAL_S", 0.05), \
             mock.patch.object(gg, "MAX_WAITING", 10):
            t0 = time.monotonic()
            await gg._gate_acquire("a")
            await gg._gate_acquire("b")
            dt = time.monotonic() - t0
            # 两次放行间隔 ≥ MIN_INTERVAL_S（错峰防齐射）
            self.assertGreaterEqual(dt, 0.05)


class CodexBackendHookTest(unittest.IsolatedAsyncioTestCase):
    """codex _turn_done 钩子：冷却死亡触发守门，正常交付不触发。"""

    async def test_turn_done_invokes_guard_with_last_prompt(self):
        from bridge import codex_backend as cb
        sess = cb.CodexSession("thread-g1")
        sess.busy = True
        sess.last_prompt = "实现用户登录"
        calls: list[tuple[str, str]] = []

        async def _fake_on_turn_end(sid, prompt):
            calls.append((sid, prompt))
            return {"cooldown": True, "action": "revive_scheduled"}

        with mock.patch("bridge.turn_end_audit.audit_turn_end",
                        new=mock.AsyncMock()), \
             mock.patch("bridge.gateway_guard.on_turn_end", _fake_on_turn_end), \
             mock.patch("bridge.ws.hub.work_changed", new=mock.AsyncMock()):
            await sess._turn_done()
        self.assertEqual(calls, [("thread-g1", "实现用户登录")])

    async def test_turn_done_with_queue_skips_guard(self):
        from bridge import codex_backend as cb
        sess = cb.CodexSession("thread-g2")
        sess.busy = True
        sess.last_prompt = "p1"
        sess.queue.append({"prompt_id": "q1",
                           "content": [{"type": "text", "text": "p2"}],
                           "created_at": "", "model": "",
                           "permission_mode": "manual"})
        called = []

        async def _fake_on_turn_end(sid, prompt):
            called.append(sid)
            return {}

        async def _fake_start(content, model, permission_mode):
            sess.busy = True

        with mock.patch("bridge.turn_end_audit.audit_turn_end",
                        new=mock.AsyncMock()), \
             mock.patch("bridge.gateway_guard.on_turn_end", _fake_on_turn_end), \
             mock.patch.object(sess, "_start_turn", _fake_start):
            await sess._turn_done()
        self.assertEqual(called, [])  # 有排队消息时不起独立续跑


if __name__ == "__main__":
    unittest.main()
