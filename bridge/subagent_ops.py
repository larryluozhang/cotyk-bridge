"""全 CLI 子代理统一 WS ops 状态机（FEAT-UNIFIED-SUBAGENTS）。

产出与 Kimi SDK `_MessageAggregator._subagent_ops` 完全一致的契约：
- subagent.started：{op, agent_id, subagent_type, parent_tool_call_id, usage}
- subagent.event：{op, agent_id, subagent_type, parent_tool_call_id,
                   event_type, event, usage}
- subagent.finished：{op, agent_id, subagent_type, parent_tool_call_id, usage}

纯状态机、无 IO，供 native / claude / codex 三条链路复用。
"""
from __future__ import annotations

import re

AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_USAGE_KEYS = ("context_usage", "context_tokens", "max_context_tokens", "token_usage")


def valid_agent_id(agent_id: object) -> bool:
    return bool(isinstance(agent_id, str) and agent_id != "main"
                and AGENT_ID_RE.fullmatch(agent_id) and ".." not in agent_id)


def safe_agent_id(raw: object, fallback: str = "agent") -> str:
    """把外部 ID（如 codex UUID / 任意字符串）归一为合法 agent_id。"""
    s = str(raw or "").strip()
    if valid_agent_id(s):
        return s
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", s)[:64]
    if valid_agent_id(cleaned):
        return cleaned
    return fallback[:64]


def subagent_usage(st: dict) -> dict:
    """与 kimi_sdk_backend._subagent_usage 同构：只挑可见窗口字段。"""
    return {k: st[k] for k in _USAGE_KEYS if k in st}


def merge_status_usage(st: dict, payload: dict) -> None:
    """吸收 StatusUpdate / step.end 等事件里的上下文窗口与 token 用量。"""
    if not isinstance(payload, dict):
        return
    for k in ("context_usage", "context_tokens", "max_context_tokens"):
        if payload.get(k) is not None:
            st[k] = payload[k]
    tu = payload.get("token_usage")
    if isinstance(tu, dict):
        st["token_usage"] = {
            "input": tu.get("input", tu.get("input_other", tu.get("inputOther", 0))) or 0,
            "output": tu.get("output", 0) or 0,
        }


class SubagentOpsTracker:
    """按 agent_id 跟踪 started/event/finished，保证 started 恰好一次、
    finished 幂等（重复 TurnEnd / 文件 mtime 变化不重复发 finished）。"""

    def __init__(self) -> None:
        self.states: dict[str, dict] = {}

    def ensure_started(self, agent_id: str, subagent_type: str = "",
                       parent_tool_call_id: str = "") -> list[dict]:
        if not valid_agent_id(agent_id):
            return []
        st = self.states.setdefault(agent_id, {})
        if subagent_type:
            st["type"] = subagent_type
        if parent_tool_call_id:
            st["parent_tool_call_id"] = parent_tool_call_id
        if st.get("started"):
            return []
        st["started"] = True
        st["finished"] = False
        return [{
            "op": "subagent.started",
            "agent_id": agent_id,
            "subagent_type": st.get("type", ""),
            "parent_tool_call_id": st.get("parent_tool_call_id", ""),
            "usage": subagent_usage(st),
        }]

    def event(self, agent_id: str, event_type: str, event: dict,
              subagent_type: str = "", parent_tool_call_id: str = "",
              started_event: dict | None = None) -> list[dict]:
        if not valid_agent_id(agent_id):
            return []
        st = self.states.setdefault(agent_id, {})
        if subagent_type:
            st["type"] = subagent_type
        if parent_tool_call_id:
            st["parent_tool_call_id"] = parent_tool_call_id
        payload = dict(event) if isinstance(event, dict) else {"value": event}
        if event_type and "type" not in payload:
            payload = {**payload, "type": event_type}
        # 与 Kimi SDK 一致：先吸收首帧 StatusUpdate，再发 started（其 usage 含首帧窗口）
        merge_status_usage(st, payload)
        ops = self.ensure_started(agent_id, subagent_type, parent_tool_call_id)
        if started_event and ops:
            ops[0]["usage"] = subagent_usage(st)
        if st.get("finished"):
            # finished 之后的迟到帧只更新 usage，不再发 event
            return ops
        ops.append({
            "op": "subagent.event",
            "agent_id": agent_id,
            "subagent_type": st.get("type", ""),
            "parent_tool_call_id": st.get("parent_tool_call_id", ""),
            "event_type": event_type,
            "event": payload,
            "usage": subagent_usage(st),
        })
        return ops

    def finish(self, agent_id: str, subagent_type: str = "",
               parent_tool_call_id: str = "", usage: dict | None = None) -> list[dict]:
        if not valid_agent_id(agent_id):
            return []
        st = self.states.setdefault(agent_id, {})
        if st.get("finished"):
            return []
        if subagent_type:
            st["type"] = subagent_type
        if parent_tool_call_id:
            st["parent_tool_call_id"] = parent_tool_call_id
        if isinstance(usage, dict):
            merge_status_usage(st, usage)
            for k in _USAGE_KEYS:
                if k in usage and k not in st:
                    st[k] = usage[k]
        ops = self.ensure_started(agent_id, subagent_type, parent_tool_call_id)
        st["finished"] = True
        ops.append({
            "op": "subagent.finished",
            "agent_id": agent_id,
            "subagent_type": st.get("type", ""),
            "parent_tool_call_id": st.get("parent_tool_call_id", ""),
            "usage": subagent_usage(st),
        })
        return ops

    def flush(self) -> list[dict]:
        """主轮次收尾：为所有已启动但未结束的子代理补发 finished。"""
        ops: list[dict] = []
        for aid, st in self.states.items():
            if st.get("started") and not st.get("finished"):
                ops.extend(self.finish(aid))
        return ops
