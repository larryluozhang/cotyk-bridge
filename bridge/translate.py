"""claude stream-json 事件 → kimi transcript.ops 翻译器（纯状态机，可单测）。

帧 id 规则：text/thinking 块 → "<msg_id>:t<块序号>"；工具帧 → "tool:<tool_use_id>"。
append 的 offset 按该帧已推送文本长度累计。
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("uvicorn")


def summarize_input(name: str, inp: dict) -> str:
    """工具输入摘要（app 端还会再截 80 字符）。"""
    if not isinstance(inp, dict):
        return ""
    if name in ("Task", "Agent"):
        from .claude_subagents import summarize_agent_input
        return summarize_agent_input(inp)
    if name == "Bash":
        return "$ " + str(inp.get("command", ""))[:200]
    if name in ("Read", "Edit", "Write", "NotebookEdit"):
        return str(inp.get("file_path") or inp.get("notebook_path") or "")
    if name in ("Glob", "Grep"):
        return str(inp.get("pattern", ""))
    return json.dumps(inp, ensure_ascii=False)[:200]


@dataclass
class Frame:
    frame_id: str
    kind: str  # text / thinking / tool
    role: str = "assistant"
    text: str = ""
    name: str = ""       # tool 名
    state: str = ""      # tool: running / done
    summary: str = ""


@dataclass
class Translator:
    """每会话一个。feed() 返回 (ops, meta_events)；frames 供 reset 快照回放。"""

    frames: dict[str, Frame] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)  # 帧序（回放用）
    turn_open: bool = False
    subagent_tracker: Any = None  # 可选 ClaudeSubagentTracker（FEAT-UNIFIED-SUBAGENTS）
    pending_subagent_ops: list[dict] = field(default_factory=list)
    session_id: str = ""
    _subagent_poll_task: Any = field(default=None, repr=False, compare=False)
    _subagent_done_tool: str = field(default="", repr=False, compare=False)
    _turn_epoch: int = 0
    _pre_bind_tools: dict[str, tuple[str, dict]] = field(default_factory=dict)

    def _bind_session(self, ev: dict) -> None:
        """从 stream-json 帧顶层 session_id 惰性绑定子代理 tracker。

        不依赖 claude_proc 改动：生产 ClaudeSession 直接 Translator() 即可
        自动获得 Agent/Task 子代理生命周期与异步后台收尾能力。
        绑定前到达的 Agent/Task tool_use 暂存在 _pre_bind_tools，绑定后回灌。
        """
        sid = str(ev.get("session_id") or "")
        if sid and sid != self.session_id:
            self.session_id = sid
            if self.subagent_tracker is None:
                from .claude_subagents import ClaudeSubagentTracker
                self.subagent_tracker = ClaudeSubagentTracker(sid)
            if self.subagent_tracker is not None and self._pre_bind_tools:
                for tid, (tname, tinput) in list(self._pre_bind_tools.items()):
                    self.subagent_tracker.on_tool_use(tid, tname, tinput)
                self._pre_bind_tools.clear()

    def _maybe_start_subagent_poll(self) -> None:
        """主轮次 result 后仍有异步子代理在跑：自起有界后台轮询直至完成。

        绑定启动时的 _turn_epoch：仅在主会话无活跃新轮次（not turn_open 且
        epoch 未变）时才发 turn 保活/收尾与 work_changed(False)；一旦用户在
        子代理运行期间发起新主轮次，后台轮询只发 subagent.*，绝不覆盖新轮次。
        """
        if not self.session_id or self.subagent_tracker is None:
            return
        if not self.subagent_tracker.has_running():
            return
        task = self._subagent_poll_task
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        epoch = self._turn_epoch
        self._subagent_poll_task = loop.create_task(
            self._poll_subagents_until_done(epoch))

    def _owns_idle_turn(self, epoch: int) -> bool:
        """后台轮询是否仍拥有空闲主轮次的收尾权（无新主轮次开启）。"""
        return not self.turn_open and epoch == self._turn_epoch

    async def _poll_subagents_until_done(self, epoch: int) -> None:
        from .ws import hub
        sid = self.session_id
        max_ticks = 1200  # 1.5s × 1200 = 30min 硬上限
        owns_turn = self._owns_idle_turn(epoch)
        try:
            for _ in range(max_ticks):
                if not self.subagent_tracker.has_running():
                    break
                ops = self.subagent_tracker.poll()
                if ops:
                    if owns_turn and self._owns_idle_turn(epoch):
                        # 仍无新主轮次：后台异步子代理推进时保持会话忙碌态
                        ops.insert(0, {"op": "turn.upsert", "turn": {"state": "running"}})
                    else:
                        owns_turn = False
                    await hub.broadcast_ops(sid, ops)
                elif owns_turn and not self._owns_idle_turn(epoch):
                    owns_turn = False
                if not self.subagent_tracker.has_running():
                    break
                await asyncio.sleep(1.5)
            timed_out = self.subagent_tracker.has_running()
            fin_ops = self.flush_subagents()
            for st in self.subagent_tracker.agents.values():
                st["finished"] = True
            self._close_async_tool_frames()
            if owns_turn and self._owns_idle_turn(epoch):
                if timed_out:
                    # 超时仅终结子代理自身，不伪造主轮次 completed，也不将会话置闲
                    if fin_ops:
                        await hub.broadcast_ops(sid, fin_ops)
                else:
                    if fin_ops:
                        fin_ops.insert(0, {"op": "turn.upsert",
                                           "turn": {"state": "completed", "error": None}})
                        await hub.broadcast_ops(sid, fin_ops)
                    await hub.work_changed(sid, False)
            elif fin_ops:
                # 已有新主轮次（或状态已易主）：只发 subagent.finished，绝不动主轮次
                await hub.broadcast_ops(sid, fin_ops)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("claude subagent background poll failed: %s", sid)

    def _close_async_tool_frames(self) -> None:
        for f in self.frames.values():
            if f.kind == "tool" and f.name in ("Task", "Agent") and f.state != "done":
                f.state = "done"

    def _on_tool_result(self, b: dict, f: Frame) -> list[dict]:
        """处理 tool_result；返回需要额外广播的 ops（如 subagent.*）。"""
        tool_use_id = str(b.get("tool_use_id") or "")
        result_text = b.get("content")
        if isinstance(result_text, list):
            result_text = "".join(x.get("text", "") for x in result_text if isinstance(x, dict))
        result_text = str(result_text or "").replace("\n", " ")[:60]
        extra: list[dict] = []
        keep_running = False
        suffix = ""
        if self.subagent_tracker is not None and f.name in ("Task", "Agent"):
            extra, keep_running, suffix = self.subagent_tracker.on_tool_result(
                tool_use_id, b.get("_toolUseResult"))
            if suffix:
                result_text = f"{result_text}{suffix}" if result_text else suffix
        if not keep_running:
            f.state = "done"
        if result_text:
            f.summary = f"{f.summary} → {result_text}" if f.summary else result_text
        ops = [self._upsert(f)]
        ops.extend(extra)
        return ops

    # ---- 输出构造 ----
    def _upsert(self, f: Frame) -> dict:
        fr = {"frameId": f.frame_id, "kind": f.kind, "role": f.role, "text": f.text}
        if f.kind == "tool":
            fr.update({"name": f.name, "state": f.state,
                       "display": {"summary": f.summary}})
        return {"op": "frame.upsert", "turnId": "current", "frame": fr}

    def _append(self, f: Frame, delta: str) -> dict:
        off = len(f.text)
        f.text += delta
        return {"op": "append",
                "target": {"type": "frame", "frameId": f.frame_id},
                "offset": off, "text": delta}

    def _touch(self, f: Frame) -> None:
        if f.frame_id not in self.frames:
            self.frames[f.frame_id] = f
            self.order.append(f.frame_id)
            self.order = self.order[-50:]
            for stale in [k for k in self.frames if k not in self.order]:
                del self.frames[stale]

    # ---- 事件入口 ----
    def feed(self, ev: dict) -> tuple[list[dict], list[dict]]:
        ops: list[dict] = []
        metas: list[dict] = []
        t = ev.get("type")
        self._bind_session(ev)

        if t == "stream_event":
            ops += self._on_stream_event(ev.get("event") or {})
        elif t == "assistant":
            ops += self._on_assistant(ev.get("message") or {})
        elif t == "user":
            # toolUseResult 在 stream-json 帧顶层（不在 message 内）
            ops += self._on_user(ev.get("message") or {}, ev.get("toolUseResult"))
        elif t == "result":
            if self.turn_open:
                self.turn_open = False
                subtype = ev.get("subtype", "")
                state = "completed" if subtype == "success" and not ev.get("is_error") else "failed"
                ops.append({"op": "turn.upsert",
                            "turn": {"state": state,
                                     "error": None if state == "completed" else subtype}})
                metas.append({"phase": {"kind": "ended", "stream": ""},
                              "usage": ev.get("usage") or {}})
            self._maybe_start_subagent_poll()
        return ops, metas

    def drain_subagent_ops(self) -> list[dict]:
        """取出后台轮询积累的 subagent ops（供 ClaudeSession 定时 flush）。"""
        ops, self.pending_subagent_ops = self.pending_subagent_ops, []
        return ops

    def flush_subagents(self) -> list[dict]:
        if self.subagent_tracker is None:
            return []
        ops = self.drain_subagent_ops()
        ops.extend(self.subagent_tracker.ops_tracker.flush())
        return ops

    def _ensure_turn(self) -> list[dict]:
        if self.turn_open:
            return []
        self.turn_open = True
        self._turn_epoch += 1
        return [{"op": "turn.upsert", "turn": {"state": "running"}}]

    def _on_stream_event(self, e: dict) -> list[dict]:
        """--include-partial-messages 的 token 级增量。"""
        if e.get("type") != "content_block_delta":
            return []
        delta = (e.get("delta") or {}).get("text") or (e.get("delta") or {}).get("thinking")
        if not delta:
            return []
        fid = self._delta_frame_id.get(e.get("index", 0)) if hasattr(self, "_delta_frame_id") else None
        # 增量事件不带 msg id；绑定到最近一个对应 kind 的帧
        kind = "thinking" if "thinking" in (e.get("delta") or {}) else "text"
        f = self._last_frame(kind)
        if f is None:
            f = Frame(frame_id=f"stream:{kind}:{e.get('index', 0)}", kind=kind)
            self._touch(f)
            return self._ensure_turn() + [self._upsert(f), self._append(f, delta)]
        return self._ensure_turn() + [self._append(f, delta)]

    def _last_frame(self, kind: str) -> Frame | None:
        for fid in reversed(self.order):
            f = self.frames.get(fid)
            if f and f.kind == kind:
                return f
        return None

    def _on_assistant(self, msg: dict) -> list[dict]:
        ops: list[dict] = []
        msg_id = msg.get("id", "msg")
        for i, b in enumerate(msg.get("content") or []):
            bt = b.get("type")
            if bt == "text":
                f = Frame(frame_id=f"{msg_id}:t{i}", kind="text", text=b.get("text", ""))
                self._touch(f)
                ops += self._ensure_turn()
                # 整帧 upsert（若此前有流式增量，这帧是权威全量）
                ops.append(self._upsert(f))
            elif bt == "thinking":
                f = Frame(frame_id=f"{msg_id}:t{i}", kind="thinking", text=b.get("thinking", ""))
                self._touch(f)
                ops += self._ensure_turn()
                ops.append(self._upsert(f))
            elif bt == "tool_use":
                name = b.get("name", "")
                inp = b.get("input") or {}
                summary = summarize_input(name, inp)
                if name in ("Task", "Agent"):
                    tid = str(b.get("id") or "")
                    if self.subagent_tracker is not None:
                        summary = self.subagent_tracker.on_tool_use(tid, name, inp)
                    else:
                        # session_id 尚未绑定：先暂存 input，绑定后回灌 pending_tools
                        self._pre_bind_tools[tid] = (name, dict(inp))
                f = Frame(frame_id=f"tool:{b.get('id','')}", kind="tool",
                          name=name, state="running", summary=summary)
                self._touch(f)
                ops += self._ensure_turn()
                ops.append(self._upsert(f))
        return ops

    def _on_user(self, msg: dict, tool_use_result: Any = None) -> list[dict]:
        ops: list[dict] = []
        content = msg.get("content")
        # 新主轮次用户输入（CLI 回显的真实 prompt，非 tool_result）：
        # 立即推进轮次代际并开启 turn，防止旧异步子代理轮询在新 prompt
        # 注入后、首个 assistant 帧到达前误闭合会话。
        has_prompt_text = (
            isinstance(content, str) and bool(content.strip())
        ) or (
            isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "text" and b.get("text")
                for b in content)
        )
        if has_prompt_text and not self.turn_open:
            self.turn_open = True
            self._turn_epoch += 1
            ops.append({"op": "turn.upsert", "turn": {"state": "running"}})
        blocks = content if isinstance(content, list) else []
        for b in blocks:
            if not isinstance(b, dict) or b.get("type") != "tool_result":
                continue
            fid = f"tool:{b.get('tool_use_id','')}"
            f = self.frames.get(fid)
            if not f:
                continue
            b = {**b, "_toolUseResult": tool_use_result}
            ops += self._on_tool_result(b, f)
        return ops

    def snapshot_frames(self) -> list[dict]:
        return [self._upsert(self.frames[fid])["frame"] for fid in self.order if fid in self.frames]
