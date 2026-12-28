"""Codex CLI 子代理统一接入（FEAT-UNIFIED-SUBAGENTS）。

职责：
1. 维护主 threadId ↔ 子 threadId（agent_id）映射，区分主/子通知路由。
2. 解析 `collabAgentToolCall`（spawnAgent/sendInput/wait/closeAgent 等）与
   `subAgentActivity`（started/interacted/interrupted/completed）。
3. 把子 thread 的 turn/*、item/* 通知归一为父会话的 `subagent.event`，
   绝不广播进主对话帧流。
4. 提供 REST `/agents/{aid}/turns` 只读转录：优先 app-server `thread/items/list`
   （支持子 threadId），失败回退本地 rollout jsonl（`response_item` 行）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from .claude_subagents import SubagentOpsTracker, safe_agent_id, valid_agent_id

log = logging.getLogger("codex-backend")

_TERMINAL_AGENT_STATUS = {"completed", "errored", "shutdown", "interrupted", "notFound"}


def agent_id_for_thread(thread_id: str) -> str:
    return safe_agent_id(thread_id, fallback="agent")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ms_to_iso(v) -> str:
    if isinstance(v, (int, float)) and v > 0:
        return datetime.fromtimestamp(v / 1000.0 if v > 1e12 else float(v),
                                      timezone.utc).isoformat()
    return _now_iso()


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") in ("text", "input_text", "output_text") and b.get("text"):
                    parts.append(str(b["text"]))
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(parts)
    return ""


def collab_agent_type(item: dict) -> str:
    """从 collabAgentToolCall / subAgentActivity 提取可读的 subagent_type。"""
    tool = str(item.get("tool") or "").strip()
    if tool and tool not in ("wait", "listAgents"):
        return tool
    path = str(item.get("agentPath") or "").strip()
    if path:
        return path.rsplit("/", 1)[-1] or path
    return "codex-agent"


def is_collab_item(item: dict) -> bool:
    return isinstance(item, dict) and item.get("type") in ("collabAgentToolCall", "subAgentActivity")


class CodexSubagentTracker:
    """每主会话一个：聚合本线程派生/交互的所有子代理事件。"""

    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        self.ops = SubagentOpsTracker()
        self.child_threads: dict[str, str] = {}      # child_thread_id → agent_id
        self.agent_threads: dict[str, str] = {}      # agent_id → child_thread_id
        self.agent_meta: dict[str, dict] = {}        # agent_id → {subagent_type, parent_tool_call_id, ...}
        self._finished_children: set[str] = set()

    def register_child(self, child_thread_id: str, agent_id: str,
                       subagent_type: str = "", parent_tool_call_id: str = "",
                       extra: dict | None = None) -> str:
        if not child_thread_id or not valid_agent_id(agent_id):
            return agent_id
        self.child_threads[child_thread_id] = agent_id
        self.agent_threads[agent_id] = child_thread_id
        meta = self.agent_meta.setdefault(agent_id, {})
        if subagent_type and not meta.get("subagent_type"):
            meta["subagent_type"] = subagent_type
        # 保留首次 spawn 的 parent_tool_call_id：子线程内部嵌套的 wait/sendInput
        # 不得覆盖主会话原始 spawnAgent 工具帧的外键，否则原工具帧无法闭合。
        if parent_tool_call_id and not meta.get("parent_tool_call_id"):
            meta["parent_tool_call_id"] = parent_tool_call_id
        if extra:
            for k, v in extra.items():
                if v is not None and (k not in meta or k not in ("tool", "prompt", "model")):
                    meta[k] = v
        return agent_id

    def agent_id_of_thread(self, child_thread_id: str) -> str:
        return self.child_threads.get(child_thread_id, "")

    def handle_collab_item(self, method: str, item: dict) -> list[dict]:
        """处理主线程上的 collabAgentToolCall / subAgentActivity。"""
        if not is_collab_item(item):
            return []
        ops: list[dict] = []
        itype = item["type"]
        parent = str(item.get("id") or "")
        completed = method == "item/completed"

        if itype == "subAgentActivity":
            raw_tid = str(item.get("agentThreadId") or "")
            if not raw_tid:
                return []
            aid = agent_id_for_thread(raw_tid)
            stype = collab_agent_type(item)
            self.register_child(raw_tid, aid, stype, parent, {
                "agent_path": item.get("agentPath"),
                "model": item.get("model"),
            })
            kind = str(item.get("kind") or "started")
            meta = self.agent_meta.get(aid, {})
            model = str(meta.get("model") or "")
            if kind == "started":
                ops.extend(self.ops.ensure_started(
                    aid, stype, parent, model=model))
            elif kind == "completed":
                ops.extend(self.ops.finish(aid, stype, parent, model=model))
                self._finished_children.add(raw_tid)
            else:
                ops.extend(self.ops.event(
                    aid, kind, dict(item), stype, parent, model=model))
            return ops

        # collabAgentToolCall
        tool = str(item.get("tool") or "collabAgent")
        receivers = [str(t) for t in (item.get("receiverThreadIds") or []) if t]
        states = item.get("agentsStates") if isinstance(item.get("agentsStates"), dict) else {}
        # listAgents 无具体接收者：不产生伪子代理卡片，仅由主线工具帧展示
        if tool == "listAgents" or not receivers:
            return ops

        # 续跑类工具：同一 agent_id 开启新一轮执行，重置 finished 状态
        _RESUME_TOOLS = ("sendInput", "resumeAgent", "followupTask")

        for rtid in receivers:
            aid = agent_id_for_thread(rtid)
            st = states.get(rtid) if isinstance(states.get(rtid), dict) else {}
            stype = str(st.get("agent_role") or st.get("agentRole")
                        or self.agent_meta.get(aid, {}).get("subagent_type")
                        or collab_agent_type(item))
            spawn_parent = parent if tool == "spawnAgent" else ""
            self.register_child(rtid, aid, stype, spawn_parent, {
                "tool": tool, "prompt": item.get("prompt"), "model": item.get("model"),
            })
            eff_parent = str(self.agent_meta.get(aid, {}).get("parent_tool_call_id") or parent)
            eff_model = str(self.agent_meta.get(aid, {}).get("model") or "")
            status = str(st.get("status") or item.get("status") or "")
            msg = st.get("message")
            if tool in ("closeAgent", "interruptAgent") and completed:
                ops.extend(self.ops.finish(
                    aid, stype, eff_parent, model=eff_model))
                self._finished_children.add(rtid)
            elif status in _TERMINAL_AGENT_STATUS and tool not in _RESUME_TOOLS:
                if msg:
                    ops.extend(self.ops.event(aid, "status", {"status": status, "message": msg},
                                              stype, eff_parent, model=eff_model))
                ops.extend(self.ops.finish(
                    aid, stype, eff_parent, model=eff_model))
                self._finished_children.add(rtid)
            elif tool in _RESUME_TOOLS:
                # 多轮续跑：重启子代理状态机（重新发 subagent.started），
                # 后续子线程 turn/started、item/* 不再被 finished 吞掉。
                self._finished_children.discard(rtid)
                ops.extend(self.ops.restart(
                    aid, stype, eff_parent, model=eff_model))
                if msg:
                    ops.extend(self.ops.event(aid, tool, {"status": status, "message": msg},
                                              stype, eff_parent, model=eff_model))
            else:
                if completed and tool == "spawnAgent":
                    # spawnAgent 调用本身完成 ≠ 子代理跑完（子代理异步执行）
                    ops.extend(self.ops.event(
                        aid, "spawnAgent",
                        {"status": status or "running", "prompt": item.get("prompt", "")},
                        stype, eff_parent, model=eff_model))
                elif completed:
                    ops.extend(self.ops.event(
                        aid, tool, {"status": status or "completed", "message": msg or ""},
                        stype, eff_parent, model=eff_model))
                else:
                    ops.extend(self.ops.ensure_started(
                        aid, stype, eff_parent, model=eff_model))
        return ops

    def handle_child_notification(self, child_tid: str, method: str, p: dict) -> tuple[list[dict], dict | None]:
        """把子线程通知翻译为 subagent.* ops（绝不进主对话）。

        返回 (ops, meta_event)：meta_event 仅用于更新子代理 usage，不更新主会话 context_window。
        """
        aid = self.child_threads.get(child_tid) or agent_id_for_thread(child_tid)
        meta_info = self.agent_meta.get(aid, {})
        stype = str(meta_info.get("subagent_type") or "codex-agent")
        parent = str(meta_info.get("parent_tool_call_id") or "")
        model = str(meta_info.get("model") or "")
        self.register_child(child_tid, aid, stype, parent)
        ops: list[dict] = []
        meta_event: dict | None = None

        if method == "turn/started":
            tid_now = str((p.get("turn") or {}).get("id") or "")
            if tid_now:
                self.agent_meta[aid]["current_turn_id"] = tid_now
            if aid in self.ops.states and self.ops.states[aid].get("finished"):
                # 子线程第 2 轮及以后续跑：重置 finished 并重新发 subagent.started
                self._finished_children.discard(child_tid)
                ops.extend(self.ops.restart(
                    aid, stype, parent, model=model))
            else:
                ops.extend(self.ops.ensure_started(
                    aid, stype, parent, model=model))
        elif method == "turn/completed":
            turn = p.get("turn") or {}
            turn_id = str(turn.get("id") or p.get("turnId") or "")
            last_done = str(self.agent_meta.get(aid, {}).get("last_completed_turn_id") or "")
            cur_turn = str(self.agent_meta.get(aid, {}).get("current_turn_id") or "")
            if turn_id and turn_id == last_done:
                return ops, meta_event
            if cur_turn and turn_id and turn_id != cur_turn:
                # 迟到的旧轮次 turn/completed：不得终结已开启的新一轮续跑
                return ops, meta_event
            if turn_id:
                self.agent_meta[aid]["last_completed_turn_id"] = turn_id
            status = str(turn.get("status") or "completed")
            if status in ("failed", "errored"):
                err = ((turn.get("error") or {}).get("message")) or "subagent turn failed"
                ops.extend(self.ops.event(
                    aid, "error", {"message": err, "status": status},
                    stype, parent, model=model))
            ops.extend(self.ops.finish(aid, stype, parent, model=model))
            self._finished_children.add(child_tid)
        elif method in ("item/started", "item/completed"):
            item = p.get("item") or {}
            # 子线程内部若再嵌套派生子代理（spawnDepth>1），同样递归归入嵌套卡片
            if is_collab_item(item):
                ops.extend(self.handle_collab_item(method, item))
            else:
                it = str(item.get("type") or "item")
                ev = dict(item)
                if it == "agentMessage" and not ev.get("text"):
                    ev["text"] = ""
                ops.extend(self.ops.event(
                    aid, it, ev, stype, parent, model=model))
        elif method == "item/agentMessage/delta":
            ops.extend(self.ops.event(
                aid, "agentMessage.delta",
                {"itemId": p.get("itemId", ""), "delta": p.get("delta", "")},
                stype, parent, model=model))
        elif method == "thread/tokenUsage/updated":
            tu = p.get("tokenUsage") or {}
            last = tu.get("last") or {}
            if last.get("totalTokens"):
                meta_event = {"usage": {"total_tokens": last["totalTokens"]}}
                ops.extend(self.ops.event(
                    aid, "StatusUpdate",
                    {"context_tokens": last["totalTokens"],
                     "max_context_tokens": tu.get("modelContextWindow") or 0,
                     "token_usage": {"input": last.get("inputTokens", 0) or 0,
                                     "output": last.get("outputTokens", 0) or 0}},
                    stype, parent, model=model))
        elif method == "error":
            errmsg = ((p.get("error") or {}).get("message")) or "subagent error"
            ops.extend(self.ops.event(aid, "error", {"message": errmsg}, stype, parent))
        return ops, meta_event

    def sync_tool_frames(self, frames: dict, order: list[str]) -> list[dict]:
        """子代理到达终态时，把主对话对应的 Agent 工具帧同步置为 done。"""
        ops: list[dict] = []
        for fid in list(order):
            f = frames.get(fid)
            if not f or f.get("kind") != "tool" or f.get("state") != "running":
                continue
            if not fid.startswith("tool:"):
                continue
            raw_id = fid[len("tool:"):]
            for aid, meta in self.agent_meta.items():
                if meta.get("parent_tool_call_id") != raw_id:
                    continue
                tid = self.agent_threads.get(aid, "")
                if tid and tid in self._finished_children:
                    f["state"] = "done"
                    ops.append({"op": "frame.upsert", "turnId": "current", "frame": f})
                    break
        return ops

    def flush(self) -> list[dict]:
        return self.ops.flush()


# ---------- REST 只读转录 ----------

async def read_subagent_records(session_id: str, agent_id: str, rpc,
                                tracker: CodexSubagentTracker | None = None) -> tuple[list[dict], dict] | None:
    """读取 codex 子代理 canonical records（旧→新）与 meta；不存在返 None。"""
    if not valid_agent_id(agent_id):
        return None
    child_tid = ""
    meta: dict = {"agent_id": agent_id, "readonly": True}
    if tracker is not None:
        child_tid = tracker.agent_threads.get(agent_id, "")
        meta.update(tracker.agent_meta.get(agent_id, {}))
    if not child_tid and valid_agent_id(agent_id) and len(agent_id) >= 32:
        # agent_id 由 thread UUID 清洗而来；若含 '-' 则是原始 UUID 形态
        child_tid = agent_id
    if not child_tid:
        return None
    meta.setdefault("subagent_type", "codex-agent")
    meta["thread_id"] = child_tid

    # 1) app-server thread/items/list（子线程通常驻留内存或由 app-server 加载）
    try:
        res = await asyncio.wait_for(
            rpc.call("thread/items/list", {"threadId": child_tid, "limit": 300}),
            timeout=8.0)
        raw_items = [(e.get("item") or e) for e in (res or {}).get("data", [])]
        records = [r for r in (_thread_item_to_record(i) for i in raw_items) if r]
        if records:
            return records, meta
    except Exception as e:
        log.debug("codex subagent items/list fallback for %s: %s", child_tid, e)

    # 2) 本地 rollout jsonl 回退（response_item 行）
    from .codex_backend import _find_rollout_path
    path = _find_rollout_path(child_tid)
    if path is None or not path.is_file():
        return None
    records = read_rollout_records(path)
    if not records:
        return None
    return records, meta


def _thread_item_to_record(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    it = item.get("type")
    iid = str(item.get("id") or "")
    ts = _ms_to_iso(item.get("startedAtMs") or item.get("completedAtMs"))
    if it == "userMessage":
        txt = _text_of(item.get("content"))
        if not txt:
            return None
        return {"id": iid, "role": "user", "content": [{"type": "text", "text": txt}], "created_at": ts}
    if it == "agentMessage":
        txt = str(item.get("text") or "")
        if not txt:
            return None
        return {"id": iid, "role": "assistant", "content": [{"type": "text", "text": txt}], "created_at": ts}
    if it == "reasoning":
        txt = "\n".join(str(x) for x in (item.get("summary") or []) + (item.get("content") or []) if x)
        if not txt:
            return None
        return {"id": iid, "role": "thinking", "content": [{"type": "text", "text": txt}], "created_at": ts}
    if it == "commandExecution":
        cmd = str(item.get("command") or "")
        out = str(item.get("aggregatedOutput") or "")
        status = str(item.get("status") or "inProgress")
        done = status in ("completed", "failed", "declined")
        body = f"$ {cmd[:200]}" + (f"\n{out[:2000]}" if out else "")
        return {"id": f"tool:{iid}", "role": "tool", "content": [{"type": "text", "text": body}],
                "created_at": ts, "tool_name": "Bash", "tool_done": done}
    if it in ("mcpToolCall", "dynamicToolCall", "functionCallOutput"):
        name = str(item.get("tool") or item.get("name") or "tool")
        args = item.get("arguments")
        args_s = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False) if args is not None else ""
        out = _text_of(item.get("contentItems") or item.get("output"))
        status = str(item.get("status") or "completed")
        body = f"{args_s[:300]}" + (f"\n{out[:2000]}" if out else "")
        return {"id": f"tool:{iid}", "role": "tool", "content": [{"type": "text", "text": body or "（空）"}],
                "created_at": ts, "tool_name": name, "tool_done": status != "inProgress"}
    return None


def read_rollout_records(path: Path) -> list[dict]:
    """从 codex rollout jsonl 提取子代理对话记录（旧→新）。"""
    records: list[dict] = []
    pending: dict[str, int] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return records
    for idx, raw in enumerate(lines, 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        ts = d.get("timestamp") or ""
        if d.get("type") == "turn_context":
            continue
        payload = d.get("payload") if isinstance(d.get("payload"), dict) else d
        ptype = payload.get("type")
        if ptype == "message" or (d.get("type") == "response_item" and "role" in payload):
            role = payload.get("role")
            if role == "developer":
                continue
            txt = _text_of(payload.get("content"))
            if not txt:
                continue
            if role == "user":
                records.append({"id": str(payload.get("id") or f"r{idx}"), "role": "user",
                                "content": [{"type": "text", "text": txt}], "created_at": ts})
            else:
                records.append({"id": str(payload.get("id") or f"r{idx}"), "role": "assistant",
                                "content": [{"type": "text", "text": txt}], "created_at": ts})
        elif ptype == "reasoning":
            summary = payload.get("summary") or []
            txt = "\n".join(str(s.get("text") or "") for s in summary if isinstance(s, dict))
            if txt:
                records.append({"id": f"r{idx}", "role": "thinking",
                                "content": [{"type": "text", "text": txt}], "created_at": ts})
        elif ptype in ("function_call", "local_shell_call", "custom_tool_call"):
            cid = str(payload.get("call_id") or payload.get("id") or f"r{idx}")
            name = str(payload.get("name") or ("Bash" if ptype == "local_shell_call" else "tool"))
            args = payload.get("arguments") or payload.get("input") or payload.get("action") or ""
            args_s = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            from .translate import summarize_input
            try:
                parsed_args = json.loads(args_s) if args_s.startswith("{") else {"command": args_s}
            except json.JSONDecodeError:
                parsed_args = {"command": args_s}
            summary = summarize_input(name, parsed_args) if name in ("Bash", "Read", "Edit", "Write") else args_s[:300]
            records.append({"id": cid, "role": "tool",
                            "content": [{"type": "text", "text": summary}],
                            "created_at": ts, "tool_name": name, "tool_done": False})
            pending[cid] = len(records) - 1
        elif ptype in ("function_call_output", "custom_tool_call_output"):
            cid = str(payload.get("call_id") or "")
            out = payload.get("output")
            out_s = out if isinstance(out, str) else _text_of(out) or json.dumps(out, ensure_ascii=False)
            pos = pending.pop(cid, None) if cid else None
            if pos is not None and 0 <= pos < len(records):
                records[pos]["content"] = [{"type": "text", "text": out_s[:2000] or "（空）"}]
                records[pos]["tool_done"] = True
    return records
