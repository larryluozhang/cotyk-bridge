"""Turn-end 审计钩子单测（任务：交付声明三对照 + 声称交付零提交自动追投）。

四类判定各一例 + 追投幂等 + 窗口过后如实上报（时钟 mock 加速）。
所有外部依赖（分支提交数/steer/审计落盘）mock，不碰真实 git/桥数据。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="turn-end-audit-test-")
os.environ.setdefault("CLAUDE_BRIDGE_DIR", _TMP)
os.environ.setdefault("BRIDGE_BACKEND", "claude")

from bridge import turn_end_audit as tea  # noqa: E402


class _StubRegistry:
    """模拟 Execution Registry：unawaited/awaited 由用例注入。"""

    def __init__(self, awaited_open: bool):
        self._awaited = awaited_open
        self.emitted: list[tuple[str, dict]] = []

    def unfinished(self, session_id=None, awaited_only=False, **kw):
        return [{"execution_id": "e1"}] if self._awaited else []

    async def _emit(self, rec, event, payload):
        self.emitted.append((event, payload))


class TurnEndAuditTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tea._reset_for_tests()
        self.audit_events: list[dict] = []
        self.steers: list[tuple[str, str]] = []
        self._patches = [
            mock.patch.object(tea, "_save_audit_event",
                              lambda sid, tid, v: self.audit_events.append(v)),
            mock.patch.object(tea, "_branch_has_commits", lambda sid: None),
            mock.patch.object(tea, "_report_recorded", lambda sid, tid: False),
            mock.patch.object(tea, "_read_turn_text", lambda sid, tid: None),
            mock.patch.object(tea, "_steer", self._fake_steer),
        ]
        for p in self._patches:
            p.start()

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        tea._reset_for_tests()

    async def _fake_steer(self, session_id, text):
        self.steers.append((session_id, text))
        return True

    def _use_registry(self, awaited_open: bool) -> _StubRegistry:
        stub = _StubRegistry(awaited_open)
        patcher = mock.patch("bridge.execution_registry.registry", stub)
        patcher.start()
        self.addCleanup(patcher.stop)
        return stub

    # ---- 判定一：声称交付 + 分支有新提交 → 放行 ----
    async def test_claimed_with_commits_passes(self):
        self._use_registry(awaited_open=False)
        with mock.patch.object(tea, "_branch_has_commits", lambda sid: True):
            v = await tea.audit_turn_end(
                "sess-a", turn_text="DELIVERY_STATUS: COMPLETE\nCHANGES: x")
        self.assertEqual(v["verdict"], "claimed_with_commits")
        self.assertEqual(self.steers, [])
        self.assertEqual(self.audit_events[-1]["verdict"], "claimed_with_commits")

    # ---- 判定二：声称交付 + 零提交 + 无 awaited → 自动追投（mock steer）----
    async def test_claimed_no_commits_steers_once(self):
        self._use_registry(awaited_open=False)
        with mock.patch.object(tea, "_branch_has_commits", lambda sid: False), \
             mock.patch.object(tea, "STEER_WINDOW_S", 0.05):
            v = await tea.audit_turn_end(
                "sess-b", turn_text="=== COTYK_DELIVERY_REPORT_V1 ===\n"
                                    "DELIVERY_STATUS: COMPLETE")
            self.assertEqual(v["verdict"], "steering")
            self.assertTrue(v["steered"])
            self.assertEqual(len(self.steers), 1)
            self.assertIn("分支", self.steers[0][1])
            # 幂等：同一 turn 重复触发不再追投
            v2 = await tea.audit_turn_end(
                "sess-b", turn_text="DELIVERY_STATUS: COMPLETE")
            self.assertEqual(len(self.steers), 1)
            self.assertEqual(v2["verdict"], "steering")
            # 窗口（0.05s mock）过后仍零提交 → 如实上报未交付
            await asyncio.sleep(0.15)
        events = [e for e in self.audit_events
                  if e["verdict"] == "delivery_claimed_no_commit"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["branch_has_commits"], False)

    # ---- 判定三：声称交付 + 有 awaited 未结 → WAITING_MACHINE（Registry 语义）----
    async def test_claimed_with_awaited_goes_waiting(self):
        self._use_registry(awaited_open=True)
        with mock.patch.object(tea, "_branch_has_commits", lambda sid: False):
            v = await tea.audit_turn_end(
                "sess-c", turn_text="DELIVERY_STATUS: COMPLETE")
        self.assertEqual(v["verdict"], "claimed_awaited_open")
        self.assertTrue(v["awaited_open"])
        self.assertEqual(self.steers, [])  # 不追投，Registry 已上报等待态

    # ---- 判定四：未声称交付即收工 → not_claimed（走既有 P0 唤醒路径）----
    async def test_no_claim_goes_existing_path(self):
        self._use_registry(awaited_open=False)
        v = await tea.audit_turn_end(
            "sess-d", turn_text="我先分析一下代码结构，还没写完。")
        self.assertEqual(v["verdict"], "not_claimed")
        self.assertFalse(v["claimed"])
        self.assertEqual(self.steers, [])

    # ---- 窗口内补提交救回：不判未交付 ----
    async def test_rescued_by_commit_within_window(self):
        self._use_registry(awaited_open=False)
        commits = {"now": False}

        def _commits(sid):
            return commits["now"]

        with mock.patch.object(tea, "_branch_has_commits", _commits), \
             mock.patch.object(tea, "STEER_WINDOW_S", 0.05):
            v = await tea.audit_turn_end(
                "sess-e", turn_text="DELIVERY_STATUS: COMPLETE")
            self.assertEqual(v["verdict"], "steering")
            commits["now"] = True   # worker 在窗口内补提交
            await asyncio.sleep(0.15)
        rescued = [e for e in self.audit_events
                   if e["verdict"] == "rescued_by_commit"]
        self.assertEqual(len(rescued), 1)
        self.assertEqual(
            [e for e in self.audit_events
             if e["verdict"] == "delivery_claimed_no_commit"], [])


if __name__ == "__main__":
    unittest.main()
