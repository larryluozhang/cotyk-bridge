"""zcode shim 套餐/授权拒绝必须判为 turn 失败（2026-12-06 实证）。

背景：shim 把"套餐不含该模型"包装成 assistant 文本回复（error=None），
codex 与桥都当正常完成，账本只看到"完成但零提交"→ empty_delivery，白烧
attempt（1831755f 508 次、8686a5f4/09e2a576 各 24 次）。这些不是可重试的
冷却，重试同一模型必然再失败，必须暴露为失败并交人工。
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="gg-shim-")
os.environ.setdefault("CLAUDE_BRIDGE_DIR", _TMP)
os.environ.setdefault("BRIDGE_BACKEND", "codex")

from bridge import gateway_guard as gg  # noqa: E402


def _complete(thread_id, message=None, last_agent=None):
    payload = {"type": "task_complete", "turn_id": "t1"}
    if message is not None:
        payload["error"] = {"message": message}
    if last_agent is not None:
        payload["last_agent_message"] = last_agent
    return json.dumps({"timestamp": "2026-12-06T06:20:00Z",
                       "type": "event_msg", "payload": payload})


class ShimAuthMarkerTest(unittest.TestCase):
    """特征识别：shim 各变体命中，正常交付/纯冷却不误判。"""

    def test_grant_not_include_model(self):
        self.assertTrue(gg.is_shim_auth_error(
            "[shim error] Your Start Plan package does not include "
            "GLM-5.4 right now (active grant covers: GLM-5.3-Flash)."))

    def test_balance_insufficient(self):
        self.assertTrue(gg.is_shim_auth_error(
            "Your Start Plan balance is insufficient. Switch to another model"))

    def test_no_active_model_quota(self):
        self.assertTrue(gg.is_shim_auth_error(
            "ZCode Start Plan has no active model quota right now"))

    def test_provider_business_error(self):
        self.assertTrue(gg.is_shim_auth_error("ProviderBusinessError: boom"))

    def test_normal_delivery_not_matched(self):
        self.assertFalse(gg.is_shim_auth_error("已完成，提交 abc123"))

    def test_pure_rate_limit_not_matched(self):
        self.assertFalse(gg.is_shim_auth_error(
            "unexpected status 503 Service Unavailable: All models exhausted"))


class ShimAuthTailTest(unittest.TestCase):
    """rollout 尾行判定：shim 拒绝 → reason=shim_auth_error 且不 cooldown。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="gg-shim-tail-")
        env = mock.patch.dict(os.environ, {"CODEX_SESSIONS_DIR": self.dir})
        env.start()
        self.addCleanup(env.stop)
        gg._reset_for_tests()

    def _write(self, thread, line):
        (Path(self.dir) / f"rollout-2026-12-06T06-20-00-{thread}.jsonl").write_text(
            line + "\n")

    def test_shim_error_in_last_agent_message(self):
        """error=None 但 last_agent_message 含 shim 拒绝 → 判失败。"""
        self._write("s1", _complete(
            "s1", last_agent="\n\n[shim error] Your Start Plan package "
                            "does not include GLM-5.4 right now "
                            "(active grant covers: GLM-5.3-Flash)."))
        r = gg.check_rollout_tail("s1")
        self.assertEqual(r["reason"], "shim_auth_error")
        self.assertFalse(r["cooldown"])

    def test_shim_error_in_error_message(self):
        self._write("s2", _complete(
            "s2", message="Your Start Plan balance is insufficient"))
        self.assertEqual(gg.check_rollout_tail("s2")["reason"],
                         "shim_auth_error")

    def test_pure_503_still_cooldown(self):
        self._write("s3", _complete(
            "s3", message="503 Service Unavailable: All models exhausted"))
        self.assertTrue(gg.check_rollout_tail("s3")["cooldown"])

    def test_normal_complete_unchanged(self):
        self._write("s4", _complete("s4", last_agent="已交付 commit abc"))
        self.assertEqual(gg.check_rollout_tail("s4")["reason"],
                         "task_complete_no_cooldown")


class ShimAuthNoReviveTest(unittest.IsolatedAsyncioTestCase):
    """on_turn_end：shim 拒绝不续跑（重试同模型必然再失败）。"""

    async def test_no_revive_on_shim_auth_error(self):
        with mock.patch.object(gg, "check_rollout_tail",
                               return_value={"cooldown": False,
                                             "message": "Start Plan package "
                                                        "does not include GLM-5.4",
                                             "reason": "shim_auth_error"}), \
             mock.patch.object(gg, "_revive") as revive:
            verdict = await gg.on_turn_end("sess", "原 prompt")
        self.assertEqual(verdict["action"], "shim_auth_error_no_retry")
        revive.assert_not_called()


if __name__ == "__main__":
    unittest.main()
