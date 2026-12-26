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
import logging
from datetime import datetime, timezone
from pathlib import Path

from . import session_meta
from .jsonl_store import find_session_file, session_cwd
from .translate import Translator, summarize_input

log = logging.getLogger("claude-proc")

# Wave 2B：长驻进程 /compact 总超时（秒）；测试可 monkeypatch。
# 外部 compact_drivers.run_claude_compact 亦会在 compact_drivers 模块层保留同名常量
# 并在调用时注入，兼容两侧 monkeypatch。
_CLAUDE_COMPACT_TIMEOUT_S = 180.0
_CLAUDE_COMPACT_TERM_WAIT_S = 5.0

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

_CLAUDE_KNOWN_TYPES = {
    "system", "assistant", "user", "result", "stream_event",
    "control_request", "control_response", "control_cancel_request", "ping",
}

APPROVAL_TIMEOUT = 600  # 审批/问答 pending 超时自动 deny（防进程悬挂）


from .compact_drivers import CompactOutcome


def _compact_err(code: str, message: str) -> dict:
    return {"code": code, "message": message, "providerCode": None}


def _compact_result_dict(source: dict) -> dict:
    """仅提取事件里真实存在的 token 统计，绝不编造。"""
    tokens_before = source.get("tokensBefore", source.get("tokens_before"))
    tokens_after = source.get("tokensAfter", source.get("tokens_after"))
    compacted = source.get("compactedCount", source.get("compacted_count"))
    for container_key in ("compact", "compaction", "metadata", "usage"):
        sub = source.get(container_key)
        if isinstance(sub, dict):
            if tokens_before is None:
                tokens_before = sub.get("tokensBefore", sub.get("tokens_before"))
            if tokens_after is None:
                tokens_after = sub.get("tokensAfter", sub.get("tokens_after"))
            if compacted is None:
                compacted = sub.get("compactedCount", sub.get("compacted_count"))
    if tokens_before is None and tokens_after is None and compacted is None:
        return {}
    return {"tokensBefore": tokens_before, "tokensAfter": tokens_after,
            "compactedCount": compacted}


class ClaudeCompactCollector:
    """Claude 长驻进程 `/compact` 栅栏收集器（由唯一 _reader 协程调用 feed）。

    铁律：
    - 本类绝不读取 proc.stdout（严格单 reader）；
    - `result` 只是指令消费完毕栅栏，`is_error:false` 不代表压缩成功；
    - 失败证据（compact_result=failed / compact_error / is_error=true）优先于成功证据；
    - 成功证据仅认 compact_result in ("success","succeeded") 或 compact_boundary；
    - 其余所有事件（system/init、assistant、user 等）一律消费隔离，不进聊天正文流。
    """

    def __init__(self) -> None:
        self.compact_failed_reason: str | None = None
        self.saw_success_evidence: bool = False
        self.saw_compacting: bool = False
        self.done_event: asyncio.Event = asyncio.Event()
        self.outcome: object | None = None
        self._feed_count: int = 0

    def _finish(self, outcome) -> bool:
        if self.outcome is None:
            self.outcome = outcome
        self.done_event.set()
        return True

    def mark_unknown(self, message: str):
        out = CompactOutcome(
            "unknown", _compact_err("compact.unknown_timeout", message))
        self.outcome = out
        self.done_event.set()
        return out

    def feed(self, ev: dict) -> bool:
        self._feed_count += 1
        etype = ev.get("type")
        subtype = ev.get("subtype")
        if etype == "system" and subtype == "status":
            compact_result = ev.get("compact_result")
            compact_error = ev.get("compact_error")
            if compact_result == "failed" or (isinstance(compact_error, str) and compact_error):
                self.compact_failed_reason = str(compact_error or "compaction failed")
            if compact_result in ("success", "succeeded"):
                self.saw_success_evidence = True
            if ev.get("status") == "compacting":
                self.saw_compacting = True
            return True

        if (etype == "system" and subtype == "compact_boundary") or etype == "compact_boundary":
            self.saw_success_evidence = True
            return True

        if etype == "result":
            if self.compact_failed_reason:
                low = self.compact_failed_reason.lower()
                if ("not enough messages to compact" in low
                        or "no messages to compact" in low):
                    code = "compact.no_work"
                else:
                    code = "provider.compaction_failed"
                return self._finish(CompactOutcome(
                    "failed", _compact_err(code, self.compact_failed_reason)))
            is_error = ev.get("is_error") is True
            sub_str = str(subtype or "")
            if is_error or sub_str.startswith("error"):
                msg = str(ev.get("result") or subtype or "claude compaction error")
                low = msg.lower()
                code = ("compact.no_work"
                        if ("not enough messages to compact" in low
                            or "no messages to compact" in low)
                        else "provider.compaction_failed")
                return self._finish(CompactOutcome("failed", _compact_err(code, msg)))
            if self.saw_success_evidence:
                return self._finish(CompactOutcome(
                    "succeeded", result=_compact_result_dict(ev)))
            # 兼容无 compact_error 但 result 文本直接带历史不足提示的形态
            res_text = str(ev.get("result") or "")
            if ("not enough messages to compact" in res_text.lower()
                    or "no messages to compact" in res_text.lower()):
                return self._finish(CompactOutcome(
                    "failed", _compact_err("compact.no_work", res_text)))
            return self._finish(CompactOutcome(
                "failed", _compact_err("compact.unconfirmed", "未确认上下文发生压缩")))

        # 其余所有事件（system/init、assistant 文本、user 等）全部隔离消费
        return True


class ClaudeSession:
    def __init__(self, session_id: str, hub):
        self.session_id = session_id
        self.hub = hub                      # WsHub：广播 ops/meta/work_changed
        self.proc: asyncio.subprocess.Process | None = None
        self.translator = Translator()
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
        # Wave 2B compact：operationBusy 与 turnBusy 分离；busy = turnBusy or operationBusy
        self.turn_busy = False
        self.operation_busy = False
        self._active_compact_collector: ClaudeCompactCollector | None = None
        self._active_compact_future: asyncio.Future | None = None
        # compact 串行锁：保证同一 session 同一时刻最多一个 compact 在跑；
        # 普通 prompt 与 compact 共用 self.queue（FIFO），执行顺序严格按提交先后。
        self._compact_lock = asyncio.Lock()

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
        collector = self._active_compact_collector
        if collector is not None and not collector.done_event.is_set():
            collector.mark_unknown("Claude 长驻进程已停止，压缩终态未确认")
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.proc = None

    # ---------- 发送 ----------
    async def send(self, content: list[dict], model: str, plan_mode: bool,
                   permission_mode: str) -> str:
        """返回 running / queued。

        Wave 2B：所有普通 prompt 统一进入 self.queue 由 _pump_next 按 FIFO 派发，
        与排在前面的 compact 严格按提交先后顺序执行，绝不插队。
        """
        self.last_touch = time.time()
        async with self._lock:
            idle_now = (
                self.active is None
                and not self.turn_busy
                and self._active_compact_collector is None
                and not self.operation_busy
                and not self.queue
            )
            self.queue.append({"prompt_id": uuid.uuid4().hex,
                               "content": content,
                               "created_at": datetime.now(timezone.utc).isoformat(),
                               "model": model, "plan_mode": plan_mode,
                               "permission_mode": permission_mode,
                               "kind": "prompt"})
        await self._pump_next()
        return "running" if idle_now else "queued"

    async def steer(self, prompt_ids: list[str]) -> tuple[list[str], str]:
        async with self._lock:
            if (not self.busy or self.active is None or not self.proc
                    or self.proc.returncode is not None
                    or self._active_compact_collector is not None):
                return [], "no active turn to steer"
            by_id = {}
            for q in self.queue:
                if q.get("kind") == "compact":
                    break  # compact 之后的 prompt 不可越过 compact 注入当前 turn
                by_id[q["prompt_id"]] = q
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
        reader_proc = self.proc
        tap = os.environ.get("CLAUDE_BRIDGE_FRAME_TAP")  # 临时排障：每帧落盘
        try:
            async for line in reader_proc.stdout:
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
                # Wave 2B 单 reader 分发：compact 活跃区间全部由 collector 隔离消费，
                # 绝不进 translator.feed，也不触发 _turn_done / frame.upsert / turn.upsert。
                collector = self._active_compact_collector
                if collector is not None:
                    collector.feed(ev)
                    continue
                event_type = ev.get("type")
                if event_type not in _CLAUDE_KNOWN_TYPES:
                    try:
                        from . import native_event_log
                        native_event_log.record_for_session(
                            self.session_id, f"claude:{event_type}", ev)
                    except Exception:
                        log.debug("claude native event archive failed", exc_info=True)
                ops, metas = self.translator.feed(ev)
                if ops:
                    await self.hub.broadcast_ops(self.session_id, ops)
                for m in metas:
                    await self.hub.broadcast_meta(self.session_id, m)
                if ev.get("type") == "result":
                    await self._turn_done()
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            # 读循环异常退出（单行超限 ValueError 等）时进程往往仍卡在写管道上：
            # 必须终结旧进程再解除引用，否则每轮泄漏一个 claude 进程（实测 6 个同会话残留）
            leaked = reader_proc
            owns_proc = self.proc is reader_proc
            if owns_proc:
                self.proc = None
            if leaked and leaked.returncode is None:
                leaked.terminate()
                try:
                    await asyncio.wait_for(leaked.wait(), 5)
                except asyncio.TimeoutError:
                    leaked.kill()
            # 进程在 result 栅栏前退出：唤醒活跃 compact collector 判 unknown（不假成功）
            collector = self._active_compact_collector
            compact_interrupted = collector is not None and not collector.done_event.is_set()
            if compact_interrupted:
                collector.mark_unknown("Claude 长驻进程在压缩完成前异常退出，终态未确认")
            # 进程退出：清 busy，队列作废（与 kimi 语义一致：易失）
            if owns_proc:
                had_turn_busy = self.turn_busy or (self.busy and not self.operation_busy)
                self.turn_busy = False
                if self.busy or compact_interrupted:
                    self.busy = False
                    self.active = None
                    self.operation_busy = False
                    # turn 进行中进程就退了（resume 失败/异常崩溃等）：
                    # 给 app 明确失败帧，不再静默丢消息；纯 compact 区间不伪造普通 turn 失败帧
                    if had_turn_busy:
                        await self.hub.broadcast_ops(self.session_id, [
                            {"op": "turn.upsert",
                             "turn": {"state": "failed",
                                      "error": "Claude 进程异常退出，本轮消息未送达（详见 bridge 日志）"}}])
                    await self.hub.work_changed(self.session_id, False)

    async def _turn_done(self) -> None:
        # 普通 turn 的 result 到达（compact 区间的 result 已被 collector 消费，不会走到这里）
        run_end_hooks = False
        async with self._lock:
            if self.active is None and not self.turn_busy and self.operation_busy:
                return
            self.active = None
            self.turn_busy = False
        await self._pump_next(run_turn_end_hooks=True)

    async def _pump_next(self, run_turn_end_hooks: bool = False,
                         finishing_collector=None) -> None:
        """FIFO 派发队首命令（self._lock 保护）。

        - 有活跃普通 turn（active / turn_busy）或活跃 compact（operation_busy /
          _active_compact_collector）时不派发；
        - 队首是 compact：占位 operation_busy，起 task 执行（_reader 不被阻塞）；
        - 队首是普通 prompt：ensure_proc + _inject 注入同一长驻进程 stdin；
        - 队列空且无活跃操作：busy=False 并广播 work_changed(False)。
        """
        became_idle = False
        dispatched_kind = None
        compact_item = None
        async with self._lock:
            if finishing_collector is not None and self._active_compact_collector is finishing_collector:
                # 收尾中的 collector 不阻塞队列推进（已收到 result 栅栏）
                pass
            if (self.active is not None or self.turn_busy
                    or (self._active_compact_collector is not None
                        and self._active_compact_collector is not finishing_collector)
                    or (self.operation_busy and finishing_collector is None)):
                return
            if finishing_collector is not None and self.operation_busy:
                # 暂时保持 operation_busy=True 直到本次泵送结束，防止中间态误报 idle
                pass
            while self.queue and self.queue[0].get("kind") == "compact":
                fut_c = self.queue[0].get("future")
                if fut_c is not None and fut_c.done():
                    self.queue.pop(0)  # 已取消/已完成的排队 compact 直接丢弃
                else:
                    break
            if not self.queue:
                self.busy = False
                became_idle = True
            else:
                nxt = self.queue.pop(0)
                if nxt.get("kind") == "compact":
                    self.operation_busy = True
                    self.busy = True
                    compact_item = nxt
                    self._active_compact_future = nxt["future"]
                    dispatched_kind = "compact"
                else:
                    await self.ensure_proc(nxt.get("model", ""),
                                           nxt.get("permission_mode", "manual"),
                                           nxt.get("plan_mode", False))
                    await self._inject({"type": "user",
                                        "message": {"role": "user", "content": nxt["content"]}})
                    self.active = {"content": nxt["content"],
                                   "created_at": nxt.get("created_at")
                                   or datetime.now(timezone.utc).isoformat()}
                    self.turn_busy = True
                    self.busy = True
                    dispatched_kind = "prompt"
            if finishing_collector is not None and self._active_compact_collector is finishing_collector:
                # 下一个 prompt 已写入 stdin（或队列为空确定无新输入）后原子解绑，
                # 保证旧 compact 尾帧不会漏进 translator，新 turn 帧也不会被误吞。
                self._active_compact_collector = None
            if self._active_compact_collector is None:
                self.operation_busy = False
            self.busy = bool(self.turn_busy or self.operation_busy
                             or self._active_compact_collector is not None or self.queue)

        if compact_item is not None:
            asyncio.create_task(self._execute_queued_compact(compact_item))
            await self.hub.work_changed(self.session_id, True)
            return
        if dispatched_kind == "prompt":
            await self.hub.work_changed(self.session_id, True)
            return
        if became_idle and not self.busy:
            if run_turn_end_hooks:
                try:
                    from . import execution_registry
                    verdict = await execution_registry.registry.on_turn_done(
                        self.session_id)
                    if verdict.get("awaited"):
                        self._awaiting_exec = verdict["awaited"]
                except Exception:
                    pass
                try:
                    from . import turn_end_audit
                    await turn_end_audit.audit_turn_end(self.session_id)
                except Exception:
                    pass
            await self.hub.work_changed(self.session_id, False)

    # ---------- Wave 2B：长驻进程内 /compact（FIFO + 单 reader + 栅栏收集） ----------
    @property
    def active_compact_collector(self):
        """公开只读别名（与规格伪代码命名兼容）。"""
        return self._active_compact_collector


    async def compact(self, timeout: float | None = None):
        """`run_compact` 的方法别名。"""
        return await self.run_compact(timeout=timeout)

    async def run_compact(self, timeout: float | None = None):
        """在「原长驻进程」执行 `/compact` 并返回 CompactOutcome。

        - 与 send() 共用 self.queue（严格 FIFO）：当前 turn 跑完后执行，
          后提交的 prompt 排在 compact 后面，不插队也不并发写 stdin；
        - 同一 session 已有活跃/排队中的 compact 时复用其 Future（单飞幂等）；
        - stdout 完全由既有唯一 _reader 协程读取并分发给 ClaudeCompactCollector。
        """
        timeout_s = _CLAUDE_COMPACT_TIMEOUT_S if timeout is None else float(timeout)
        async with self._lock:
            self.last_touch = time.time()
            if self._active_compact_future is not None and not self._active_compact_future.done():
                fut = self._active_compact_future
            else:
                existing = next((q for q in self.queue if q.get("kind") == "compact"), None)
                if existing is not None:
                    fut = existing["future"]
                else:
                    fut = asyncio.get_running_loop().create_future()
                    self.queue.append({
                        "kind": "compact",
                        "prompt_id": "compact_" + uuid.uuid4().hex,
                        "content": [{"type": "text", "text": "/compact"}],
                        "future": fut,
                        "timeout": timeout_s,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    })
        # 若在队列头部且空闲，_pump_next 会立即把它拉起；否则等前序 turn/compact 完成
        await self._pump_next()
        return await asyncio.shield(fut)

    async def _execute_queued_compact(self, item: dict) -> None:
        fut = item["future"]
        if self._active_compact_future is None or self._active_compact_future.done():
            self._active_compact_future = fut
        outcome = None
        try:
            outcome = await self._run_compact_now(float(item.get("timeout") or _CLAUDE_COMPACT_TIMEOUT_S))
        except asyncio.CancelledError:
            from .compact_drivers import CompactOutcome
            outcome = CompactOutcome(
                "unknown", _compact_err("compact.unknown_timeout", "claude /compact 任务被取消，终态未确认"))
        except Exception as exc:  # noqa: BLE001
            from .compact_drivers import CompactOutcome
            outcome = CompactOutcome(
                "failed", _compact_err("provider.compaction_failed", str(exc) or repr(exc)))
        finally:
            if self._active_compact_future is fut:
                self._active_compact_future = None
            if not fut.done() and outcome is not None:
                fut.set_result(outcome)

    async def _reap_proc_after_compact_timeout(self, proc) -> None:
        """超时后回收长驻进程（terminate → 5s → kill），确保后续 prompt 走 --resume。"""
        if proc is None:
            return
        try:
            if getattr(proc, "returncode", None) is None:
                try:
                    proc.terminate()
                except (ProcessLookupError, AttributeError):
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), _CLAUDE_COMPACT_TERM_WAIT_S)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except (ProcessLookupError, AttributeError):
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), 2)
                    except Exception:
                        pass
        except Exception:
            log.debug("compact timeout proc cleanup failed", exc_info=True)
        if self.proc is proc:
            self.proc = None
        self._proc_config = None
        reader_task = self._reader_task
        if (reader_task is not None and reader_task is not asyncio.current_task()
                and not reader_task.done()):
            try:
                await asyncio.wait_for(asyncio.shield(reader_task), 1.0)
            except Exception:
                reader_task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(reader_task), 1.0)
                except Exception:
                    pass

    async def _run_compact_now(self, timeout_s: float):
        from .compact_drivers import CompactOutcome

        collector = ClaudeCompactCollector()
        proc = None
        timed_out = False
        proc_died = False
        outcome = None
        async with self._compact_lock:
            async with self._lock:
                self.operation_busy = True
                self.busy = True
                self._active_compact_collector = collector
                self.last_touch = time.time()
            await self.hub.work_changed(self.session_id, True)
            try:
                async with self._lock:
                    live_cfg = (self._proc_config
                                if self.proc is not None and self.proc.returncode is None
                                else None)
                if live_cfg is not None:
                    await self.ensure_proc(*live_cfg)
                else:
                    await self.ensure_proc()
                proc = self.proc
                if proc is None or getattr(proc, "returncode", None) is not None:
                    proc_died = True
                    collector.mark_unknown("Claude 长驻进程未能启动或已退出，无法执行 /compact")
                else:
                    content = [{"type": "text", "text": "/compact"}]
                    await self._inject({"type": "user",
                                        "message": {"role": "user", "content": content}})
                    try:
                        await asyncio.wait_for(collector.done_event.wait(), timeout=timeout_s)
                    except asyncio.TimeoutError:
                        timed_out = True
                        if not collector.done_event.is_set():
                            collector.mark_unknown(
                                f"claude /compact 超过 {timeout_s:g}s 未收到 result 栅栏，终态未确认")
            except asyncio.CancelledError:
                if not collector.done_event.is_set():
                    collector.mark_unknown("claude /compact 执行被取消或中断，终态未确认")
                outcome = collector.outcome
                raise
            except (BrokenPipeError, ConnectionResetError) as exc:
                proc_died = True
                if not collector.done_event.is_set():
                    collector.mark_unknown(f"claude /compact 写入进程失败（{exc}），终态未确认")
            except Exception as exc:  # noqa: BLE001
                if not collector.done_event.is_set():
                    outcome = CompactOutcome(
                        "failed", _compact_err("provider.compaction_failed",
                                              f"claude /compact 异常：{exc}"))
            finally:
                if outcome is None:
                    outcome = collector.outcome or CompactOutcome(
                        "unknown", _compact_err("compact.unknown_timeout", "压缩终态未确认"))
                if timed_out or proc_died or outcome.state == "unknown":
                    # 超时/进程异常/unknown：立即解绑隔离器；回收期间保持 operation_busy=True，
                    # 绝不让新到的普通 prompt 挤进状态不明的旧进程，必须等旧进程退出后走 --resume 拉起。
                    if self._active_compact_collector is collector:
                        self._active_compact_collector = None
                    self.translator.turn_open = False
                    async with self._lock:
                        self.operation_busy = True
                        self.busy = True
                    await self._reap_proc_after_compact_timeout(proc)
                    async with self._lock:
                        self.operation_busy = False
                        self.busy = bool(self.turn_busy or self.queue)
                    await self._pump_next()
                else:
                    # 正常/明确失败终态：等排在 compact 后的下一个命令写入 stdin 后原子解绑 collector
                    self.translator.turn_open = False
                    await self._pump_next(finishing_collector=collector)
                    if self._active_compact_collector is collector:
                        async with self._lock:
                            if self._active_compact_collector is collector:
                                self._active_compact_collector = None
                        async with self._lock:
                            self.operation_busy = False
                            self.busy = bool(self.turn_busy or self.queue)
                        await self.hub.work_changed(self.session_id, self.busy)
        return outcome

    def queue_state(self) -> dict:
        return {"queued": [{"prompt_id": q["prompt_id"],
                            "content": q.get("content") or [{"type": "text", "text": "/compact"}],
                            "created_at": q.get("created_at") or datetime.now(timezone.utc).isoformat()}
                           for q in self.queue if q.get("kind") != "compact"],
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
        collector = self._active_compact_collector
        if collector is not None and not collector.done_event.is_set():
            collector.mark_unknown("claude /compact 已被中断")
        self.busy = False
        self.turn_busy = False
        self.operation_busy = False
        self.active = None
        self.queue.clear()
        await self.hub.broadcast_ops(
            self.session_id, [{"op": "turn.upsert", "turn": {"state": "cancelled"}}])
        await self.hub.work_changed(self.session_id, False)
