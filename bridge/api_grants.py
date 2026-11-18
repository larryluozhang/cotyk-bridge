"""联邦 P3：grants CRUD 端点（Owner 专属，authz 中间件按 Owner 端点拦截）。

- GET    /api/v1/grants                全量列出
- POST   /api/v1/grants                新增/替换（member_id+device_id+bridge_id 键）
- DELETE /api/v1/grants?member_id=&bridge_id=&device_id=  按键删除
"""
from __future__ import annotations

from fastapi import APIRouter, Request

from . import audit, authz, grants
from .config import envelope

router = APIRouter(prefix="/api/v1")


@router.get("/grants")
def list_grants(request: Request):
    actor, role = authz.actor_from_request(request)
    audit.log_event(event="grants_list", actor=actor, role=role.value,
                    endpoint="GET /api/v1/grants", summary="", status=200)
    return envelope({"items": grants.load_grants()})


@router.post("/grants")
async def create_grant(request: Request):
    actor, role = authz.actor_from_request(request)
    try:
        body = await request.json()
    except Exception:
        return envelope({}, code=40000, msg="invalid json body")
    try:
        grant = grants.add_grant(body)
    except ValueError as exc:
        return envelope({}, code=40000, msg=str(exc))
    audit.log_event(event="grant_added", actor=actor, role=role.value,
                    endpoint="POST /api/v1/grants",
                    summary=f"member={grant['member_id']} bridge={grant['bridge_id']} "
                            f"role={grant['role']} caps={grant['capabilities']}",
                    status=200)
    return envelope(grant)


@router.delete("/grants")
def delete_grant(request: Request, member_id: str = "", bridge_id: str = "",
                 device_id: str = ""):
    actor, role = authz.actor_from_request(request)
    if not member_id or not bridge_id:
        return envelope({}, code=40000, msg="member_id and bridge_id are required")
    if grants.delete_grant(member_id, bridge_id, device_id or None):
        audit.log_event(event="grant_deleted", actor=actor, role=role.value,
                        endpoint="DELETE /api/v1/grants",
                        summary=f"member={member_id} bridge={bridge_id}", status=200)
        return envelope({"deleted": True})
    return envelope({}, code=40400, msg="grant not found")
