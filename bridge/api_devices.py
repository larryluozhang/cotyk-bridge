"""联邦 P1：设备配对 + 设备管理端点。

- POST /pairing/start   Owner（桥 token 或 Owner 设备）发起，返回一次性 secret + qr_payload
- POST /pairing/complete 开放端点（设备尚无 token），secret 单次消费，首台设备 Owner
- POST /devices/{id}/revoke  Owner 吊销设备，即时生效
"""
from __future__ import annotations

from fastapi import APIRouter, Request

from . import audit, authz, devices
from .config import envelope

router = APIRouter(prefix="/api/v1")


@router.post("/pairing/start")
async def pairing_start(request: Request):
    actor, role = authz.actor_from_request(request)
    # REALM-P2：Owner 发起时可声明 intended_role / intended_hosts，锁定进配对记录
    try:
        body = await request.json() or {}
    except Exception:
        body = {}
    granted_by = ""
    owner_dev = authz.device_from_request(request)
    if owner_dev:
        granted_by = owner_dev.get("device_id", "")
    try:
        pairing = devices.create_pairing(
            intended_role=body.get("intended_role") or "viewer",
            intended_hosts=body.get("intended_hosts"),
            granted_by=granted_by)
    except ValueError as exc:
        return envelope({}, code=40000, msg=str(exc))
    bridge_url = f"{request.url.scheme}://{request.url.netloc}"
    qr_payload = devices.build_qr_payload(
        bridge_url, pairing["secret"], pairing_id=pairing["pairing_id"])
    audit.log_event(event="pairing_start", actor=actor, role=role.value,
                    endpoint="POST /api/v1/pairing/start",
                    summary=(f"pairing_id={pairing['pairing_id'][:8]}… "
                             f"intended_role={pairing['intended_role']} "
                             f"intended_hosts={pairing['intended_hosts']}"),
                    status=200,
                    user=granted_by or "owner-implicit")
    return envelope({
        "pairing_id": pairing["pairing_id"],
        "secret": pairing["secret"],
        "intended_role": pairing["intended_role"],
        "intended_hosts": pairing["intended_hosts"],
        "bridge_pubkey": pairing["bridge_pubkey"],
        "bridge_pubkey_fingerprint": pairing["bridge_pubkey_fingerprint"],
        "expires_in": pairing["expires_in"],
        "qr_payload": qr_payload,
    })


@router.post("/pairing/complete")
async def pairing_complete(request: Request):
    body = await request.json()
    pairing_id = body.get("pairing_id") or ""
    secret = body.get("secret") or ""
    device_name = (body.get("device_name") or "").strip()
    device_pubkey = (body.get("device_pubkey") or "").strip()
    if not pairing_id or not secret or not device_name or not device_pubkey:
        return envelope({}, code=40000, msg="missing pairing_id/secret/device_name/device_pubkey")
    intent = devices.consume_pairing(pairing_id, secret)
    if intent is None:
        return envelope({}, code=40100, msg="invalid or expired pairing secret")
    # REALM-P2：role/intended_hosts 强制采用配对意图；完成方声明的 role 一律忽略
    requested_role = (body.get("role") or "").strip().lower()
    if requested_role and requested_role != intent["intended_role"]:
        audit.log_event(
            event="pairing_role_override_ignored",
            actor=intent["granted_by"] or "pairing",
            role=intent["intended_role"],
            endpoint="POST /api/v1/pairing/complete",
            summary=(f"requested role {requested_role!r} ignored; "
                     f"intended={intent['intended_role']!r} (pairing_id={pairing_id[:8]}…)"),
            status=200,
            user=intent["granted_by"] or "owner-implicit")
    role = intent["intended_role"]
    # 首台设备强制 Owner 保留
    if not devices.load_devices():
        role = "owner"
    try:
        dev, token = devices.register_device(
            device_name, device_pubkey, role=role,
            allowed_hosts=intent["intended_hosts"],
            granted_by=intent["granted_by"])
    except ValueError as exc:
        return envelope({}, code=40000, msg=str(exc))
    audit.log_event(event="pairing_complete", actor=f"device:{dev['device_id'][:12]}",
                    role=dev["role"], endpoint="POST /api/v1/pairing/complete",
                    summary=(f"registered {device_name} as {dev['role']} "
                             f"allowed_hosts={dev['allowed_hosts']}"),
                    status=200,
                    user=intent["granted_by"] or "owner-implicit")
    return envelope({
        "device_id": dev["device_id"],
        "role": dev["role"],
        "device_token": token,
        "allowed_hosts": dev["allowed_hosts"],
        "granted_by": dev["granted_by"],
        "bridge_pubkey_fingerprint": devices.bridge_pubkey_fingerprint()[1],
    })


@router.post("/devices/{device_id}/revoke")
def device_revoke(device_id: str, request: Request):
    actor, role = authz.actor_from_request(request)
    dev = devices.revoke_device(device_id)
    if dev is None:
        return envelope({}, code=40400, msg="device not found or already revoked")
    audit.log_event(event="device_revoked", actor=actor, role=role.value,
                    endpoint=f"POST /api/v1/devices/{device_id}/revoke",
                    summary=f"revoked {dev['name']}", status=200)
    return envelope({"device_id": dev["device_id"], "status": dev["status"],
                     "revoked_at": dev["revoked_at"]})


@router.get("/devices")
def list_devices(request: Request):
    items = [{k: v for k, v in dev.items() if k != "token_hash"}
             for dev in devices.load_devices()]
    return envelope({"items": items})
