"""[DEPRECATED] kimi 后端（E2 第三 provider）：ACP 子进程会话的最小可用后端。

DEPRECATED 2026-11-24：SDK 适配器（kimi_sdk_backend.py）已灰度默认，本模块
仅作 KIMI_CLI_ADAPTER=acp / SDK 不可用时的回退路径保留，新功能不再投放；
连续两个发布周期无 acp 流量后删除（验收文档 docs/kimi-sdk-bridge.md §4）。

复用 claude api 路径（jsonl_store 找不到 transcript 时全部优雅降级）：
列表/删除/归档/元数据走 session_meta；消息历史 v1 为空（kimi 侧自存，
app 暂不可见）；undo/fork/compact 返回"会话不存在"类错误。权限审批经
bridge 标准通道（manual 模式在 app 出审批卡，放权自动批准）。
"""
from __future__ import annotations

import asyncio
import json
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
        self.provider.on_assistant_message = self._record_assistant

    # ---------- ACP 消息落盘：CLI 不写 wire，正文经 provider 回调 ----------
    from . import config as _config
    _MSG_DIR = _config.BRIDGE_DIR / "messages"

    def _msg_path(self) -> Path:
        self._MSG_DIR.mkdir(parents=True, exist_ok=True)
        return self._MSG_DIR / f"{self.session_id}.jsonl"

    def _append_msg(self, role: str, text: str) -> None:
        rec = {"role": role,
               "content": [{"type": "text", "text": text}],
               "created_at": datetime.now(timezone.utc).isoformat()}
        with self._msg_path().open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        # 活性信号：桥自存 wire（ACP 模式 CLI 不落 wire.jsonl，见
        # provider/kimi.py FIX-9102C）追加即上报，供账本 session_activity 消费
        try:
            from . import wire_activity
            wire_activity.notify(self.session_id, self._msg_path(),
                                 turn_hint="running")
        except Exception:
            pass

    def _record_assistant(self, text: str) -> None:
        try:
            self._append_msg("assistant", text)
        except Exception:
            pass

    async def read_messages(self, page_size: int = 100,
                            before_id: str = "") -> tuple[list, int]:
        """ACP 消息档优先；空档回落 wire 翻译（老会话兼容）。"""
        path = self._msg_path()
        records: list[dict] = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                records.append({"id": "", "role": d.get("role", ""),
                                "content": d.get("content") or [],
                                "created_at": d.get("created_at", "")})
        if records:
            items = records[::-1]
            if before_id:
                for i, m in enumerate(items):
                    if m["id"] == before_id:
                        items = items[i + 1:]
                        break
            return items[:page_size], len(records)
        from . import kimi_messages
        return kimi_messages.read_messages(self.session_id, page_size, before_id)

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
        resume_id = ""
        acpid = self._msg_path().with_suffix(".acpid")
        if acpid.exists():
            resume_id = acpid.read_text(encoding="utf-8").strip()
        await self.provider.spawn(self.session_id, cwd, model, permission_mode,
                                  resume_id=resume_id)
        if self.provider.acp_session_id:
            try:
                acpid.write_text(self.provider.acp_session_id,
                                 encoding="utf-8")
            except Exception:
                pass
        self._proc_cfg = cfg

    async def send(self, content: list, model: str, plan_mode: bool,
                   permission_mode: str) -> str:
        self.last_touch = time.time()
        async with self._lock:
            if self.busy:
                if len(self.queue) >= QUEUE_LIMIT:
                    return "queue_full"
                self.queue.append({"prompt_id": uuid.uuid4().hex,
                                   "content": content, "model": model,
                                   "created_at": datetime.now(
                                       timezone.utc).isoformat(),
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
        text = "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
        if text.strip():
            try:
                self._append_msg("user", text)
            except Exception:
                pass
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
                content = nxt["content"]
                if nxt.pop("steered", False):
                    # 排队注入 flush：steer 过的消息前导标记后立即续发
                    content = _inject_prefix(content)
                await self.ensure_proc(nxt["model"], nxt["permission_mode"],
                                       nxt["plan_mode"])
                await self._run(content)
            else:
                self.busy = False
                await self.hub.work_changed(self.session_id, False)

    def queue_state(self) -> dict:
        """FIX-20261121-5：补齐 kimi queue_state（对齐 codex/claude 形状）。

        此前 GET /sessions/{id}/prompts?status=queued 在 kimi 会话已入队时
        调 sess.queue_state() 直接 AttributeError → 500（同 codex 先例）。"""
        return {"queued": [{"prompt_id": q["prompt_id"], "content": q["content"],
                            "created_at": q.get("created_at", "")}
                           for q in self.queue],
                "active": self.active}

    async def steer(self, prompt_ids: list[str]) -> tuple[list[str], str]:
        """排队注入 steering（对齐 claude/codex 返回契约 (steered_ids, msg)）。

        kimi ACP 无 mid-turn 注入（turn.agent_busy 拒绝）也无 session/cancel
        （Method not found），协议证据见 provider/kimi.py 模块 docstring。
        故 steer = 诚实排队语义：被注入消息标记 steered 并提到队首，当前轮
        结束后 _turn flush 自动续发（前导标记见 _inject_prefix），回执经
        hub 广播（op=steer.queued）。成功 msg 为说明文本，api_sessions 层
        据 is_kimi + steered 非空转 status:queued + position 给 app。
        队列仅存内存（session_meta.update 白名单外字段不落盘，持久化需改
        session_meta.py——超出本任务改动范围，桥重启丢失与既有排队语义一致）。
        """
        async with self._lock:
            if not self.busy or self.active is None:
                return [], "no active turn to steer"
            by_id = {q["prompt_id"]: q for q in self.queue}
            requested_ids = list(dict.fromkeys(prompt_ids))
            missing = [pid for pid in requested_ids if pid not in by_id]
            if missing:
                return [], "queued prompt(s) not found: " + ", ".join(missing)
            promoted: list[dict] = []
            for pid in requested_ids:
                entry = by_id[pid]
                if not entry.get("steered"):
                    entry["steered"] = True
                    self.queue.remove(entry)
                    promoted.append(entry)
            self.queue[:0] = promoted
            position = self.queue.index(by_id[requested_ids[0]]) + 1
            try:
                await self.hub.broadcast_ops(self.session_id, [
                    {"op": "steer.queued", "prompt_ids": requested_ids,
                     "position": position}])
            except Exception:
                pass  # 回执广播尽力而为，不影响注入本身
            return requested_ids, (
                f"已排队注入：当前轮结束后自动续发（第 {position} 位）"
                "——kimi ACP 无 mid-turn 注入，非即时生效")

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


# ---------- steer：排队注入（协议事实见 provider/kimi.py 模块 docstring） ----------
STEER_MARK = "【实时注入·当前轮已结束】"
QUEUE_LIMIT = 10


def _inject_prefix(content: list) -> list:
    """给注入消息加前导标记（取首个 text 块前置，无 text 块则插入）。"""
    out = list(content)
    for i, block in enumerate(out):
        if block.get("type") == "text":
            out[i] = {**block,
                      "text": STEER_MARK + block.get("text", "")}
            return out
    out.insert(0, {"type": "text", "text": STEER_MARK})
    return out
