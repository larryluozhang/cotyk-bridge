"""approvals / questions / abort 端点（M3）。"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from .config import envelope
from . import backend


def _registry():
    return backend.registry()

router = APIRouter(prefix="/api/v1/sessions")


def _strip(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k not in ("fut", "tool_input")}


def _driver(session_id: str):
    from . import driver_router
    try:
        return driver_router.get_driver(session_id)
    except Exception:
        return None


def _list_registry_interactions(session_id: str, status: str,
                                kind: str) -> list[dict] | None:
    if status != "pending":
        return []
    sess = _registry().sessions.get(session_id)
    if not sess:
        return None
    pending = (sess.pending_approvals if kind == "approval"
               else sess.pending_questions)
    return [_strip(entry) for entry in pending.values()]


def _respond_registry_one(session_id: str, item_id: str, body: dict,
                          kind: str) -> bool:
    sess = _registry().sessions.get(session_id)
    if not sess:
        return False
    if kind == "approval":
        return bool(sess.decide_approval(
            item_id, (body or {}).get("decision") == "approved"))
    return bool(sess.decide_question(
        item_id, (body or {}).get("answers") or {}))


def _list_native_interactions(session_id: str, status: str,
                              kind: str) -> list[dict] | None:
    if status != "pending":
        return []
    from . import kimi_native_proxy
    return [dict(entry) for entry in kimi_native_proxy.list_interactions(session_id)
            if str(entry.get("kind") or "approval") == kind]


def _respond_native_interaction(session_id: str, item_id: str,
                                body: dict, kind: str) -> bool:
    from . import kimi_native_proxy
    status, response = kimi_native_proxy.respond_interaction(
        session_id, item_id, body or {})
    ok = status == 200 and (response.get("code") in (0, None))
    return ok


@router.get("/{session_id}/approvals")
def list_approvals(session_id: str, status: str = Query("")):
    driver = _driver(session_id)
    if driver is not None:
        try:
            items = driver.list_approvals(session_id, status)
            if items is not None:
                return envelope({"items": items})
        except Exception:
            pass
    sess = _registry().sessions.get(session_id)
    items = [_strip(e) for e in sess.pending_approvals.values()] if sess and status == "pending" else []
    return envelope({"items": items})


@router.post("/{session_id}/approvals/{approval_id}")
def respond_approval(session_id: str, approval_id: str, body: dict):
    driver = _driver(session_id)
    if driver is not None:
        try:
            ok = driver.respond_approval(session_id, approval_id, body)
            return envelope({}, code=0 if ok else 40404,
                            msg="" if ok else "approval 不存在或已处理")
        except Exception:
            pass
    ok = _respond_registry_one(session_id, approval_id, body, "approval")
    return envelope({}, code=0 if ok else 40404, msg="" if ok else "approval 不存在或已处理")


@router.get("/{session_id}/questions")
def list_questions(session_id: str, status: str = Query("")):
    driver = _driver(session_id)
    if driver is not None:
        try:
            items = driver.list_questions(session_id, status)
            if items is not None:
                return envelope({"items": items})
        except Exception:
            pass
    sess = _registry().sessions.get(session_id)
    items = [_strip(e) for e in sess.pending_questions.values()] if sess and status == "pending" else []
    return envelope({"items": items})


@router.post("/{session_id}/questions/{question_id}")
def respond_question(session_id: str, question_id: str, body: dict):
    driver = _driver(session_id)
    if driver is not None:
        try:
            ok = driver.respond_question(session_id, question_id, body)
            return envelope({}, code=0 if ok else 40404,
                            msg="" if ok else "question 不存在或已处理")
        except Exception:
            pass
    ok = _respond_registry_one(session_id, question_id, body, "question")
    return envelope({}, code=0 if ok else 40404, msg="" if ok else "question 不存在或已处理")


@router.post("/{session_id}:abort")
async def abort_session(session_id: str):
    # native 会话不在桥 registry（registry 只收 bridge/SDK 会话），必须先于
    # registry 查询判定并代理转发，否则原生 turn 继续跑、桥返回假成功。
    from . import api_sessions, kimi_native_proxy
    if api_sessions.is_native_session(session_id):
        try:
            await asyncio.to_thread(kimi_native_proxy.cancel_session,
                                    session_id)
        except kimi_native_proxy.NativeProxyError as e:
            log = logging.getLogger("uvicorn")
            if e.status is None:
                log.warning("native abort unreachable for %s: %s",
                            session_id, e.detail)
                return JSONResponse(
                    status_code=503,
                    content=envelope({"aborted": False},
                                     code=50301,
                                     msg="原生 kimi 服务不可达，无法停止，"
                                         "请稍后重试"))
            if e.status >= 500:
                log.warning("native abort %s for %s: %s",
                            e.status, session_id, e.detail)
                return JSONResponse(
                    status_code=e.status,
                    content=envelope(
                        {"aborted": False, "native_status": e.status},
                        code=50201,
                        msg=f"原生 kimi 服务错误（{e.status}）"))
            native_msg = getattr(e, "parsed", {}).get("msg") or e.detail
            return envelope(code=40001, msg=native_msg)
        return envelope({"aborted": True})
    sess = _registry().sessions.get(session_id)
    if sess:
        await sess.interrupt()
    return envelope({})
