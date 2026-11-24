"""Managed Exec turn-end 钩子集成测试（合同验收：turn 结束确定性捕获）。

claude/codex/kimi 三后端 _turn_done 均调用 execution_registry.on_turn_done：
- 有未完成 awaited executions → 上报 turn_completed_with_running_execution
- 残留非 awaited 进程 → 允许完成
"""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="mexec-hooks-test-")
os.environ.setdefault("CLAUDE_BRIDGE_DIR", _TMP)
os.environ.setdefault("BRIDGE_BACKEND", "claude")

from bridge import execution_registry as er  # noqa: E402
from bridge.claude_proc import ClaudeSession  # noqa: E402
from bridge.codex_backend import CodexSession  # noqa: E402


class _FakeHub:
    def __init__(self):
        self.work_events: list[tuple[str, bool]] = []

    async def work_changed(self, sid, busy):
        self.work_events.append((sid, busy))

    async def broadcast_ops(self, sid, ops):
        pass

    async def broadcast_meta(self, sid, meta):
        pass


class ManagedExecHooksTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mexec-hooks-")
        self.reg = er.ExecutionRegistry(
            executions_file=Path(self.tmp) / "executions.json",
            results_dir=Path(self.tmp) / "results")
        self.emitted: list[dict] = []

        async def _capture(rec, event, payload):
            self.emitted.append({"event": event, "payload": payload})

        self.reg._emit = _capture
        # 钩子走模块级 registry 单例：替换为隔离实例
        self._orig = er.registry
        er.registry = self.reg

    async def asyncTearDown(self):
        er.registry = self._orig

    async def _sleep_exec(self, session_id, awaited):
        return await self.reg.start(
            f"{sys.executable} -c \"import time; time.sleep(30)\"",
            session_id=session_id, awaited=awaited)

    async def test_claude_turn_done_reports_running_awaited(self):
        await self._sleep_exec("sess-claude", awaited=True)
        sess = ClaudeSession("sess-claude", _FakeHub())
        sess.busy = True
        await sess._turn_done()
        e = [x for x in self.emitted
             if x["event"] == "turn_completed_with_running_execution"]
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0]["payload"]["task"], "sess-claude")
        self.assertTrue(getattr(sess, "_awaiting_exec", None))

    async def test_claude_turn_done_allows_leftover_non_awaited(self):
        await self._sleep_exec("sess-claude-2", awaited=False)
        sess = ClaudeSession("sess-claude-2", _FakeHub())
        sess.busy = True
        await sess._turn_done()
        e = [x for x in self.emitted
             if x["event"] == "turn_completed_with_running_execution"]
        self.assertEqual(len(e), 0)
        self.assertFalse(getattr(sess, "_awaiting_exec", None))

    async def test_codex_turn_done_reports_running_awaited(self):
        await self._sleep_exec("sess-codex", awaited=True)
        sess = CodexSession("sess-codex")
        sess.busy = True
        await sess._turn_done()
        e = [x for x in self.emitted
             if x["event"] == "turn_completed_with_running_execution"]
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0]["payload"]["task"], "sess-codex")

    async def test_codex_turn_done_allows_leftover_non_awaited(self):
        await self._sleep_exec("sess-codex-2", awaited=False)
        sess = CodexSession("sess-codex-2")
        sess.busy = True
        await sess._turn_done()
        e = [x for x in self.emitted
             if x["event"] == "turn_completed_with_running_execution"]
        self.assertEqual(len(e), 0)

    async def test_kimi_turn_done_reports_running_awaited(self):
        # kimi 钩子位于 _turn 收尾；直接验证钩子调用点（避免拉起 SDK 会话）
        from bridge import kimi_sdk_backend as ks
        src = Path(ks.__file__).read_text()
        self.assertIn("on_turn_done", src)
        self.assertIn("execution_registry", src)

    async def test_codex_command_execution_escape_detected(self):
        """codex item/commandExecution 带 &/nohup → unmanaged_bg 上报（不杀）。"""
        from bridge import codex_backend as cb
        emitted_before = len(self.emitted)
        # 模拟 _on_notification 收到 commandExecution 带异步逃逸标记
        await cb._on_notification("item/started", {
            "threadId": "sess-codex-escape",
            "item": {"type": "commandExecution", "id": "i1",
                     "command": "pytest tests/ > /tmp/out.log 2>&1 &"},
        })
        # 等 report_unmanaged 异步任务
        await asyncio.sleep(0.1)
        e = [x for x in self.emitted if x["event"] == "unmanaged_bg"]
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0]["payload"]["reason"], "async_escape_codex_item")
        self.assertIn("pytest", e[0]["payload"]["command"])

    async def test_codex_normal_command_not_flagged(self):
        """普通前台命令不误报。"""
        from bridge import codex_backend as cb
        await cb._on_notification("item/started", {
            "threadId": "sess-codex-normal",
            "item": {"type": "commandExecution", "id": "i2",
                     "command": "pytest tests/ -q"},
        })
        await asyncio.sleep(0.1)
        e = [x for x in self.emitted if x["event"] == "unmanaged_bg"]
        self.assertEqual(len(e), 0)

    async def test_waiting_sessions_view(self):
        await self._sleep_exec("sess-w1", awaited=True)
        await self._sleep_exec("sess-w2", awaited=False)
        waiting = self.reg.waiting_sessions()
        self.assertIn("sess-w1", waiting)
        self.assertNotIn("sess-w2", waiting)


if __name__ == "__main__":
    unittest.main()
