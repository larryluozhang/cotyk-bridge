"""Managed Exec 单测（合同第 5 条）。

python3 -m pytest tests/test_execution_registry.py

覆盖：后台 pytest→完成→结果交接；卡死→超时告警不无限等；
残留非 awaited 进程→不阻止完成；桥重启→执行找回或显式标记丢失；
幂等（上报/退出事件只发一次）。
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
_TMP = tempfile.mkdtemp(prefix="managed-exec-test-")
os.environ.setdefault("CLAUDE_BRIDGE_DIR", _TMP)  # 必须在 bridge.config 求值前

from bridge import execution_registry as er  # noqa: E402


def _make_registry(tmp: str) -> er.ExecutionRegistry:
    return er.ExecutionRegistry(executions_file=Path(tmp) / "executions.json",
                                results_dir=Path(tmp) / "results")


class ManagedExecTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mexec-")
        self.reg = _make_registry(self.tmp)
        self.emitted: list[dict] = []
        # 截获事件上报（audit/ws 副作用替换为收集器）
        self.reg._emit = self._capture

    async def _capture(self, rec, event, payload):
        self.emitted.append({"event": event, "payload": payload,
                             "execution_id": rec.get("execution_id", "")})

    async def _await_done(self, eid: str, timeout: float = 10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            rec = self.reg.get(eid)
            if rec and rec["status"] not in ("queued", "running"):
                return rec
            await asyncio.sleep(0.05)
        self.fail(f"execution {eid} 未在 {timeout}s 内结束")

    # 1. 后台 pytest → 完成 → 结果交接
    async def test_background_pytest_completes_and_hands_off_result(self):
        rec = await self.reg.start(
            f"{sys.executable} -c \"print('pytest: 3 passed')\"",
            session_id="sess-1", awaited=True)
        done = await self._await_done(rec["execution_id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["exit_code"], 0)
        result = self.reg.read_result(rec["execution_id"])
        self.assertIsNotNone(result)
        self.assertIn("3 passed", result["output"])
        self.assertTrue(Path(done["result_ref"]).exists())
        # 退出事件只发一次
        exits = [e for e in self.emitted if e["event"] == "execution_exited"]
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0]["execution_id"], rec["execution_id"])

    async def test_exit_event_emitted_only_once_under_repeated_hooks(self):
        rec = await self.reg.start(
            f"{sys.executable} -c \"print('ok')\"", session_id="sess-once")
        done = await self._await_done(rec["execution_id"])
        # 再次触发完成路径（重复钩子/重试）：退出事件不得重发
        await self.reg.on_turn_done("sess-once")
        exits = [e for e in self.emitted if e["event"] == "execution_exited"]
        self.assertEqual(len(exits), 1)

    # 2. 卡死 → 超时告警，不无限等
    async def test_stuck_pytest_times_out_with_warning_not_infinite_wait(self):
        rec = await self.reg.start(
            f"{sys.executable} -c \"import time; time.sleep(60)\"",
            session_id="sess-stuck", awaited=True,
            max_runtime_s=0, no_output_timeout_s=1)
        # 无输出 1s 即触发告警
        await asyncio.sleep(1.5)
        await self.reg._reaper_tick()
        warns = [e for e in self.emitted if e["event"] == "execution_no_output_timeout"]
        self.assertEqual(len(warns), 1)
        # turn 收尾：awaited 卡死进程 → 上报 turn_completed_with_running_execution
        verdict = await self.reg.on_turn_done("sess-stuck")
        self.assertFalse(verdict["completed"])
        self.assertTrue(verdict["reported"])
        e = [x for x in self.emitted
             if x["event"] == "turn_completed_with_running_execution"]
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0]["payload"]["task"], "sess-stuck")
        self.assertEqual(e[0]["payload"]["executions"][0]["execution_id"],
                         rec["execution_id"])
        # 告警后再等仍不结束 → 判 stall 解除 awaited → 允许完成
        self.reg.get(rec["execution_id"])["last_output_at_epoch"] = \
            time.time() - (1 + er.STALL_AFTER_WARN_S + 1)
        await self.reg._reaper_tick()
        verdict2 = await self.reg.on_turn_done("sess-stuck")
        self.assertTrue(verdict2["completed"])
        await self.reg.cancel(rec["execution_id"])

    async def test_max_runtime_marks_timeout_without_killing(self):
        rec = await self.reg.start(
            f"{sys.executable} -c \"import time; time.sleep(60)\"",
            session_id="sess-max", awaited=True, max_runtime_s=1)
        await self._await_done(rec["execution_id"])
        done = self.reg.get(rec["execution_id"])
        self.assertEqual(done["status"], "failed")
        self.assertIsNone(done["exit_code"])
        self.assertFalse(done["awaited"])
        self.assertIn(er.TIMEOUT_WARN_SENT, er._event_kinds(done))
        warns = [e for e in self.emitted if e["event"] == "execution_timeout"]
        self.assertEqual(len(warns), 1)
        await self.reg.cancel(rec["execution_id"])

    # 3. 残留非 awaited 进程 → 不阻止完成
    async def test_leftover_non_awaited_process_does_not_block_completion(self):
        rec = await self.reg.start(
            f"{sys.executable} -c \"import time; time.sleep(30)\"",
            session_id="sess-leftover", awaited=False)
        verdict = await self.reg.on_turn_done("sess-leftover")
        self.assertTrue(verdict["completed"])
        self.assertEqual(verdict["awaited"], [])
        self.assertFalse([e for e in self.emitted
                          if e["event"] == "turn_completed_with_running_execution"])
        # 残留进程仍在跑（不杀），会话可完成
        self.assertEqual(self.reg.get(rec["execution_id"])["status"], "running")
        await self.reg.cancel(rec["execution_id"])

    async def test_turn_completed_with_running_execution_payload_shape(self):
        rec = await self.reg.start(
            f"{sys.executable} -c \"import time; time.sleep(30)\"",
            session_id="sess-payload", attempt_id="attempt-7",
            turn_id="turn-42", awaited=True)
        verdict = await self.reg.on_turn_done("sess-payload",
                                              turn_id="turn-42",
                                              attempt_id="attempt-7")
        self.assertFalse(verdict["completed"])
        e = [x for x in self.emitted
             if x["event"] == "turn_completed_with_running_execution"]
        self.assertEqual(len(e), 1)
        p = e[0]["payload"]
        self.assertEqual(p["task"], "sess-payload")
        self.assertEqual(p["attempt"], "attempt-7")
        self.assertEqual(p["turn"], "turn-42")
        self.assertEqual(p["executions"][0]["execution_id"], rec["execution_id"])
        # 幂等：同一 awaited 集合重复钩子不重复上报
        verdict2 = await self.reg.on_turn_done("sess-payload",
                                               turn_id="turn-42",
                                               attempt_id="attempt-7")
        self.assertTrue(verdict2.get("deduped"))
        e2 = [x for x in self.emitted
              if x["event"] == "turn_completed_with_running_execution"]
        self.assertEqual(len(e2), 1)
        await self.reg.cancel(rec["execution_id"])

    # 4. 桥重启 → 执行找回或显式标记丢失
    async def test_bridge_restart_recovers_alive_and_marks_lost(self):
        alive = await self.reg.start(
            f"{sys.executable} -c \"import time; time.sleep(30)\"",
            session_id="sess-alive", awaited=True)
        # 伪造一个 pid 已死的 running 记录（桥重启前崩掉）
        dead = dict(alive)
        dead.update({"execution_id": "exec-dead", "session_id": "sess-dead",
                     "pid": 99999999, "awaited": True})
        self.reg._executions["exec-dead"] = dead
        self.reg._persist()
        # 模拟重启：新 registry 实例读同一文件
        reg2 = _make_registry(self.tmp)
        report = reg2.recover()
        self.assertIn(alive["execution_id"], report["relinked"])
        self.assertIn("exec-dead", report["lost"])
        self.assertEqual(reg2.get("exec-dead")["status"], "lost")
        self.assertIn("bridge_restart_lost", er._event_kinds(reg2.get("exec-dead")))
        # 找回的执行仍可被 turn-end 钩子识别为 awaited
        self.assertEqual(reg2.awaited_count("sess-alive"), 1)
        await self.reg.cancel(alive["execution_id"])

    async def test_bridge_restart_does_not_recover_finished(self):
        rec = await self.reg.start(
            f"{sys.executable} -c \"print('done')\"", session_id="sess-fin")
        await self._await_done(rec["execution_id"])
        reg2 = _make_registry(self.tmp)
        report = reg2.recover()
        self.assertNotIn(rec["execution_id"], report["relinked"])
        self.assertNotIn(rec["execution_id"], report["lost"])

    # 5. 逃逸上报：unmanaged_bg 可见即标记，不杀
    async def test_unmanaged_escape_marked_not_killed(self):
        import subprocess as _sp
        # 独立会话派生一个脱离 turn 生命周期的进程（模拟 worker 裸用 & 的逃逸）
        esc = _sp.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                        stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
                        start_new_session=True)
        proc = type("ProcShim", (), {"pid": esc.pid, "terminate": esc.terminate,
                                     "wait": esc.wait})()
        self.assertTrue(er._pid_alive(esc.pid))
        rec = await self.reg.report_unmanaged(
            "sess-escape", esc.pid, "python -c 'import time; time.sleep(30)' &",
            reason="async_escape")
        self.assertTrue(rec["unmanaged"])
        self.assertEqual(rec["status"], "running")
        e = [x for x in self.emitted if x["event"] == "unmanaged_bg"]
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0]["payload"]["reason"], "async_escape")
        # 不杀：进程仍活
        self.assertTrue(er._pid_alive(esc.pid))
        esc.terminate()
        esc.wait()
        # 防止 GC 噪音：显式关闭管道
        esc.stdout and esc.stdout.close()
        esc.stderr and esc.stderr.close()

    def test_fingerprint_stable(self):
        self.assertEqual(er._fingerprint("pytest tests/"), er._fingerprint("pytest tests/"))
        self.assertNotEqual(er._fingerprint("pytest tests/"), er._fingerprint("pytest tests/unit"))


if __name__ == "__main__":
    unittest.main()
