"""kimi 后端（E2 第三 provider）：ACP 子进程会话的最小可用后端。

复用 claude api 路径（jsonl_store 找不到 transcript 时全部优雅降级）：
列表/删除/归档/元数据走 session_meta；消息历史 v1 为空（kimi 侧自存，
app 暂不可见）；undo/fork/compact 返回"会话不存在"类错误。权限审批经
bridge 标准通道（manual 模式在 app 出审批卡，放权自动批准）。
"""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import session_meta
from .provider.kimi import KimiProvider
from .ws import hub


class KimiSession:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.hub = hub
        self.provider = KimiProvider()
        self.busy = False
        self.last_touch = time.time()
        self.queue: list[dict] = []
        self.active: dict | None = None
        self.pending_approvals: dict[str, dict] = {}
        self.pending_questions: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._proc_cfg: tuple | None = None
        self._wire_permission()

    # ---------- 权限：manual 走 bridge 标准审批通道；放权=默认自动批准 ----------
    def _wire_permission(self) -> None:
        async def on_perm(tool_name, tool_input, rid):
            if self._mode in ("auto", "yolo"):
                return None                       # provider 默认 approve_always
            entry_id = uuid.uuid4().hex[:12]
            fut: asyncio.Future = asyncio.get_event_loop().create_future()
            self.pending_approvals[entry_id] = {
                "fut": fut, "tool_input": tool_input, "approval_id": entry_id,
                "tool_name": tool_name, "action": "execute",
                "tool_input_display": {"summary": f"{tool_name}: "
                                       + str(tool_input)[:120]},
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            await self.hub.broadcast_ops(self.session_id, [])
            try:
                decision = await asyncio.wait_for(fut, 600)
            except asyncio.TimeoutError:
                decision = {"behavior": "deny", "message": "审批超时"}
            finally:
                self.pending_approvals.pop(entry_id, None)
            if decision.get("behavior") == "allow":
                return {"outcome": {"outcome": "selected",
                                    "optionId": "approve_always"}}
            return {"outcome": {"outcome": "cancelled"}}
        self.provider.on_permission_request = on_perm

    _mode = "auto"

    # ---------- 生命周期 ----------
    async def ensure_proc(self, model: str = "", permission_mode: str = "auto",
                          plan_mode: bool = False) -> None:
        cfg = (model, permission_mode, plan_mode)
        self._mode = permission_mode
        if self.provider.proc and self.provider.proc.returncode is None:
            if self._proc_cfg == cfg:
                return
            await self.stop()
        meta = session_meta.get(self.session_id)
        wt = meta["worktree_path"] if meta["worktree_state"] == "ready" else ""
        cwd = wt or meta["cwd"] or str(Path.home())
        await self.provider.spawn(self.session_id, cwd, model, permission_mode)
        self._proc_cfg = cfg

    async def send(self, content: list, model: str, plan_mode: bool,
                   permission_mode: str) -> str:
        self.last_touch = time.time()
        async with self._lock:
            if self.busy:
                self.queue.append({"content": content, "model": model,
                                   "plan_mode": plan_mode,
                                   "permission_mode": permission_mode})
                return "queued"
            await self.ensure_proc(model, permission_mode, plan_mode)
            await self._run(content)
            return "running"

    async def _run(self, content: list) -> None:
        self.active = {"content": content,
                       "created_at": datetime.now(timezone.utc).isoformat()}
        self.busy = True
        await self.hub.work_changed(self.session_id, True)
        asyncio.create_task(self._turn(content))

    async def _turn(self, content: list) -> None:
        try:
            await self.provider.send(content)
        except Exception as e:
            await self.hub.broadcast_ops(self.session_id, [
                {"op": "turn.upsert", "turn": {
                    "state": "failed",
                    "error": f"kimi turn 失败: {e}"}}])
        async with self._lock:
            self.active = None
            if self.queue:
                nxt = self.queue.pop(0)
                await self.ensure_proc(nxt["model"], nxt["permission_mode"],
                                       nxt["plan_mode"])
                await self._run(nxt["content"])
            else:
                self.busy = False
                await self.hub.work_changed(self.session_id, False)

    async def stop(self) -> None:
        await self.provider.stop()
        self._proc_cfg = None

    async def interrupt(self) -> None:
        await self.stop()
        self.busy = False
        self.active = None
        self.queue.clear()
        await self.hub.broadcast_ops(
            self.session_id, [{"op": "turn.upsert", "turn": {"state": "cancelled"}}])
        await self.hub.work_changed(self.session_id, False)

    def decide_approval(self, approval_id: str, approved: bool) -> bool:
        entry = self.pending_approvals.get(approval_id)
        if not entry or entry["fut"].done():
            return False
        entry["fut"].set_result(
            {"behavior": "allow" if approved else "deny",
             "message": "" if approved else "用户拒绝"})
        return True


class KimiRegistry:
    """与 Registry/CodexRegistry 同形：get/busy/sessions/pending_interaction。"""

    def __init__(self):
        self.sessions: dict[str, KimiSession] = {}

    def get(self, session_id: str) -> KimiSession:
        s = self.sessions.get(session_id)
        if not s:
            s = KimiSession(session_id)
            self.sessions[session_id] = s
        return s

    def busy(self, session_id: str) -> bool:
        s = self.sessions.get(session_id)
        return bool(s and s.busy)

    def pending_interaction(self, session_id: str) -> str:
        s = self.sessions.get(session_id)
        if not s:
            return "none"
        if s.pending_approvals:
            return "approval"
        if s.pending_questions:
            return "question"
        return "none"


registry = KimiRegistry()
hub.sessions = registry.sessions   # WS reset 快照读取用
