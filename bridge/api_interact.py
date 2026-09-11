"""approvals / questions / abort 端点（M3）。"""
from __future__ import annotations

from fastapi import APIRouter, Query

from .config import envelope
from . import backend


def _registry():
    return backend.registry()

router = APIRouter(prefix="/api/v1/sessions")


def _strip(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k not in ("fut", "tool_input")}


@router.get("/{session_id}/approvals")
def list_approvals(session_id: str, status: str = Query("")):
    sess = _registry().sessions.get(session_id)
    items = [_strip(e) for e in sess.pending_approvals.values()] if sess and status == "pending" else []
    return envelope({"items": items})


@router.post("/{session_id}/approvals/{approval_id}")
def respond_approval(session_id: str, approval_id: str, body: dict):
    sess = _registry().sessions.get(session_id)
    ok = bool(sess) and sess.decide_approval(approval_id, body.get("decision") == "approved")
    return envelope({}, code=0 if ok else 40404, msg="" if ok else "approval 不存在或已处理")


@router.get("/{session_id}/questions")
def list_questions(session_id: str, status: str = Query("")):
    sess = _registry().sessions.get(session_id)
    items = [_strip(e) for e in sess.pending_questions.values()] if sess and status == "pending" else []
    return envelope({"items": items})


@router.post("/{session_id}/questions/{question_id}")
def respond_question(session_id: str, question_id: str, body: dict):
    sess = _registry().sessions.get(session_id)
    ok = bool(sess) and sess.decide_question(question_id, body.get("answers") or {})
    return envelope({}, code=0 if ok else 40404, msg="" if ok else "question 不存在或已处理")


@router.post("/{session_id}:abort")
async def abort_session(session_id: str):
    sess = _registry().sessions.get(session_id)
    if sess:
        await sess.interrupt()
    return envelope({})
