"""Managed Exec API：worker 经桥启动受管后台执行（长命令），桥监控生命周期。

- POST /executions            启动（幂等键 Idempotency-Key 或 body.execution_id）
- GET  /executions            列表（session_id/status 过滤）
- GET  /executions/{eid}      详情
- GET  /executions/{eid}/result  结果交接（result_ref 指向的落盘文件）
- POST /executions/{eid}/cancel  取消（SIGTERM + 状态置 cancelled）
- GET  /executions/waiting-sessions  等待态会话一览（turn-end 钩子产物）
"""
from __future__ import annotations

from fastapi import APIRouter, Header, Query

from . import execution_registry
from .config import envelope

router = APIRouter(prefix="/api/v1")


@router.post("/executions")
async def start_execution(body: dict,
                          idempotency_key: str | None = Header(None, alias="Idempotency-Key")):
    command = (body or {}).get("command", "")
    session_id = (body or {}).get("session_id", "")
    if not command or not session_id:
        return envelope({}, code=40001, msg="command 与 session_id 必填")
    # 幂等：上报重试（同 idempotency_key / execution_id）返回已有记录，不重复启动
    eid = (body or {}).get("execution_id") or idempotency_key or ""
    if eid:
        existing = execution_registry.registry.get(eid)
        if existing is not None:
            return envelope(existing, msg="idempotent-replay")
    rec = await execution_registry.registry.start(
        command,
        session_id=session_id,
        execution_id=eid,
        cwd=(body or {}).get("cwd", ""),
        attempt_id=(body or {}).get("attempt_id", ""),
        turn_id=(body or {}).get("turn_id", ""),
        awaited=bool((body or {}).get("awaited", False)),
        env=(body or {}).get("env") or None,
        max_runtime_s=int((body or {}).get("max_runtime_s") or 0),
        no_output_timeout_s=int((body or {}).get("no_output_timeout_s") or 0),
    )
    return envelope(rec)


@router.get("/executions")
def list_executions(session_id: str = Query(""), status: str = Query("")):
    return envelope({"executions": execution_registry.registry.list(
        session_id=session_id or None, status=status or None)})


@router.get("/executions/waiting-sessions")
def waiting_sessions():
    return envelope({"waiting": execution_registry.registry.waiting_sessions()})


@router.get("/executions/{execution_id}")
def get_execution(execution_id: str):
    rec = execution_registry.registry.get(execution_id)
    if rec is None:
        return envelope({}, code=40404, msg="execution 不存在")
    return envelope(rec)


@router.get("/executions/{execution_id}/result")
def get_execution_result(execution_id: str):
    result = execution_registry.registry.read_result(execution_id)
    if result is None:
        return envelope({}, code=40404, msg="结果未生成或 execution 不存在")
    return envelope(result)


@router.post("/executions/{execution_id}/cancel")
async def cancel_execution(execution_id: str):
    rec = await execution_registry.registry.cancel(execution_id)
    if rec is None:
        return envelope({}, code=40404, msg="execution 不存在")
    return envelope(rec)
