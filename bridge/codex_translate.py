"""codex app-server 通知 → kimi transcript.ops 翻译。

帧 id：agentMessage item → itemId；commandExecution → "tool:<itemId>"。
codex 原生 token 级 delta → append op（比 claude 后端体验好）。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("uvicorn")


def _collab_tool_frame(item: dict) -> dict:
    """collabAgentToolCall / subAgentActivity → 主对话工具帧（摘要友好）。"""
    from .codex_subagents import collab_agent_type
    it = item.get("type")
    fid = f"tool:{item.get('id', '')}"
    if it == "subAgentActivity":
        kind = str(item.get("kind") or "started")
        apath = str(item.get("agentPath") or "")
        return {"frameId": fid, "kind": "tool", "role": "assistant",
                "name": "Agent", "state": "done" if kind in ("completed", "interrupted") else "running",
                "display": {"summary": f"[{collab_agent_type(item)}] {kind}"}}
    tool = str(item.get("tool") or "collabAgent")
    prompt = str(item.get("prompt") or "").strip().splitlines()
    first = prompt[0][:160] if prompt else ""
    summary = f"[{tool}] {first}" if first else f"[{tool}] 子代理协作"
    # spawnAgent 工具返回只代表子代理已启动，子代理本身仍在后台跑
    done = (item.get("status") in ("completed", "failed", "interrupted")
            and tool not in ("spawnAgent", "sendInput", "resumeAgent", "followupTask"))
    return {"frameId": fid, "kind": "tool", "role": "assistant",
            "name": "Agent", "state": "done" if done else "running",
            "display": {"summary": summary}}


@dataclass
class CodexTranslator:
    """每 thread 一个。handle(method, params) → (ops, meta_events, turn_done)"""

    turn_open: bool = False
    frames: dict = field(default_factory=dict)
    order: list = field(default_factory=list)
    busy_changed: list = field(default_factory=list)  # 副作用：busy 状态变化队列
    subagent_tracker: Any = None  # 可选 CodexSubagentTracker（FEAT-UNIFIED-SUBAGENTS）

    def _touch(self, f: dict) -> None:
        fid = f["frameId"]
        if fid not in self.frames:
            self.frames[fid] = f
            self.order.append(fid)
            self.order = self.order[-50:]
            for stale in [k for k in self.frames if k not in self.order]:
                del self.frames[stale]

    def handle(self, method: str, p: dict) -> tuple[list, list, bool]:
        ops: list = []
        metas: list = []
        turn_done = False

        if method == "turn/started":
            self.turn_open = True
            self.busy_changed.append(True)
            ops.append({"op": "turn.upsert", "turn": {"state": "running"}})

        elif method == "item/started":
            item = p.get("item") or {}
            it = item.get("type")
            if it == "agentMessage":
                f = {"frameId": item["id"], "kind": "text", "role": "assistant", "text": ""}
                self._touch(f)
                ops.append({"op": "frame.upsert", "turnId": "current", "frame": f})
            elif it == "commandExecution":
                f = {"frameId": f"tool:{item['id']}", "kind": "tool", "role": "assistant",
                     "name": "Bash", "state": "running",
                     "display": {"summary": "$ " + str(item.get("command", ""))[:200]}}
                self._touch(f)
                ops.append({"op": "frame.upsert", "turnId": "current", "frame": f})
            elif it in ("collabAgentToolCall", "subAgentActivity"):
                f = _collab_tool_frame(item)
                self._touch(f)
                ops.append({"op": "frame.upsert", "turnId": "current", "frame": f})
                if self.subagent_tracker is not None:
                    ops.extend(self.subagent_tracker.handle_collab_item(method, item))

        elif method == "item/agentMessage/delta":
            fid = p.get("itemId", "")
            delta = p.get("delta", "")
            f = self.frames.get(fid)
            if f and delta:
                off = len(f["text"])
                f["text"] += delta
                ops.append({"op": "append", "target": {"type": "frame", "frameId": fid},
                            "offset": off, "text": delta})

        elif method == "item/completed":
            item = p.get("item") or {}
            it = item.get("type")
            if it == "agentMessage":
                fid = item.get("id", "")
                f = self.frames.get(fid)
                if f:
                    f["text"] = item.get("text", f["text"])
                    ops.append({"op": "frame.upsert", "turnId": "current", "frame": f})
            elif it == "commandExecution":
                fid = f"tool:{item.get('id','')}"
                f = self.frames.get(fid)
                if f:
                    f["state"] = "done"
                    out = str(item.get("aggregatedOutput", "") or "")[:60].replace("\n", " ")
                    if out:
                        f["display"]["summary"] = f["display"]["summary"] + " → " + out
                    ops.append({"op": "frame.upsert", "turnId": "current", "frame": f})
            elif it in ("collabAgentToolCall", "subAgentActivity"):
                fid = f"tool:{item.get('id', '')}"
                nf = _collab_tool_frame(item)
                f = self.frames.get(fid) or nf
                f["state"] = nf["state"]
                f["display"] = nf["display"]
                self._touch(f)
                ops.append({"op": "frame.upsert", "turnId": "current", "frame": f})
                if self.subagent_tracker is not None:
                    ops.extend(self.subagent_tracker.handle_collab_item(method, item))

        elif method == "turn/completed":
            turn = p.get("turn") or {}
            status = turn.get("status", "")
            state = {"completed": "completed", "failed": "failed",
                     "cancelled": "cancelled", "interrupted": "cancelled"}.get(status, "failed")
            err = (turn.get("error") or {}).get("message") if state == "failed" else None
            self.turn_open = False
            turn_done = True
            self.busy_changed.append(False)
            ops.append({"op": "turn.upsert", "turn": {"state": state, "error": err}})
            metas.append({"phase": {"kind": "ended", "stream": ""}})
            if self.subagent_tracker is not None:
                # spawnAgent/subAgentActivity 为异步执行：主轮次正常 completed
                # 不代表子线程结束，子代理由其自身 turn/completed 驱动 finished；
                # 仅主轮次失败/取消时按中断语义终结仍在运行的子代理。
                if state in ("failed", "cancelled"):
                    ops.extend(self.subagent_tracker.flush())

        elif method == "error":
            # 顶层错误通知。codex 会在 error 上带 willRetry：
            # - willRetry=True：codex 在当前 turn 内部自动重试（turn_id 不变），
            #   不发 turn/completed，也不重发 turn/started，turn 仍处于 running；
            #   此时绝不能终结 turn / 清 busy / 广播失败终态。
            # - willRetry=False 或缺省（老版本 codex）：确为不可恢复错误，终结当前 turn。
            if p.get("willRetry") is True:
                errmsg = ((p.get("error") or {}).get("message")) or "unknown error"
                log.debug("codex error notification with willRetry=True (%s); "
                          "turn 保持 running，等待 codex 自动重试", errmsg[:120])
                # 保持 turn_open=True，不写 busy_changed，不置 turn_done，
                # 不 emit 终结性 turn.upsert(failed) —— 让调用方维持 busy 状态。
                return ops, metas, turn_done
            errmsg = ((p.get("error") or {}).get("message")) or "unknown error"
            if self.turn_open:
                self.turn_open = False
                self.busy_changed.append(False)
                ops.append({"op": "turn.upsert",
                            "turn": {"state": "failed", "error": errmsg[:120]}})
                metas.append({"phase": {"kind": "ended", "stream": ""}})
                turn_done = True

        elif method == "thread/tokenUsage/updated":
            # tokenUsage.total 是全会话累计（每轮重发上下文，累计只增不减，1M 窗口的会话能涨到几 M）；
            # app 显示的"上下文用量"必须用 last（当前轮实际上下文），否则永远显示爆表
            tu = p.get("tokenUsage") or {}
            last = tu.get("last") or {}
            if last.get("totalTokens"):
                metas.append({"usage": {"total_tokens": last["totalTokens"]}})
            window = tu.get("modelContextWindow") or 0
            if window:
                metas.append({"context_window": window})

        return ops, metas, turn_done

    def snapshot_frames(self) -> list:
        return [self.frames[fid] for fid in self.order if fid in self.frames]
