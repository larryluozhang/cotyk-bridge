"""codex 后端：实现与 claude 后端相同的桥接接口（BRIDGE_BACKEND=codex 时启用）。

与 claude 后端的差别：无自管进程/jsonl——全部走 codex app-server JSON-RPC。
审批/问答：app-server 的 ServerRequest（method+id）→ pending map → 决策后 respond。
"""
from __future__ import annotations

import asyncio
import json
import time
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import session_meta
from .codex_rpc import CodexRpc
from .codex_translate import CodexTranslator
from .ws import hub

rpc = CodexRpc()

APPROVAL_POLICY = {"manual": "on-request", "yolo": "on-failure", "auto": "never"}


def _context_limit() -> int:
    try:
        cfg = tomllib.loads(Path.home().joinpath(".codex/config.toml").read_text())
        return int(cfg.get("model_context_window", 0))
    except (OSError, tomllib.TOMLDecodeError, ValueError):
        return 0


class CodexSession:
    def __init__(self, thread_id: str):
        self.thread_id = thread_id
        self.translator = CodexTranslator()
        self.queue: list[dict] = []
        self.active: dict | None = None
        self.active_turn_id: str | None = None
        self.busy = False
        self.last_touch = time.time()
        self.pending_approvals: dict[str, dict] = {}
        self.pending_questions: dict[str, dict] = {}
        self.context_tokens = 0
        self._resumed = False
        self._lock = asyncio.Lock()

    async def send(self, content: list[dict], model: str, plan_mode: bool,
                   permission_mode: str) -> str:
        self.last_touch = time.time()
        async with self._lock:
            if self.busy:
                self.queue.append({"prompt_id": uuid.uuid4().hex,
                                   "content": content,
                                   "created_at": datetime.now(timezone.utc).isoformat(),
                                   "model": model, "permission_mode": permission_mode})
                return "queued"
            await self._start_turn(content, model, permission_mode)
            return "running"

    async def _start_turn(self, content: list[dict], model: str, permission_mode: str) -> None:
        await rpc.start()
        text = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
        if not self._resumed:
            try:
                await rpc.call("thread/resume", {
                    "threadId": self.thread_id,
                    "approvalPolicy": APPROVAL_POLICY.get(permission_mode, "on-request"),
                    "sandboxPolicy": {"type": "dangerFullAccess"}})
            except RuntimeError as e:
                # "already has an active writer" = 已加载，直接用；其他错误也先尝试 turn
                if "active writer" not in str(e):
                    pass
            self._resumed = True
        params: dict = {"threadId": self.thread_id,
                        "input": [{"type": "text", "text": text}]}
        if model:
            params["model"] = model.split("/")[-1]
        try:
            result = await rpc.call("turn/start", params)
        except RuntimeError as e:
            if "thread not found" in str(e):
                # app-server 重启后内存里没了：resume 从 rollout 文件恢复再试一次
                await rpc.call("thread/resume", {"threadId": self.thread_id})
                result = await rpc.call("turn/start", params)
            else:
                raise
        turn = (result or {}).get("turn") or {}
        self.active_turn_id = turn.get("id") or None
        self.active = {"content": content,
                       "created_at": datetime.now(timezone.utc).isoformat()}
        self.busy = True
        await hub.work_changed(self.thread_id, True)

    async def _turn_done(self) -> None:
        async with self._lock:
            self.active = None
            self.active_turn_id = None
            if self.queue:
                nxt = self.queue.pop(0)
                await self._start_turn(nxt["content"], nxt.get("model", ""),
                                       nxt.get("permission_mode", "manual"))
            else:
                self.busy = False
                await hub.work_changed(self.thread_id, False)

    async def steer(self, prompt_ids: list[str]) -> tuple[list[str], str]:
        """Steer in request order; failed or unprocessed prompts remain queued."""
        async with self._lock:
            if not self.busy or self.active is None:
                return [], "no active turn to steer"
            if not self.active_turn_id:
                return [], "active Codex turn has no turn id; prompts remain queued"
            by_id = {q["prompt_id"]: q for q in self.queue}
            requested_ids = list(dict.fromkeys(prompt_ids))
            missing = [pid for pid in requested_ids if pid not in by_id]
            if missing:
                return [], "queued prompt(s) not found: " + ", ".join(missing)
            steered = []
            for pid in requested_ids:
                prompt = by_id[pid]
                text = "\n".join(b.get("text", "") for b in prompt["content"]
                                 if b.get("type") == "text")
                try:
                    await rpc.call("turn/steer", {
                        "threadId": self.thread_id,
                        "expectedTurnId": self.active_turn_id,
                        "input": [{"type": "text", "text": text}],
                        "clientUserMessageId": pid})
                except (RuntimeError, AssertionError, BrokenPipeError,
                        ConnectionResetError, asyncio.TimeoutError) as e:
                    msg = f"codex turn/steer failed; unsteered prompts remain queued: {e}"
                    if steered:
                        msg += "; already steered: " + ", ".join(steered)
                    return steered, msg
                self.queue.remove(prompt)
                steered.append(pid)
            return steered, ""

    def queue_state(self) -> dict:
        return {"queued": [{"prompt_id": q["prompt_id"], "content": q["content"],
                            "created_at": q["created_at"]} for q in self.queue],
                "active": self.active}

    # ---- 审批/问答（ServerRequest 处理） ----
    async def handle_server_request(self, rpc_id: int, method: str, params: dict) -> None:
        entry_id = uuid.uuid4().hex[:12]
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        if "requestUserInput" in method:
            questions = []
            for i, q in enumerate(params.get("questions") or []):
                questions.append({
                    "id": f"q{i}", "question": q.get("question", ""),
                    "header": q.get("header", ""),
                    "options": [{"id": f"q{i}o{j}", "label": o.get("label", ""),
                                 "description": o.get("description", "")}
                                for j, o in enumerate(q.get("options") or [])],
                    "allow_other": True})
            self.pending_questions[entry_id] = {
                "fut": fut, "rpc_id": rpc_id, "question_id": entry_id,
                "questions": questions,
                "created_at": datetime.now(timezone.utc).isoformat()}
        else:
            cmd = params.get("command") or params.get("reason") or ""
            if isinstance(cmd, list):
                cmd = " ".join(str(c) for c in cmd)
            self.pending_approvals[entry_id] = {
                "fut": fut, "rpc_id": rpc_id,
                "approval_id": entry_id,
                "tool_name": "Bash" if "command" in method.lower() or "exec" in method.lower() else method,
                "action": "execute",
                "tool_input_display": {"summary": str(cmd)[:200]},
                "created_at": datetime.now(timezone.utc).isoformat()}
        try:
            decision = await asyncio.wait_for(fut, 600)
        except asyncio.TimeoutError:
            decision = {"decision": "decline"}
        finally:
            self.pending_approvals.pop(entry_id, None)
            self.pending_questions.pop(entry_id, None)
        await rpc.respond(rpc_id, decision)

    def decide_approval(self, approval_id: str, approved: bool) -> bool:
        e = self.pending_approvals.get(approval_id)
        if not e or e["fut"].done():
            return False
        e["fut"].set_result({"decision": "accept" if approved else "decline"})
        return True

    def decide_question(self, question_id: str, answers: dict) -> bool:
        e = self.pending_questions.get(question_id)
        if not e or e["fut"].done():
            return False
        result = {}
        for q in e["questions"]:
            a = answers.get(q["id"])
            if not a:
                continue
            if a.get("kind") == "single":
                result[q["id"]] = {"answers": [next(
                    (o["label"] for o in q["options"] if o["id"] == a.get("option_id")), "")]}
            elif a.get("kind") == "other":
                result[q["id"]] = {"answers": [a.get("text", "")]}
        e["fut"].set_result({"answers": result})
        return True

    async def interrupt(self) -> None:
        try:
            await rpc.call("turn/interrupt", {"threadId": self.thread_id, "turnId": "current"})
        except RuntimeError:
            pass
        self.busy = False
        self.active = None
        self.active_turn_id = None
        self.queue.clear()
        await hub.broadcast_ops(self.thread_id,
                                [{"op": "turn.upsert", "turn": {"state": "cancelled"}}])
        await hub.work_changed(self.thread_id, False)

    async def stop(self) -> None:
        pass  # 无自管进程


class CodexRegistry:
    def __init__(self):
        self.sessions: dict[str, CodexSession] = {}

    def get(self, thread_id: str) -> CodexSession:
        s = self.sessions.get(thread_id)
        if not s:
            s = CodexSession(thread_id)
            self.sessions[thread_id] = s
        return s

    def busy(self, thread_id: str) -> bool:
        s = self.sessions.get(thread_id)
        return bool(s and s.busy)


registry = CodexRegistry()
hub.sessions = registry.sessions  # WS reset 快照读取用


# ---------- 通知分发 ----------
async def _on_notification(method: str, params: dict) -> None:
    tid = params.get("threadId", "")
    if not tid:
        return
    sess = registry.get(tid)
    ops, metas, turn_done = sess.translator.handle(method, params)
    if ops:
        await hub.broadcast_ops(tid, ops)
    for m in metas:
        if "usage" in m:
            sess.context_tokens = m["usage"].get("total_tokens", 0)
        await hub.broadcast_meta(tid, m)
    for b in sess.translator.busy_changed:
        await hub.work_changed(tid, b)
    sess.translator.busy_changed.clear()
    if turn_done:
        await sess._turn_done()


async def _on_server_request(rpc_id: int, method: str, params: dict) -> None:
    tid = params.get("threadId", "")
    if tid:
        await registry.get(tid).handle_server_request(rpc_id, method, params)
    else:
        await rpc.respond(rpc_id, {"decision": "decline"})


rpc.on_notification = _on_notification
rpc.on_server_request = _on_server_request


# ---------- 桥接接口函数 ----------
async def ensure_rpc() -> None:
    await rpc.start()


async def list_sessions(page_size: int = 50) -> list[dict]:
    await rpc.start()
    res = await rpc.call("thread/list", {"limit": page_size})
    items = []
    for t in res.get("data", []):
        meta = session_meta.get(t["id"])
        if meta["archived"]:
            continue
        items.append({
            "id": t["id"],
            "title": meta["title"] or (t.get("preview") or "")[:50],
            "last_prompt": t.get("preview") or "",
            "updated_at": t.get("updatedAt") or t.get("createdAt") or "",
            "busy": registry.busy(t["id"]),
            "workspace_id": session_meta.get(t["id"])["workspace_id"],
            "pending_interaction": registry.pending_interaction(t["id"]),
        })
    return items


async def create_session(cwd: str, workspace_id: str) -> dict:
    await rpc.start()
    res = await rpc.call("thread/start", {
        "cwd": cwd or str(Path.home()),
        "approvalPolicy": "on-request",
        "sandboxPolicy": {"type": "dangerFullAccess"}})
    t = res.get("thread") or {}
    tid = t.get("id", "")
    session_meta.update(tid, workspace_id=workspace_id, cwd=cwd, created_at=time.time())
    registry.get(tid)._resumed = True
    return {"id": tid, "title": "",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "workspace_id": workspace_id}


def _item_to_message(item: dict) -> dict | None:
    it = item.get("type")
    if it == "userMessage":
        content = [{"type": "text", "text": b.get("text", "")}
                   for b in (item.get("content") or []) if b.get("type") == "text"]
        role = "user"
    elif it == "agentMessage":
        content = [{"type": "text", "text": item.get("text", "")}]
        role = "assistant"
    else:
        return None
    if not any(b["text"] for b in content):
        return None
    return {"id": item.get("id", ""), "role": role, "content": content,
            "created_at": item.get("createdAt") or item.get("timestamp") or ""}


async def read_messages(thread_id: str, page_size: int = 100,
                        before_id: str | None = None) -> tuple[list[dict], int]:
    await rpc.start()
    res = await rpc.call("thread/items/list",
                         {"threadId": thread_id, "limit": page_size * 3})
    # data 元素是 {turnId, item:{...}} 包装（实测 0.153.4）
    raw_items = [(e.get("item") or e) for e in res.get("data", [])]
    msgs = [m for m in (_item_to_message(i) for i in raw_items) if m]
    # 统一成最新在前；before_id 锚定向旧翻页
    msgs.reverse()
    if before_id:
        for i, m in enumerate(msgs):
            if m["id"] == before_id:
                msgs = msgs[i + 1:]
                break
    return msgs[:page_size], min(len(msgs), page_size)


async def session_usage(thread_id: str) -> tuple[int, int]:
    sess = registry.sessions.get(thread_id)
    return (sess.context_tokens if sess else 0), _context_limit()


async def list_models() -> list[dict]:
    """列 freellmapi 池子的真实可用模型（而非 codex 内置 GPT 注册表）。

    codex 的 model/list 返回的是官方注册表，跟本机 freellmapi 后端无关；
    turn/start 传池子里的 id 才会被正确路由。
    """
    import urllib.request
    from .codex_rpc import codex_env
    limit = _context_limit()

    def _fetch() -> list[dict]:
        key = codex_env().get("FREELLMAPI_API_KEY", "")
        req = urllib.request.Request(
            "http://100.111.255.71:3001/v1/models",
            headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        return [{"provider": "freellmapi", "model": m["id"],
                 "display_name": m["id"], "max_context_size": limit}
                for m in data.get("data", [])]

    try:
        return await asyncio.to_thread(_fetch)
    except Exception:
        # 池子拉取失败：回退 codex 注册表
        await rpc.start()
        res = await rpc.call("model/list", {})
        return [{"provider": "codex", "model": m.get("model") or m.get("id", ""),
                 "display_name": m.get("displayName") or m.get("model", ""),
                 "max_context_size": limit}
                for m in res.get("data", []) if not m.get("hidden")]


async def list_workspaces() -> list[dict]:
    from collections import Counter
    await rpc.start()
    res = await rpc.call("thread/list", {"limit": 200})
    counter: Counter = Counter()
    for t in res.get("data", []):
        cwd = (t.get("cwd") or session_meta.get(t["id"])["cwd"])
        if cwd:
            counter[cwd] += 1
    from .jsonl_store import workspace_id_of
    return [{"id": workspace_id_of(cwd), "name": Path(cwd).name or cwd,
             "root": cwd, "session_count": n} for cwd, n in counter.most_common()]


async def undo(thread_id: str, count: int) -> tuple[bool, str]:
    try:
        await rpc.call("thread/rollback", {"threadId": thread_id, "numTurns": count})
        return True, f"rollback {count} turns"
    except RuntimeError as e:
        return False, str(e)


async def fork(thread_id: str) -> str | None:
    try:
        res = await rpc.call("thread/fork", {"threadId": thread_id})
        return ((res.get("thread") or {}).get("id"))
    except RuntimeError:
        return None


async def compact(thread_id: str) -> None:
    try:
        await rpc.call("thread/compact/start", {"threadId": thread_id})
    except RuntimeError:
        pass


def archive(thread_id: str) -> None:
    session_meta.update(thread_id, archived=True)
    asyncio.get_event_loop().create_task(
        rpc.call("thread/archive", {"threadId": thread_id})) if rpc.proc else None
