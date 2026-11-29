"""Managed Exec：桥托管后台执行（executions 表 + 受管后台执行通道）。

正典（ChatGPT 评审）：任务完整性由明确 awaited 关系决定，不靠"模型自觉"。
今晚故障场景：worker turn 内后台 `pytest &`，turn 结束时桥必须确定性捕获
并上报 turn_completed_with_running_execution，而不是靠模型措辞判断。

三层：
1. execution 记录：execution_id（幂等键）、attempt/turn 归属、command 指纹、
   status（queued/running/completed/failed/cancelled/lost）、pid/进程引用、
   started_at/last_output_at/finished_at/exit_code/result_ref、
   超时（max_runtime_s）与无输出超时（no_output_timeout_s）策略、
   awaited（显式阻塞 turn 完成）、events（退出事件只发一次）。
2. 受管执行：worker 经桥启动长命令，桥监控生命周期、退出时采集结果；
   worker 裸用 &/nohup 的逃逸在桥侧可见即标记（不强行杀，unmanaged_bg 上报）。
3. Turn Ended 钩子：turn 收尾检查该会话未完成的 awaited executions——
   有 → 上报 turn_completed_with_running_execution，会话进等待态；
   无 → 允许完成（残留非 awaited 进程不阻止完成）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .config import BRIDGE_DIR

EXECUTIONS_FILE = BRIDGE_DIR / "executions.json"
RESULTS_DIR = BRIDGE_DIR / "execution_results"

# events 里这些标记 = 该事件只发一次（幂等：上报/退出事件去重）
EXIT_REPORT_SENT = "execution_exited_sent"          # 进程退出事件已上报
NO_OUTPUT_WARN_SENT = "no_output_timeout_warned"    # 无输出超时告警已上报
TIMEOUT_WARN_SENT = "runtime_timeout_marked"        # 整体超时已标记
TURN_END_REPORT_SENT = "turn_end_reported"          # turn_completed_with_running_execution 已上报

STATUS_SET = ("queued", "running", "completed", "failed", "cancelled", "lost")

DEFAULT_MAX_RUNTIME_S = 0              # 0 = 不限整体时长
DEFAULT_NO_OUTPUT_TIMEOUT_S = 900      # 15min 无输出默认告警阈值（卡死 pytest 不无限等）
STALL_AFTER_WARN_S = 300               # 无输出告警后再 5min 仍不结束 → 判 stall，解除 awaited
REAPER_INTERVAL_S = 5
MAX_RESULT_BYTES = 1_000_000

ASYNC_ESCAPE_MARKERS = ("&", "nohup", "disown", "setsid")


def _utc(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(),
                                  timezone.utc).isoformat()


def _fingerprint(command: str) -> str:
    return hashlib.sha256(command.encode()).hexdigest()[:16]


def _event_kinds(rec: dict) -> set:
    return {e.get("kind") for e in (rec.get("events") or [])}


def _mark(rec: dict, kind: str, detail: dict | None = None) -> None:
    rec.setdefault("events", []).append(
        {"ts": _utc(), "kind": kind, "detail": detail or {}})
    rec["events"] = rec["events"][-50:]


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # 存在但无权发信号
    except OSError:
        return False


class ExecutionRegistry:
    """execution 记录表 + 受管执行运行时（bridge 进程内单例）。"""

    def __init__(self, executions_file=None, results_dir=None):
        self._file = Path(executions_file) if executions_file else EXECUTIONS_FILE
        self._results_dir = Path(results_dir) if results_dir else RESULTS_DIR
        self._executions: dict[str, dict] = {}
        self._monitors: dict[str, asyncio.Task] = {}
        self._reaper_task: asyncio.Task | None = None
        self._load()

    # ---------- 持久化 ----------
    def _load(self) -> None:
        try:
            raw = json.loads(self._file.read_text())
            for rec in (raw or {}).get("executions", []) or []:
                eid = (rec or {}).get("execution_id")
                if eid:
                    self._executions[eid] = rec
        except (OSError, json.JSONDecodeError, TypeError, AttributeError):
            pass

    def _persist(self) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(self._file.suffix + ".tmp")
        tmp.write_text(json.dumps(
            {"executions": list(self._executions.values())}, ensure_ascii=False))
        os.replace(tmp, self._file)

    # ---------- 查询 ----------
    def get(self, execution_id: str) -> dict | None:
        return self._executions.get(execution_id)

    def list(self, session_id: str | None = None,
             status: str | list[str] | None = None) -> list[dict]:
        out = []
        for rec in self._executions.values():
            if session_id and rec.get("session_id") != session_id:
                continue
            if status:
                wanted = [status] if isinstance(status, str) else status
                if rec.get("status") not in wanted:
                    continue
            out.append(rec)
        return sorted(out, key=lambda r: r.get("started_at") or "")

    def unfinished(self, session_id: str | None = None,
                   attempt_id: str | None = None,
                   turn_id: str | None = None,
                   awaited_only: bool = False,
                   statuses: tuple = ("queued", "running")) -> list[dict]:
        out = []
        for rec in self._executions.values():
            if rec.get("status") not in statuses:
                continue
            if session_id and rec.get("session_id") != session_id:
                continue
            if attempt_id and rec.get("attempt_id") != attempt_id:
                continue
            if turn_id and rec.get("turn_id") != turn_id:
                continue
            if awaited_only and not rec.get("awaited"):
                continue
            out.append(rec)
        return out

    def waiting_sessions(self) -> dict[str, list[str]]:
        """等待态会话 → 其未完成的 awaited execution_id 列表。"""
        out: dict[str, list[str]] = {}
        for rec in self.unfinished(awaited_only=True):
            out.setdefault(rec["session_id"], []).append(rec["execution_id"])
        return out

    def awaited_count(self, session_id: str) -> int:
        return len(self.unfinished(session_id, awaited_only=True))

    # ---------- 受管执行（Managed Exec 通道） ----------
    async def start(self, command: str, *, session_id: str, cwd: str = "",
                    attempt_id: str = "", turn_id: str = "",
                    awaited: bool = False, env: dict | None = None,
                    max_runtime_s: int = DEFAULT_MAX_RUNTIME_S,
                    no_output_timeout_s: int = DEFAULT_NO_OUTPUT_TIMEOUT_S,
                    execution_id: str = "") -> dict:
        """worker 经桥启动长命令：桥监控生命周期，退出时采集结果。

        execution_id 可由调用方指定（幂等键）：重试时返回已有记录，不重复启动。
        """
        eid = execution_id or uuid.uuid4().hex
        now = time.time()
        rec = {
            "execution_id": eid,
            "session_id": session_id,
            "attempt_id": attempt_id,
            "turn_id": turn_id,
            "command": command,
            "command_fingerprint": _fingerprint(command),
            "managed": True,
            "awaited": bool(awaited),
            "status": "running",
            "pid": None,
            "started_at": _utc(now),
            "started_at_epoch": now,
            "last_output_at_epoch": now,
            "finished_at": "",
            "exit_code": None,
            "result_ref": "",
            "max_runtime_s": int(max_runtime_s or 0),
            "no_output_timeout_s": int(no_output_timeout_s or 0),
            "events": [],
        }
        self._executions[eid] = rec
        self._persist()
        try:
            from .ledger_token import scrub_credentials_env
            proc = await asyncio.create_subprocess_shell(
            command,
            cwd=cwd or None,
            env={**scrub_credentials_env(), **(env or {})},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        except OSError as e:
            # 启动失败（命令不存在/权限）→ 显式标 failed，不悬挂 running
            rec["status"] = "failed"
            rec["exit_code"] = None
            rec["finished_at"] = _utc()
            rec["spawn_error"] = str(e)
            self._persist()
            return rec
        rec["pid"] = proc.pid
        self._persist()
        self._monitors[eid] = asyncio.create_task(self._monitor(eid, proc))
        return rec

    async def _monitor(self, eid: str, proc: asyncio.subprocess.Process) -> None:
        """桥侧监控：退出采集结果；整体超时标记不杀；退出事件只发一次。"""
        rec = self._executions.get(eid)
        if rec is None:
            return
        output = bytearray()

        async def _drain():
            assert proc.stdout
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                rec["last_output_at_epoch"] = time.time()
                if len(output) < MAX_RESULT_BYTES:
                    output.extend(chunk[:MAX_RESULT_BYTES - len(output)])

        drain = asyncio.create_task(_drain())
        try:
            limit = rec.get("max_runtime_s") or 0
            try:
                await asyncio.wait_for(proc.wait(), timeout=limit if limit > 0 else None)
            except asyncio.TimeoutError:
                # 超时策略：标记 timeout 并解除 awaited（不杀进程，与逃逸同原则），
                # 但不无限等——后续由 no-output reaper 收尾，结果交接走
                # turn_completed_with_running_execution 上报通道。
                if TIMEOUT_WARN_SENT not in _event_kinds(rec):
                    _mark(rec, TIMEOUT_WARN_SENT, {"max_runtime_s": limit})
                    self._persist()
                    await self._emit(rec, "execution_timeout", {
                        "execution_id": eid, "session_id": rec["session_id"],
                        "max_runtime_s": limit,
                        "note": "整体超时，标记不杀进程，解除 awaited"})
                rec["awaited"] = False
                rec["status"] = "failed"
                rec["exit_code"] = None
                rec["finished_at"] = _utc()
                self._persist()
                # 继续等真实退出以采集结果（不阻塞 turn），失败也无妨
                try:
                    await asyncio.wait_for(proc.wait(), timeout=STALL_AFTER_WARN_S)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                        await proc.wait()
                    except ProcessLookupError:
                        pass
            await drain
            exit_code = proc.returncode
            truncated = len(output) >= MAX_RESULT_BYTES
            ref = self._write_result(rec, bytes(output), truncated, exit_code)
            if rec.get("status") not in ("cancelled", "failed"):
                rec["status"] = "completed" if exit_code == 0 else "failed"
            rec["exit_code"] = exit_code
            rec["result_ref"] = ref
            if not rec.get("finished_at"):
                rec["finished_at"] = _utc()
            # 进程退出事件只发一次（幂等键：EXIT_REPORT_SENT）
            if EXIT_REPORT_SENT not in _event_kinds(rec):
                _mark(rec, EXIT_REPORT_SENT, {"exit_code": exit_code})
                self._persist()
                await self._emit(rec, "execution_exited", {
                    "execution_id": eid, "session_id": rec["session_id"],
                    "status": rec["status"], "exit_code": exit_code,
                    "result_ref": ref, "awaited": rec.get("awaited", False),
                })
            else:
                self._persist()
        except asyncio.CancelledError:
            raise
        except Exception:
            # 监控循环自身异常不得吞掉 execution（桥侧可见性优先）
            if rec.get("status") == "running":
                rec["status"] = "failed"
                rec["finished_at"] = _utc()
                self._persist()
        finally:
            self._monitors.pop(eid, None)

    def _write_result(self, rec: dict, data: bytes, truncated: bool,
                      exit_code: int | None) -> str:
        self._results_dir.mkdir(parents=True, exist_ok=True)
        path = self._results_dir / f"{rec['execution_id']}.json"
        path.write_text(json.dumps({
            "execution_id": rec["execution_id"],
            "command": rec["command"],
            "exit_code": exit_code,
            "finished_at": rec.get("finished_at") or _utc(),
            "truncated": truncated,
            "output": data.decode(errors="replace"),
        }, ensure_ascii=False))
        return str(path)

    def read_result(self, execution_id: str) -> dict | None:
        rec = self._executions.get(execution_id)
        if not rec or not rec.get("result_ref"):
            return None
        try:
            return json.loads(Path(rec["result_ref"]).read_text())
        except (OSError, json.JSONDecodeError):
            return None

    async def cancel(self, execution_id: str) -> dict | None:
        rec = self._executions.get(execution_id)
        if not rec or rec["status"] not in ("queued", "running"):
            return rec
        pid = rec.get("pid")
        if pid:
            try:
                os.kill(pid, 15)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        task = self._monitors.get(execution_id)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        rec["status"] = "cancelled"
        rec["finished_at"] = _utc()
        self._persist()
        return rec

    # ---------- 事件上报（audit JSONL + ws meta；调用方负责幂等去重） ----------
    async def _emit(self, rec: dict, event: str, payload: dict) -> None:
        entry = {"ts": _utc(), "event": event,
                 "attempt_id": rec.get("attempt_id", ""),
                 "turn_id": rec.get("turn_id", ""),
                 "execution_id": rec.get("execution_id", ""), **payload}
        try:
            from . import audit
            audit.log_event(event=event, endpoint="managed_exec",
                            summary=f"{event} {rec.get('execution_id', '')[:8]}",
                            **{k: v for k, v in payload.items()
                               if isinstance(v, (str, int, bool))})
        except Exception:
            pass
        try:
            from .ws import hub
            await hub.broadcast_meta(rec["session_id"], {"managed_exec": entry})
        except Exception:
            pass

    async def report_unmanaged(self, session_id: str, pid: int, cmdline: str,
                               turn_id: str = "", attempt_id: str = "",
                               reason: str = "unmanaged_bg") -> dict:
        """worker 裸用 &/nohup 的逃逸：桥侧可见即标记上报，不强行杀。"""
        eid = f"unmanaged-{session_id}-{pid}-{int(time.time())}"
        rec = {
            "execution_id": eid,
            "session_id": session_id,
            "attempt_id": attempt_id,
            "turn_id": turn_id,
            "command": cmdline,
            "command_fingerprint": _fingerprint(cmdline),
            "managed": False,
            "awaited": False,
            "status": "running",
            "pid": pid,
            "started_at": _utc(),
            "started_at_epoch": time.time(),
            "last_output_at_epoch": time.time(),
            "finished_at": "",
            "exit_code": None,
            "result_ref": "",
            "max_runtime_s": 0,
            "no_output_timeout_s": 0,
            "unmanaged": True,
            "unmanaged_reason": reason,
            "events": [],
        }
        self._executions[eid] = rec
        _mark(rec, "unmanaged_bg_reported", {"reason": reason})
        self._persist()
        await self._emit(rec, "unmanaged_bg", {
            "execution_id": eid, "session_id": session_id, "pid": pid,
            "reason": reason, "command": cmdline[:200]})
        return rec

    # ---------- Turn Ended 钩子 ----------
    async def on_turn_done(self, session_id: str, turn_id: str = "",
                           attempt_id: str = "") -> dict:
        """turn 收尾：检查该会话未完成的 awaited executions。

        有 → 上报 turn_completed_with_running_execution（{task,attempt,turn,execution}），
             会话进等待态而非"完成"；同一批 awaited 集合只上报一次（幂等）。
        无 → 允许完成（残留非 awaited 进程不阻止完成）。
        """
        pending = self.unfinished(session_id, awaited_only=True)
        if not pending:
            return {"completed": True, "awaited": [], "reported": False}
        # 幂等：本 turn 对同一 awaited 集合只上报一次（turn 重试/重复钩子不重复发）
        fingerprint_set = sorted(r["execution_id"] for r in pending)
        for rec in pending:
            kinds = _event_kinds(rec)
            if TURN_END_REPORT_SENT in kinds:
                continue
        already = any(TURN_END_REPORT_SENT in _event_kinds(r) and
                      set((r.get("events")[-1].get("detail") or {})
                          .get("turn_fingerprint", [])) == set(fingerprint_set)
                      for r in pending if r.get("events"))
        payload = {
            "task": session_id,
            "attempt": attempt_id or "",
            "turn": turn_id or "",
            "executions": [{
                "execution_id": r["execution_id"],
                "status": r["status"],
                "command_fingerprint": r["command_fingerprint"],
                "started_at": r["started_at"],
                "awaited": r.get("awaited", False),
            } for r in pending],
        }
        if already:
            return {"completed": False, "awaited": fingerprint_set,
                    "reported": False, "deduped": True}
        for rec in pending:
            _mark(rec, TURN_END_REPORT_SENT, {"turn_fingerprint": fingerprint_set})
        self._persist()
        await self._emit({"session_id": session_id, "attempt_id": attempt_id,
                          "turn_id": turn_id},
                         "turn_completed_with_running_execution", payload)
        return {"completed": False, "awaited": fingerprint_set, "reported": True}

    # ---------- 超时哨兵（卡死 → 告警不无限等） ----------
    def start_reaper(self) -> None:
        if not self._reaper_task or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reaper_loop())

    async def _reaper_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(REAPER_INTERVAL_S)
                await self._reaper_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # 哨兵不得退出

    async def _reaper_tick(self) -> None:
        now = time.time()
        for rec in list(self._executions.values()):
            if rec.get("status") != "running":
                continue
            limit = rec.get("no_output_timeout_s") or 0
            if limit <= 0:
                continue
            silent = now - (rec.get("last_output_at_epoch") or now)
            if silent < limit:
                continue
            kinds = _event_kinds(rec)
            if NO_OUTPUT_WARN_SENT not in kinds:
                _mark(rec, NO_OUTPUT_WARN_SENT, {"silent_secs": int(silent)})
                self._persist()
                await self._emit(rec, "execution_no_output_timeout", {
                    "execution_id": rec["execution_id"],
                    "session_id": rec["session_id"],
                    "no_output_timeout_s": limit, "silent_secs": int(silent),
                    "note": "无输出超时告警，不无限等待"})
            elif (rec.get("awaited")
                  and EXIT_REPORT_SENT not in kinds
                  and NO_OUTPUT_WARN_SENT in kinds
                  and silent >= limit + STALL_AFTER_WARN_S):
                # 告警后再等仍不结束 → 判 stall：解除 awaited，允许会话完成
                rec["awaited"] = False
                _mark(rec, "no_output_stall_marked", {"silent_secs": int(silent)})
                self._persist()
                await self._emit(rec, "execution_no_output_stall", {
                    "execution_id": rec["execution_id"],
                    "session_id": rec["session_id"],
                    "silent_secs": int(silent),
                    "note": "判 stall，解除 awaited，不杀进程"})

    # ---------- 桥重启：执行找回或显式标记丢失 ----------
    def recover(self) -> dict:
        """启动恢复：running 且 pid 存活 → relinked（继续无输出哨兵）；
        pid 已死且无法采集退出码 → 显式标 lost。非 awaited 残留不受理。"""
        report = {"relinked": [], "lost": []}
        for rec in self._executions.values():
            if rec.get("status") != "running":
                continue
            if _pid_alive(rec.get("pid")):
                report["relinked"].append(rec["execution_id"])
                continue
            rec["status"] = "lost"
            rec["exit_code"] = None
            rec["finished_at"] = _utc()
            _mark(rec, "bridge_restart_lost", {"pid": rec.get("pid") or "unknown"})
            report["lost"].append(rec["execution_id"])
        if report["relinked"] or report["lost"]:
            self._persist()
        return report

    # ---------- 逃逸扫描：ppid 归属 session 主进程的异步后代 ----------
    def scan_unmanaged(self, session_id: str, session_pid: int | None,
                       attempt_id: str = "", turn_id: str = "") -> list[dict]:
        """ps 扫 session 主进程后代：命令行带异步逃逸标记且 pid 不在册
        → 记录新出现的 unmanaged_bg 候选（由调用方 await 上报）。"""
        if not session_pid:
            return []
        registered = {r.get("pid") for r in self._executions.values() if r.get("pid")}
        known_unmanaged = {r.get("pid") for r in self._executions.values()
                           if r.get("unmanaged")}
        try:
            out = subprocess.run(["ps", "-eo", "pid=,ppid=,command="],
                                 capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            return []
        children: dict[int, list[tuple[int, str]]] = {}
        for line in out.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            try:
                pid, ppid = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            children.setdefault(ppid, []).append((pid, parts[2]))
        seen: set[int] = set()
        descendants: set[int] = set()
        frontier = [session_pid]
        while frontier:
            pid = frontier.pop()
            if pid in seen:
                continue
            seen.add(pid)
            for cpid, _ in children.get(pid, []):
                if cpid not in descendants:
                    descendants.add(cpid)
                    frontier.append(cpid)
        found = []
        for pid in sorted(descendants):
            if pid in registered or pid in known_unmanaged:
                continue
            cmdline = next((c for p, c in children.get(pid, []) if p == pid), "")
            if not cmdline:
                continue
            if any(m in cmdline for m in ASYNC_ESCAPE_MARKERS):
                found.append({"session_id": session_id, "pid": pid,
                              "command": cmdline[:300],
                              "attempt_id": attempt_id, "turn_id": turn_id})
        return found


registry = ExecutionRegistry()
