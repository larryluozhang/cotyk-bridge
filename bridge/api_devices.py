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
def pairing_start(request: Request):
    actor, role = authz.actor_from_request(request)
    pairing = devices.create_pairing()
    bridge_url = f"{request.url.scheme}://{request.url.netloc}"
    qr_payload = devices.build_qr_payload(bridge_url, pairing["secret"])
    audit.log_event(event="pairing_start", actor=actor, role=role.value,
                    endpoint="POST /api/v1/pairing/start",
                    summary=f"pairing_id={pairing['pairing_id'][:8]}…", status=200)
    return envelope({
        "pairing_id": pairing["pairing_id"],
        "secret": pairing["secret"],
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
    if not devices.consume_pairing(pairing_id, secret):
        return envelope({}, code=40100, msg="invalid or expired pairing secret")
    try:
        dev, token = devices.register_device(device_name, device_pubkey,
                                             role=body.get("role"))
    except ValueError as exc:
        return envelope({}, code=40000, msg=str(exc))
    audit.log_event(event="pairing_complete", actor=f"device:{dev['device_id'][:12]}",
                    role=dev["role"], endpoint="POST /api/v1/pairing/complete",
                    summary=f"registered {device_name} as {dev['role']}", status=200)
    return envelope({
        "device_id": dev["device_id"],
        "role": dev["role"],
        "device_token": token,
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
