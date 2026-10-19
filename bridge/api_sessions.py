"""sessions / messages / profile / prompts 端点（M2：对话）。"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Query

from . import backend, jsonl_store, session_meta
from .config import envelope

# 注意：必须在进程启动后解析（launchd kickstart 后 BRIDGE_BACKEND 才确定），
# 不能在 import 期固化 registry 引用
def _registry():
    return backend.registry()

router = APIRouter(prefix="/api/v1")


@router.get("/sessions")
async def list_sessions(
    page_size: int = Query(50),
    include_archive: bool = Query(False),
    exclude_empty: bool = Query(False),
    archived_only: bool = Query(False),
):
    if backend.is_codex():
        items = await backend.list_sessions(page_size)
        return envelope({"items": items, "total": len(items)})
    items = []
    for s in jsonl_store.list_sessions():
        meta = session_meta.get(s["id"])
        archived = meta["archived"]
        if archived_only and not archived:
            continue
        if not include_archive and not archived_only and archived:
            continue
        items.append(
            {
                "id": s["id"],
                "title": meta["title"] or s["title"],
                "last_prompt": s["last_prompt"],
                "updated_at": s["updated_at"],
                "busy": _registry().busy(s["id"]),
                "workspace_id": s["workspace_id"],
                "pending_interaction": _registry().pending_interaction(s["id"]),
            }
        )
    # bridge 侧新建但尚无 jsonl 的会话（M2 才有内容）
    known = {s["id"] for s in items}
    for f in session_meta.SESSIONS_META_DIR.glob("*.json"):
        sid = f.stem
        if sid not in known and not session_meta.get(sid)["archived"]:
            m = session_meta.get(sid)
            items.append(
                {
                    "id": sid,
                    "title": m["title"],
                    "last_prompt": "",
                    "updated_at": datetime.fromtimestamp(
                        m["created_at"] or time.time(), timezone.utc
                    ).isoformat(),
                    "busy": False,
                    "workspace_id": m["workspace_id"],
                    "pending_interaction": _registry().pending_interaction(sid),
                }
            )
    items = items[:page_size]
    return envelope({"items": items, "total": len(items)})


@router.post("/sessions")
async def create_session(body: dict):
    cwd = ((body.get("metadata") or {}).get("cwd")) or ""
    if backend.is_codex():
        return envelope(await backend.create_session(
            cwd, body.get("workspace_id") or ""))
    workspace_id = body.get("workspace_id") or (
        jsonl_store.workspace_id_of(cwd) if cwd else ""
    )
    sid = str(uuid.uuid4())
    session_meta.update(
        sid, workspace_id=workspace_id, cwd=cwd, created_at=time.time()
    )
    return envelope(
        {
            "id": sid,
            "title": "",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "workspace_id": workspace_id,
        }
    )


@router.get("/sessions/{session_id}")
async def get_session(session_id: str):
    if backend.is_codex():
        tokens, limit = await backend.session_usage(session_id)
        return envelope({"id": session_id,
                         "usage": {"context_tokens": tokens, "context_limit": limit}})
    tokens, limit = jsonl_store.session_usage(session_id)
    return envelope(
        {"id": session_id, "usage": {"context_tokens": tokens, "context_limit": limit}}
    )


@router.get("/sessions/{session_id}/messages")
async def get_messages(
    session_id: str,
    page_size: int = Query(100),
    before_id: str | None = Query(None),
):
    if backend.is_codex():
        items, raw = await backend.read_messages(session_id, page_size, before_id)
        return envelope({"items": items, "raw_count": raw})
    items, raw = jsonl_store.read_messages(session_id, page_size, before_id)
    return envelope({"items": items, "raw_count": raw})


@router.post("/sessions/{session_id}/prompts")
async def send_prompt(session_id: str, body: dict):
    """发送 prompt。busy 时入队；image 块 file_id → base64 注入。"""
    from . import filecache
    content = []
    for b in body.get("content") or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            content.append(b)
        elif b.get("type") == "image":
            src = b.get("source") or {}
            fid = src.get("file_id", "")
            if src.get("kind") == "file" and fid:
                try:
                    data, mime = filecache.load(fid)
                    import base64
                    content.append({"type": "image", "source": {
                        "type": "base64", "media_type": mime,
                        "data": base64.b64encode(data).decode()}})
                except FileNotFoundError:
                    continue
    if not content:
        return envelope({"status": "error"}, code=40000, msg="empty content")
    sess = _registry().get(session_id)
    status = await sess.send(
        content=content,
        model=body.get("model") or "",
        plan_mode=bool(body.get("plan_mode", False)),
        permission_mode=body.get("permission_mode") or "manual",
    )
    return envelope({"status": status})


@router.post("/sessions/{session_id}/prompts:steer")
async def steer_prompts(session_id: str, body: dict):
    prompt_ids = body.get("prompt_ids")
    if (not isinstance(prompt_ids, list) or not prompt_ids
            or not all(isinstance(pid, str) and pid for pid in prompt_ids)):
        return envelope(code=40001,
                        msg="prompt_ids must be a non-empty array of strings")
    sess = _registry().sessions.get(session_id)
    if not sess:
        return envelope(code=40001, msg="no active turn to steer")
    steered, msg = await sess.steer(prompt_ids)
    if msg:
        return envelope(code=40001, msg=msg)
    return envelope({"steered": True, "prompt_ids": steered})


@router.post("/sessions/{session_id}:undo")
async def undo_session(session_id: str, body: dict):
    count = int((body or {}).get("count", 1))
    if backend.is_codex():
        ok, msg = await backend.undo(session_id, count)
        return envelope({"msg": msg}, code=0 if ok else 40911, msg="" if ok else msg)
    sess = _registry().sessions.get(session_id)
    if sess:
        await sess.stop()  # 必须先停进程再动 jsonl
        _registry().sessions.pop(session_id, None)
    ok, msg = jsonl_store.truncate_undo(session_id, count)
    return envelope({"msg": msg}, code=0 if ok else 40911,
                    msg="" if ok else msg)


@router.post("/sessions/{session_id}:fork")
async def fork_session(session_id: str):
    if backend.is_codex():
        new_id = await backend.fork(session_id)
        return envelope({"id": new_id, "new_session_id": new_id},
                        code=0 if new_id else 40404,
                        msg="" if new_id else "fork 失败")
    sess = _registry().sessions.get(session_id)
    if sess and sess.busy:
        return envelope({}, code=40912, msg="会话忙碌中，稍后再分叉")
    if sess:
        await sess.stop()
        _registry().sessions.pop(session_id, None)
    new_id = jsonl_store.fork_session(session_id)
    if not new_id:
        return envelope({}, code=40404, msg="会话不存在")
    old = session_meta.get(session_id)
    session_meta.update(new_id, title=old["title"], model=old["model"],
                        plan_mode=old["plan_mode"],
                        permission_mode=old["permission_mode"],
                        workspace_id=old["workspace_id"], cwd=old["cwd"])
    return envelope({"id": new_id, "new_session_id": new_id})


@router.post("/sessions/{session_id}:compact")
async def compact_session(session_id: str):
    """以一次性 headless 进程跑 /compact。"""
    import asyncio
    from .claude_proc import CLAUDE_BIN
    if backend.is_codex():
        await backend.compact(session_id)
        return envelope({})
    if not jsonl_store.find_session_file(session_id):
        return envelope({}, code=40910, msg="空历史无法 compact")
    proc = await asyncio.create_subprocess_exec(
        CLAUDE_BIN, "-p", "/compact", "--resume", session_id,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    await proc.wait()
    return envelope({})


@router.post("/sessions/{session_id}:archive")
def archive_session(session_id: str):
    if backend.is_codex():
        backend.archive(session_id)
    session_meta.update(session_id, archived=True)
    return envelope({})


@router.get("/sessions/{session_id}/prompts")
def list_prompts(session_id: str, status: str = Query("")):
    if status != "queued":
        return envelope({"queued": [], "active": None})
    sess = _registry().sessions.get(session_id)
    return envelope(sess.queue_state() if sess else {"queued": [], "active": None})


@router.get("/sessions/{session_id}/profile")
def get_profile(session_id: str):
    m = session_meta.get(session_id)
    return envelope(
        {
            "agent_config": {
                "plan_mode": m["plan_mode"],
                "swarm_mode": False,
                "permission_mode": m["permission_mode"],
                "model": m["model"],
                "thinking": "",
                "goal_objective": "",
            },
            "title": m["title"],
        }
    )


@router.post("/sessions/{session_id}/profile")
def update_profile(session_id: str, body: dict):
    fields = {}
    if "title" in body:  # v0.7.0 约定：rename 走顶层 title
        fields["title"] = body["title"]
    ac = body.get("agent_config") or {}
    for k in ("plan_mode", "permission_mode", "model"):
        if k in ac:
            fields[k] = ac[k]
    m = session_meta.update(session_id, **fields)
    return envelope(
        {
            "agent_config": {
                "plan_mode": m["plan_mode"],
                "swarm_mode": False,
                "permission_mode": m["permission_mode"],
                "model": m["model"],
                "thinking": "",
                "goal_objective": "",
            },
            "title": m["title"],
        }
    )
