"""ClaudeSession：每活跃会话一个 claude CLI 长驻进程（stream-json 双向）。

spawn 形态：
  claude -p --output-format stream-json --input-format stream-json --verbose \
         --include-partial-messages [--resume <sid>] [--permission-mode <m>] [--model <m>]
stdin 注入：{"type":"user","message":{"role":"user","content":[...]}}
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import session_meta
from .claude_subagents import ClaudeSubagentTracker
from .jsonl_store import find_session_file, session_cwd
from .translate import Translator, summarize_input

def _default_claude_bin() -> str:
    """claude 可执行解析：VSCode 扩展内嵌 CLI（按版本目录取最新）→
    原生安装器路径（~/.local/bin，Windows install.ps1 同款）→ PATH。
    Windows 修正（2026-11-27 X1 首装实证 WinError 2）：二进制名须带
    .exe，且 CreateProcess 不查 PATHEXT，裸 "claude" 必失败。"""
    import glob
    import shutil
    import sys
    exe = "claude.exe" if sys.platform == "win32" else "claude"
    cands = sorted(glob.glob(str(
        Path.home() / ".vscode/extensions/anthropic.claude-code-*"
        / "resources/native-binary" / exe)))
    if cands:
        return cands[-1]
    local = Path.home() / ".local" / "bin" / exe
    if local.exists():
        return str(local)
    return shutil.which("claude") or "claude"


CLAUDE_BIN = os.environ.get("CLAUDE_BIN", _default_claude_bin())

PERMISSION_MODE_MAP = {"manual": "default", "auto": "bypassPermissions"}

# yolo 的映射随 CLI 版本：>= 2.1.111 有原生 auto 模式（分类器审核常规操作，语义与 kimi 的
# Ask When Needed 对齐）；更老版本回退 acceptEdits（只自动接受文件编辑）
_CLAUDE_HAS_AUTO: bool | None = None


def claude_has_auto_mode() -> bool:
    """惰性探测一次 CLI 版本并缓存（-v 输出形如 2.1.195 (Claude Code)）。"""
    global _CLAUDE_HAS_AUTO
    if _CLAUDE_HAS_AUTO is None:
        import re
        import subprocess
        try:
            out = subprocess.run([CLAUDE_BIN, "-v"], capture_output=True,
                                 text=True, timeout=10).stdout
            m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
            _CLAUDE_HAS_AUTO = bool(m) and tuple(map(int, m.groups())) >= (2, 1, 111)
        except Exception:
            _CLAUDE_HAS_AUTO = False
    return _CLAUDE_HAS_AUTO


def map_permission_mode(permission_mode: str) -> str:
    if permission_mode == "yolo":
        return "auto" if claude_has_auto_mode() else "acceptEdits"
    return PERMISSION_MODE_MAP.get(permission_mode, "default")

APPROVAL_TIMEOUT = 600  # 审批/问答 pending 超时自动 deny（防进程悬挂）


class ClaudeSession:
    def __init__(self, session_id: str, hub):
        self.session_id = session_id
        self.hub = hub                      # WsHub：广播 ops/meta/work_changed
        self.proc: asyncio.subprocess.Process | None = None
        self.subagent_tracker = ClaudeSubagentTracker(session_id)
        self.translator = Translator(subagent_tracker=self.subagent_tracker)
        self._subagent_poll_task: asyncio.Task | None = None
        self.queue: list[dict] = []         # [{prompt_id, content, created_at, ...}]
        self.active: dict | None = None
        self.busy = False
        self.last_touch = time.time()
        self._reader_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        # M3：审批/问答 pending。approval_id/question_id → {fut, ...展示字段}
        self.pending_approvals: dict[str, dict] = {}
        self.pending_questions: dict[str, dict] = {}
        # 存活进程 spawn 时的配置（model, permission_mode, plan_mode），用于配置变更时重建
        self._proc_config: tuple | None = None

    # ---------- 进程生命周期 ----------
    async def ensure_proc(self, model: str = "", permission_mode: str = "manual",
                          plan_mode: bool = False) -> None:
        cfg = (model, permission_mode, plan_mode)
        if self.proc and self.proc.returncode is None:
            if self._proc_config == cfg:
                return
            # 模式/模型切换对存活进程不生效（--permission-mode 只在 spawn 时传入）：
            # 停掉重建，有 jsonl 历史走 --resume 接续
            await self.stop()
        meta = session_meta.get(self.session_id)
        # E1 worktree：worktree 模式进程 cwd = worktree 路径（bridge 钉死，CLI 不可自选）；
        # meta cwd 缺失（磁盘扫描建档的老会话）时从 jsonl 记录补全并持久化；
        # 空 cwd 兜底家目录会让 CLI 的 --resume 在项目目录找不到会话，消息静默丢失
        wt = meta["worktree_path"] if meta["worktree_state"] == "ready" else ""
        cwd = wt or meta["cwd"] or session_cwd(self.session_id) or str(Path.home())
        if not wt and not meta["cwd"] and cwd != str(Path.home()):
            session_meta.update(self.session_id, cwd=cwd)
        args = [CLAUDE_BIN, "-p",
                "--output-format", "stream-json",
                "--input-format", "stream-json",
                "--verbose", "--include-partial-messages"]
        if find_session_file(self.session_id):
            args += ["--resume", self.session_id]
        else:
            args += ["--session-id", self.session_id]  # 钉住 id：bridge 会话 = jsonl 文件名
        mode = "plan" if plan_mode else map_permission_mode(permission_mode)
        args += ["--permission-mode", mode,
                 "--permission-prompt-tool", "stdio"]  # canUseTool 走 control 协议
        if model:
            args += ["--model", model.split("/")[-1]]
        from .cred_sync import spawn_cli_env
        self.proc = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, env=spawn_cli_env(),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,  # 接管子落日志（原 DEVNULL，异常静默无从排查）
            limit=16 * 1024 * 1024,  # asyncio 流默认行上限 64KB：stream-json 单行（大工具输出）可远超，
                                     # 超限 readline 抛 ValueError 炸掉 _reader 且进程泄漏（实测反复"自己停止工作"）
        )
        self._proc_config = cfg
        self._reader_task = asyncio.create_task(self._reader())
        self._stderr_task = asyncio.create_task(self._stderr_drain())

    async def _stderr_drain(self) -> None:
        """CLI stderr 逐行落 bridge 日志（resume 失败等错误在这里可见）。"""
        assert self.proc and self.proc.stderr
        try:
            async for line in self.proc.stderr:
                print(f"[claude-stderr {self.session_id[:8]}]",
                      line.decode(errors="replace").rstrip(), flush=True)
        except Exception:
            pass

    async def stop(self) -> None:
        if self._subagent_poll_task is not None and not self._subagent_poll_task.done():
            self._subagent_poll_task.cancel()
        self._subagent_poll_task = None
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.proc = None

    def _ensure_subagent_polling(self) -> None:
        """异步子代理在父 turn 结束后仍继续跑：起轻量后台轮询直至完成。"""
        if not self.subagent_tracker.has_running():
            return
        if self._subagent_poll_task is not None and not self._subagent_poll_task.done():
            return
        self._subagent_poll_task = asyncio.create_task(self._poll_subagents())

    async def _poll_subagents(self) -> None:
        try:
            while self.subagent_tracker.has_running():
                ops = self.subagent_tracker.poll()
                if ops:
                    await self.hub.broadcast_ops(self.session_id, ops)
                if self.subagent_tracker.has_running():
                    await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            pass
        except Exception:
            import logging
            logging.getLogger("uvicorn").exception(
                "claude subagent poll failed: %s", self.session_id)

    # ---------- 发送 ----------
    async def send(self, content: list[dict], model: str, plan_mode: bool,
                   permission_mode: str) -> str:
        """返回 running / queued。"""
        self.last_touch = time.time()
        async with self._lock:
            if self.busy:
                self.queue.append({"prompt_id": uuid.uuid4().hex,
                                   "content": content,
                                   "created_at": datetime.now(timezone.utc).isoformat(),
                                   "model": model, "plan_mode": plan_mode,
                                   "permission_mode": permission_mode})
                return "queued"
            await self.ensure_proc(model, permission_mode, plan_mode)
            await self._inject({"type": "user",
                                "message": {"role": "user", "content": content}})
            self.active = {"content": content,
                           "created_at": datetime.now(timezone.utc).isoformat()}
            self.busy = True
            await self.hub.work_changed(self.session_id, True)
            return "running"

    async def steer(self, prompt_ids: list[str]) -> tuple[list[str], str]:
        async with self._lock:
            if (not self.busy or self.active is None or not self.proc
                    or self.proc.returncode is not None):
                return [], "no active turn to steer"
            by_id = {q["prompt_id"]: q for q in self.queue}
            requested_ids = list(dict.fromkeys(prompt_ids))
            missing = [pid for pid in requested_ids if pid not in by_id]
            if missing:
                return [], "queued prompt(s) not found: " + ", ".join(missing)
            steered = []
            for pid in requested_ids:
                prompt = by_id[pid]
                try:
                    await self._inject({"type": "user", "message": {
                        "role": "user", "content": prompt["content"]}})
                except (BrokenPipeError, ConnectionResetError) as e:
                    msg = f"failed to inject prompt into active turn: {e}"
                    if steered:
                        msg += "; already steered: " + ", ".join(steered)
                    return steered, msg
                self.queue.remove(prompt)
                steered.append(pid)
            return steered, ""

    async def _inject(self, obj: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False).encode() + b"\n")
        await self.proc.stdin.drain()

    # ---------- 读取与分发 ----------
    async def _reader(self) -> None:
        assert self.proc and self.proc.stdout
        tap = os.environ.get("CLAUDE_BRIDGE_FRAME_TAP")  # 临时排障：每帧落盘
        try:
            async for line in self.proc.stdout:
                if tap:
                    with open(tap, "a") as f:
                        f.write(line.decode(errors="replace") if isinstance(line, bytes) else line)
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # M3：control 协议帧不进翻译器，独立任务处理（防阻塞读循环）
                if ev.get("type") == "control_request":
                    asyncio.create_task(self._handle_control(ev))
                    continue
                if ev.get("type") == "control_cancel_request":
                    self._cancel_control(ev.get("request_id", ""))
                    continue
                ops, metas = self.translator.feed(ev)
                if ops:
                    await self.hub.broadcast_ops(self.session_id, ops)
                for m in metas:
                    await self.hub.broadcast_meta(self.session_id, m)
                if ev.get("type") == "result":
                    await self._turn_done()
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        except Exception:
            import logging
            logging.getLogger("uvicorn").exception(
                "claude reader error: %s", self.session_id)
        finally:
            # 读循环异常退出（单行超限 ValueError 等）时进程往往仍卡在写管道上：
            # 必须终结旧进程再解除引用，否则每轮泄漏一个 claude 进程（实测 6 个同会话残留）
            leaked = self.proc
            self.proc = None
            if leaked and leaked.returncode is None:
                leaked.terminate()
                try:
                    await asyncio.wait_for(leaked.wait(), 5)
                except asyncio.TimeoutError:
                    leaked.kill()
            # 进程退出：清 busy，队列作废（与 kimi 语义一致：易失）
            if self.busy:
                self.busy = False
                self.active = None
                # turn 进行中进程就退了（resume 失败/异常崩溃等）：
                # 给 app 明确失败帧，不再静默丢消息
                await self.hub.broadcast_ops(self.session_id, [
                    {"op": "turn.upsert",
                     "turn": {"state": "failed",
                              "error": "Claude 进程异常退出，本轮消息未送达（详见 bridge 日志）"}}])
                await self.hub.work_changed(self.session_id, False)

    async def _turn_done(self) -> None:
        async with self._lock:
            self.active = None
            if self.queue:
                nxt = self.queue.pop(0)
                await self.ensure_proc(nxt.get("model", ""),
                                       nxt.get("permission_mode", "manual"),
                                       nxt.get("plan_mode", False))
                await self._inject({"type": "user",
                                    "message": {"role": "user", "content": nxt["content"]}})
                self.active = nxt
            else:
                self.busy = False
                # Managed Exec：turn 收尾检查未完成 awaited executions，
                # 有 → 上报 turn_completed_with_running_execution，会话进等待态
                try:
                    from . import execution_registry
                    verdict = await execution_registry.registry.on_turn_done(
                        self.session_id)
                    if verdict.get("awaited"):
                        self._awaiting_exec = verdict["awaited"]
                except Exception:
                    pass
                # Turn-end 审计钩子：交付声明三对照（声称交付+零提交→自动追投）
                try:
                    from . import turn_end_audit
                    await turn_end_audit.audit_turn_end(self.session_id)
                except Exception:
                    pass
                await self.hub.work_changed(self.session_id, False)
        # 无论是否有排队消息，异步子代理都需独立轮询直至 finished
        self._ensure_subagent_polling()

    def queue_state(self) -> dict:
        return {"queued": [{"prompt_id": q["prompt_id"], "content": q["content"],
                            "created_at": q["created_at"]} for q in self.queue],
                "active": self.active}

    # ---------- M3：审批 / 问答 / abort ----------
    async def _handle_control(self, ev: dict) -> None:
        """can_use_tool → approvals（AskUserQuestion → questions）；等 app 决策后回 control_response。"""
        rid = ev.get("request_id", "")
        req = ev.get("request") or {}
        if req.get("subtype") != "can_use_tool":
            # 未知子类型：放行默认拒绝，避免悬挂
            await self._respond(rid, {"behavior": "deny", "message": "unsupported control subtype"})
            return
        tool_name = req.get("tool_name", "")
        tool_input = req.get("input") or {}
        entry_id = uuid.uuid4().hex[:12]
        fut: asyncio.Future = asyncio.get_event_loop().create_future()

        if tool_name == "AskUserQuestion":
            questions = []
            for i, q in enumerate(tool_input.get("questions") or []):
                questions.append({
                    "id": f"q{i}",
                    "question": q.get("question", ""),
                    "header": q.get("header", ""),
                    "options": [{"id": f"q{i}o{j}", "label": o.get("label", ""),
                                 "description": o.get("description", "")}
                                for j, o in enumerate(q.get("options") or [])],
                    "allow_other": True,
                })
            self.pending_questions[entry_id] = {
                "fut": fut, "tool_input": tool_input,
                "question_id": entry_id, "questions": questions,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        else:
            self.pending_approvals[entry_id] = {
                "fut": fut, "tool_input": tool_input,
                "approval_id": entry_id, "tool_name": tool_name, "action": "execute",
                "tool_input_display": {"summary": summarize_input(tool_name, tool_input)},
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        try:
            await self.hub.broadcast_ops(self.session_id, [])  # 触发 WS 活跃（app 主要走轮询）
        except Exception:
            pass  # 广播失败不得杀死审批 handler（否则 fut 悬挂、turn 卡死，2026-11-20 实证）
        try:
            decision = await asyncio.wait_for(fut, APPROVAL_TIMEOUT)
        except asyncio.TimeoutError:
            decision = {"behavior": "deny", "message": "审批超时自动拒绝"}
        finally:
            self.pending_approvals.pop(entry_id, None)
            self.pending_questions.pop(entry_id, None)
        await self._respond(rid, decision)

    async def _respond(self, request_id: str, response: dict) -> None:
        if not self.proc or self.proc.returncode is not None:
            return
        await self._inject({"type": "control_response",
                            "response": {"request_id": request_id, "response": response}})

    def _cancel_control(self, request_id: str) -> None:
        for pending in (self.pending_approvals, self.pending_questions):
            for entry in pending.values():
                if entry.get("_rid") == request_id and not entry["fut"].done():
                    entry["fut"].set_result({"behavior": "deny", "message": "cancelled"})

    def decide_approval(self, approval_id: str, approved: bool) -> bool:
        entry = self.pending_approvals.get(approval_id)
        if not entry or entry["fut"].done():
            return False
        if approved:
            entry["fut"].set_result({"behavior": "allow", "updatedInput": entry["tool_input"]})
        else:
            entry["fut"].set_result({"behavior": "deny", "message": "用户拒绝"})
        return True

    def decide_question(self, question_id: str, answers: dict) -> bool:
        """answers: {"q0":{"kind":"single","option_id":"q0o0"}‖{"kind":"other",text}‖{"kind":"skipped"}}"""
        entry = self.pending_questions.get(question_id)
        if not entry or entry["fut"].done():
            return False
        result: dict[str, str] = {}
        for q in entry["questions"]:
            a = answers.get(q["id"])
            if not a:
                continue
            if a.get("kind") == "single":
                label = next((o["label"] for o in q["options"]
                              if o["id"] == a.get("option_id")), "")
                result[q["question"]] = label or "(无效选项)"
            elif a.get("kind") == "other":
                result[q["question"]] = a.get("text", "")
            else:
                result[q["question"]] = "用户跳过了此问题"
        updated = dict(entry["tool_input"])
        updated["answers"] = result
        entry["fut"].set_result({"behavior": "allow", "updatedInput": updated})
        return True

    async def interrupt(self) -> None:
        """abort：control interrupt + 兜底 terminate。"""
        if self.proc and self.proc.returncode is None:
            try:
                await self._inject({"type": "control_request",
                                    "request_id": uuid.uuid4().hex,
                                    "request": {"subtype": "interrupt"}})
            except (BrokenPipeError, ConnectionResetError):
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except asyncio.TimeoutError:
                await self.stop()
        self.busy = False
        self.active = None
        self.queue.clear()
        fin_ops = self.translator.flush_subagents()
        if fin_ops:
            await self.hub.broadcast_ops(self.session_id, fin_ops)
        await self.hub.broadcast_ops(
            self.session_id, [{"op": "turn.upsert", "turn": {"state": "cancelled"}}])
        await self.hub.work_changed(self.session_id, False)
