"""Claude Code 子代理（Task / Agent 工具）统一接入（FEAT-UNIFIED-SUBAGENTS）。

磁盘布局（Claude Code 2.x 实测）：
  ~/.claude/projects/<slug>/<sid>/subagents/agent-<aid>.jsonl
  ~/.claude/projects/<slug>/<sid>/subagents/agent-<aid>.meta.json

主会话 `tool_use`（name ∈ {"Task", "Agent"}）的 `input` 含
`description` / `subagent_type` / `prompt`；对应 `tool_result` 行的
`toolUseResult`：
- 同步：`{"status": "completed", "agentId", "agentType", "content", "usage", ...}`
- 异步：`{"status": "async_launched", "isAsync": true, "agentId", "outputFile", ...}`
  （不含 agentType，需回退 `tool_use.input.subagent_type` 或 `.meta.json` 的 `agentType`）
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .config import CLAUDE_PROJECTS
from .subagent_ops import SubagentOpsTracker, safe_agent_id, valid_agent_id

log = logging.getLogger("uvicorn")

AGENT_TOOL_NAMES = ("Task", "Agent")


def summarize_agent_input(inp: dict) -> str:
    """Agent/Task 工具摘要：优先 description，回退 subagent_type + prompt 首行，
    绝不把原始 JSON 截断当摘要。"""
    if not isinstance(inp, dict):
        return "子代理任务"
    desc = str(inp.get("description") or "").strip()
    if desc:
        return desc[:200]
    stype = str(inp.get("subagent_type") or "").strip()
    prompt = str(inp.get("prompt") or "").strip().splitlines()
    first = prompt[0].strip() if prompt else ""
    if stype and first:
        return f"[{stype}] {first[:160]}"
    if stype:
        return f"[{stype}] 子代理任务"
    return first[:200] or "子代理任务"


def find_session_dir(session_id: str) -> Path | None:
    if not session_id or "/" in session_id or ".." in session_id:
        return None
    if not CLAUDE_PROJECTS.is_dir():
        return None
    direct = session_id if session_id.endswith(".jsonl") else f"{session_id}.jsonl"
    try:
        for proj in CLAUDE_PROJECTS.iterdir():
            if not proj.is_dir():
                continue
            if (proj / direct).is_file() or (proj / session_id / "subagents").is_dir():
                return proj / session_id
    except OSError:
        pass
    return None


def _safe_join(base: Path, name: str) -> Path | None:
    try:
        root = base.resolve()
        target = (root / name).resolve()
    except OSError:
        return None
    return target if target.parent == root else None


def find_agent_paths(session_id: str, agent_id: str) -> tuple[Path, Path] | None:
    """定位子代理 (jsonl_path, subagents_dir)；拒绝路径穿越与符号链接逃逸。"""
    if not valid_agent_id(agent_id):
        return None
    sdir = find_session_dir(session_id)
    if sdir is None:
        return None
    sub_dir = sdir / "subagents"
    if not sub_dir.is_dir():
        return None
    p = _safe_join(sub_dir, f"agent-{agent_id}.jsonl")
    if p is None or not p.is_file():
        return None
    return p, sub_dir


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(str(b.get("text") or ""))
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(p for p in parts if p)
    return ""


def parse_agent_jsonl(path: Path) -> tuple[list[dict], dict]:
    """把 agent-<aid>.jsonl 归一为 canonical records（旧→新）与运行统计。

    记录形态对齐 api_interactions.aggregate_turns：
    - user → role="user"
    - thinking → role="thinking"
    - text → role="assistant"
    - tool_use → role="tool", tool_done=False（同 id 的 tool_result 到达后合并为 done）
    """
    records: list[dict] = []
    pending: dict[str, int] = {}
    stats: dict = {"context_tokens": 0, "token_usage": {"input": 0, "output": 0},
                   "finished": False, "last_stop_reason": ""}
    try:
        f = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return records, stats
    with f:
        for lineno, raw in enumerate(f, 1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue
            t = d.get("type")
            if t == "attachment":
                continue
            msg = d.get("message") or {}
            if not isinstance(msg, dict):
                continue
            ts = d.get("timestamp") or ""
            rid = str(d.get("uuid") or f"c{lineno}")
            usage = msg.get("usage")
            if isinstance(usage, dict):
                inp = (usage.get("input_tokens", 0) or 0) + \
                      (usage.get("cache_read_input_tokens", 0) or 0) + \
                      (usage.get("cache_creation_input_tokens", 0) or 0)
                outp = usage.get("output_tokens", 0) or 0
                if inp or outp:
                    stats["context_tokens"] = inp
                    stats["token_usage"] = {"input": inp, "output": outp}
            if t == "user":
                content = msg.get("content")
                if isinstance(content, str):
                    if content.strip() and "<task-notification>" not in content:
                        records.append({"id": rid, "role": "user",
                                        "content": [{"type": "text", "text": content}],
                                        "created_at": ts})
                    continue
                for b in content or []:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "text":
                        txt = str(b.get("text") or "")
                        if txt.strip() and "<task-notification>" not in txt:
                            records.append({"id": rid, "role": "user",
                                            "content": [{"type": "text", "text": txt}],
                                            "created_at": ts})
                    elif bt == "tool_result":
                        cid = str(b.get("tool_use_id") or "")
                        out = _text_of(b.get("content")) or ("（错误）" if b.get("is_error") else "（空）")
                        idx = pending.pop(cid, None) if cid else None
                        if idx is not None and 0 <= idx < len(records):
                            records[idx]["content"] = [{"type": "text", "text": out[:2000] or "（空）"}]
                            records[idx]["tool_done"] = True
                        else:
                            records.append({"id": f"{rid}:tr", "role": "tool",
                                            "content": [{"type": "text", "text": out[:2000] or "（空）"}],
                                            "created_at": ts, "tool_name": "tool", "tool_done": True})
            elif t == "assistant":
                if msg.get("stop_reason"):
                    stats["last_stop_reason"] = str(msg["stop_reason"])
                for i, b in enumerate(msg.get("content") or []):
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "thinking" and b.get("thinking"):
                        records.append({"id": f"{rid}:th{i}", "role": "thinking",
                                        "content": [{"type": "text", "text": str(b["thinking"])}],
                                        "created_at": ts})
                    elif bt == "text" and b.get("text"):
                        records.append({"id": f"{rid}:t{i}", "role": "assistant",
                                        "content": [{"type": "text", "text": str(b["text"])}],
                                        "created_at": ts})
                    elif bt == "tool_use":
                        cid = str(b.get("id") or f"{rid}:tu{i}")
                        from .translate import summarize_input
                        name = str(b.get("name") or "tool")
                        summary = summarize_input(name, b.get("input") or {})
                        records.append({"id": cid, "role": "tool",
                                        "content": [{"type": "text", "text": summary}],
                                        "created_at": ts, "tool_name": name, "tool_done": False})
                        pending[cid] = len(records) - 1
    return records, stats


def read_subagent_records(session_id: str, agent_id: str) -> tuple[Path, list[dict], dict] | None:
    """REST /agents/{aid}/turns 读取入口：返回 (会话目录, 旧→新记录, meta)。"""
    found = find_agent_paths(session_id, agent_id)
    if found is None:
        return None
    path, sub_dir = found
    records, stats = parse_agent_jsonl(path)
    meta: dict = {"agent_id": agent_id, "readonly": True}
    mp = _safe_join(sub_dir, f"agent-{agent_id}.meta.json")
    if mp is not None and mp.is_file():
        try:
            loaded = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                meta.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    meta.setdefault("subagent_type", meta.get("agentType") or "general-purpose")
    if stats["token_usage"]["input"] or stats["token_usage"]["output"]:
        meta["usage"] = {
            "context_tokens": stats["context_tokens"],
            "token_usage": stats["token_usage"],
        }
    return sub_dir.parent, records, meta


def _read_meta(sub_dir: Path, aid: str) -> dict:
    mp = _safe_join(sub_dir, f"agent-{aid}.meta.json")
    if mp is None or not mp.is_file():
        return {}
    try:
        d = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _is_jsonl_finished(path: Path) -> bool:
    """末行非空 JSON 是否为终态（assistant end_turn / API 错误终止）。"""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            tail = f.read().splitlines()
        for raw in reversed(tail):
            raw = raw.strip()
            if not raw:
                continue
            d = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(d, dict) or d.get("type") == "attachment":
                continue
            msg = d.get("message") or {}
            if d.get("type") == "assistant":
                return bool(msg.get("stop_reason") == "end_turn" or d.get("isApiErrorMessage"))
            return False
    except (OSError, json.JSONDecodeError):
        pass
    return False


class ClaudeSubagentTracker:
    """每会话一个：把 Agent/Task 工具生命周期翻译成 subagent.* ops，
    并对异步子代理按字节偏移 tail `agent-<aid>.jsonl` 直到完成。"""

    def __init__(self, session_id: str, projects_root: Path | None = None) -> None:
        self.session_id = session_id
        self._root = projects_root
        self.ops_tracker = SubagentOpsTracker()
        self.pending_tools: dict[str, dict] = {}   # tool_use_id → {summary, subagent_type}
        self.agents: dict[str, dict] = {}          # agent_id → {tool_use_id, subagent_type, offset, buf, emitted, usage, finished}
        self._tool_to_agent: dict[str, str] = {}

    def _subagents_dir(self) -> Path | None:
        if self._root is not None:
            for proj in self._root.iterdir() if self._root.is_dir() else []:
                cand = proj / self.session_id / "subagents"
                if cand.is_dir():
                    return cand
            return None
        sdir = find_session_dir(self.session_id)
        return (sdir / "subagents") if sdir is not None else None

    def has_running(self) -> bool:
        return any(not a.get("finished") for a in self.agents.values())

    def on_tool_use(self, tool_use_id: str, name: str, inp: dict) -> str:
        summary = summarize_agent_input(inp)
        stype = str((inp or {}).get("subagent_type") or "general-purpose")
        self.pending_tools[tool_use_id] = {"summary": summary, "subagent_type": stype}
        return summary

    def on_tool_result(self, tool_use_id: str, tool_use_result) -> tuple[list[dict], bool, str]:
        """返回 (subagent_ops, keep_tool_running, summary_suffix)。"""
        info = self.pending_tools.pop(tool_use_id, {})
        if not isinstance(tool_use_result, dict):
            return [], False, ""
        raw_aid = tool_use_result.get("agentId")
        if not raw_aid:
            return [], False, ""
        aid = safe_agent_id(raw_aid)
        status = str(tool_use_result.get("status") or "")
        is_async = status == "async_launched" or bool(tool_use_result.get("isAsync"))
        sub_dir = self._subagents_dir()
        meta = _read_meta(sub_dir, aid) if sub_dir is not None else {}
        stype = (str(tool_use_result.get("agentType") or "")
                 or str(info.get("subagent_type") or "")
                 or str(meta.get("agentType") or "general-purpose"))

        st = self.agents.setdefault(aid, {
            "tool_use_id": tool_use_id, "subagent_type": stype,
            "offset": 0, "buf": b"", "emitted": 0, "usage": {}, "finished": False,
        })
        self._tool_to_agent[tool_use_id] = aid
        st["subagent_type"] = stype
        parent = str(tool_use_id or "")
        ops = self.ops_tracker.ensure_started(aid, stype, parent)

        if is_async:
            # 异步启动：工具帧保持 running，等子代理真正完成再收尾
            return ops, True, "（后台运行中）"

        # 同步完成：usage 归一 + finished
        usage = self._normalize_usage(tool_use_result.get("usage"), tool_use_result.get("totalTokens"))
        if usage:
            st["usage"] = usage
            self.ops_tracker.states.setdefault(aid, {}).update(usage)
        content_text = _text_of(tool_use_result.get("content"))
        if content_text:
            ops.extend(self.ops_tracker.event(
                aid, "AgentResult", {"text": content_text[:2000], "status": "completed"},
                stype, parent))
        ops.extend(self.ops_tracker.finish(aid, stype, parent, st.get("usage")))
        st["finished"] = True
        return ops, False, ""

    @staticmethod
    def _normalize_usage(raw, total_tokens=None) -> dict:
        out: dict = {}
        if isinstance(raw, dict):
            inp = (raw.get("input_tokens", 0) or 0) + \
                  (raw.get("cache_read_input_tokens", 0) or 0) + \
                  (raw.get("cache_creation_input_tokens", 0) or 0)
            outp = raw.get("output_tokens", 0) or 0
            if inp or outp:
                out["context_tokens"] = inp
                out["token_usage"] = {"input": inp, "output": outp}
        elif isinstance(total_tokens, (int, float)) and total_tokens > 0:
            out["context_tokens"] = int(total_tokens)
        return out

    def poll(self) -> list[dict]:
        """扫描运行中的异步子代理转录增量与完成状态（无新内容时零开销）。"""
        sub_dir = self._subagents_dir()
        if sub_dir is None:
            return []
        ops: list[dict] = []
        for aid, st in self.agents.items():
            if st.get("finished"):
                continue
            parent = str(st.get("tool_use_id") or "")
            stype = str(st.get("subagent_type") or "general-purpose")
            meta = _read_meta(sub_dir, aid)
            if meta.get("agentType") and stype == "general-purpose":
                stype = str(meta["agentType"])
                st["subagent_type"] = stype
            path = _safe_join(sub_dir, f"agent-{aid}.jsonl")
            new_records: list[dict] = []
            if path is not None and path.is_file():
                new_records, usage_stats = self._tail_records(path, st)
                if usage_stats.get("token_usage", {}).get("input") or usage_stats.get("token_usage", {}).get("output"):
                    st["usage"] = {
                        "context_tokens": usage_stats["context_tokens"],
                        "token_usage": usage_stats["token_usage"],
                    }
                    self.ops_tracker.states.setdefault(aid, {}).update(st["usage"])
            for rec in new_records:
                role = rec.get("role")
                if role == "thinking":
                    txt = _text_of(rec.get("content"))
                    ops.extend(self.ops_tracker.event(aid, "thinking", {"text": txt}, stype, parent))
                elif role == "assistant":
                    txt = _text_of(rec.get("content"))
                    ops.extend(self.ops_tracker.event(aid, "text", {"text": txt}, stype, parent))
                elif role == "tool":
                    ops.extend(self.ops_tracker.event(
                        aid, "tool_use",
                        {"tool_name": rec.get("tool_name", ""), "text": _text_of(rec.get("content"))},
                        stype, parent))
            finished = bool(meta.get("finished"))
            if not finished and new_records and path is not None:
                finished = _is_jsonl_finished(path)
            if finished:
                ops.extend(self.ops_tracker.finish(aid, stype, parent, st.get("usage")))
                st["finished"] = True
        return ops

    def _tail_records(self, path: Path, st: dict) -> tuple[list[dict], dict]:
        try:
            size = path.stat().st_size
            if size < st["offset"]:
                st["offset"] = 0
                st["buf"] = b""
            if size == st["offset"] and not st["buf"]:
                return [], {}
            with path.open("rb") as f:
                f.seek(st["offset"])
                chunk = f.read()
        except OSError:
            return [], {}
        st["offset"] += len(chunk)
        data = st["buf"] + chunk
        lines = data.split(b"\n")
        st["buf"] = lines.pop()
        # 末尾无换行说明最后一行可能尚未写完：若该行为 assistant end_turn，
        # 仍需可见，因此解析完整行 + 可解析的末行（不写回半行偏移）
        recs: list[dict] = []
        stats: dict = {}
        for raw in lines:
            if not raw.strip():
                continue
            recs.extend(_parse_single_line(raw, len(recs)))
        # 从完整 records 里取末态 usage 太重；增量行轻量提取 usage
        for raw in lines:
            if b'"usage"' in raw:
                try:
                    d = json.loads(raw.decode("utf-8", errors="replace"))
                    u = ((d.get("message") or {}).get("usage")) or {}
                    inp = (u.get("input_tokens", 0) or 0) + \
                          (u.get("cache_read_input_tokens", 0) or 0) + \
                          (u.get("cache_creation_input_tokens", 0) or 0)
                    outp = u.get("output_tokens", 0) or 0
                    if inp or outp:
                        stats = {"context_tokens": inp, "token_usage": {"input": inp, "output": outp}}
                except json.JSONDecodeError:
                    pass
        return recs, stats


def _parse_single_line(raw: bytes, seq: int) -> list[dict]:
    """单行进 canonical records（供增量 tail 用）。"""
    try:
        d = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return []
    if not isinstance(d, dict) or d.get("type") not in ("user", "assistant"):
        return []
    msg = d.get("message") or {}
    ts = d.get("timestamp") or ""
    rid = str(d.get("uuid") or f"inc{seq}")
    out: list[dict] = []
    if d["type"] == "assistant":
        for i, b in enumerate(msg.get("content") or []):
            if not isinstance(b, dict):
                continue
            if b.get("type") == "thinking" and b.get("thinking"):
                out.append({"id": f"{rid}:th{i}", "role": "thinking",
                            "content": [{"type": "text", "text": str(b["thinking"])}], "created_at": ts})
            elif b.get("type") == "text" and b.get("text"):
                out.append({"id": f"{rid}:t{i}", "role": "assistant",
                            "content": [{"type": "text", "text": str(b["text"])}], "created_at": ts})
            elif b.get("type") == "tool_use":
                from .translate import summarize_input
                name = str(b.get("name") or "tool")
                out.append({"id": str(b.get("id") or f"{rid}:tu{i}"), "role": "tool",
                            "content": [{"type": "text", "text": summarize_input(name, b.get("input") or {})}],
                            "created_at": ts, "tool_name": name, "tool_done": False})
    return out
