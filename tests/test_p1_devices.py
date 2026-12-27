"""P1 联邦设备配对 + 三角色 ACL 测试：一次性 secret、首台 Owner、角色强制、吊销。"""
from __future__ import annotations

import json

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from bridge import devices
from bridge.config import DATA_DIR
from bridge.devices import DEVICES_FILE
from bridge.main import TOKEN, app

client = TestClient(app, raise_server_exceptions=False)
_AUTH = {"Authorization": f"Bearer {TOKEN}", "Host": "localhost:9199"}


def _reset_devices():
    if DEVICES_FILE.exists():
        DEVICES_FILE.unlink()
    devices._pairings.clear()


def _pair(intended_role=None, intended_hosts=None):
    body = {}
    if intended_role:
        body["intended_role"] = intended_role
    if intended_hosts is not None:
        body["intended_hosts"] = intended_hosts
    r = client.post("/api/v1/pairing/start", json=body, headers=_AUTH)
    assert r.status_code == 200
    return r.json()["data"]


def _complete(data, name, role=None):
    body = {"pairing_id": data["pairing_id"], "secret": data["secret"],
            "device_name": name, "device_pubkey": "testpubkey-" + name}
    if role:
        body["role"] = role
    return client.post("/api/v1/pairing/complete", json=body,
                       headers={"Host": "localhost:9199"})


def _assert_ws_rejected(headers):
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/api/v1/ws", headers=headers):
            pass
    assert exc_info.value.code == 4401


def test_bridge_pubkey_fingerprint_format():
    pub, fp = devices.bridge_pubkey_fingerprint()
    assert fp.startswith("sha256:") and len(fp) == len("sha256:") + 64
    int(fp.split(":", 1)[1], 16)  # 纯 hex
    assert len(pub) > 0
    # 持久化稳定：两次取值一致（TOFU 钉住的前提）
    assert devices.bridge_pubkey_fingerprint() == (pub, fp)


def test_pairing_start_and_complete_first_device_owner():
    _reset_devices()
    data = _pair()
    assert len(data["secret"]) >= 16
    assert data["expires_in"] == 300
    qr = json.loads(data["qr_payload"])
    assert qr["bridge_id"] and qr["secret"] == data["secret"]
    assert qr["pairing_id"] == data["pairing_id"]
    assert qr["bridge_pubkey_fingerprint"] == data["bridge_pubkey_fingerprint"]
    assert qr["bridge_url"].startswith("http")

    r = _complete(data, "phone-1")
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["role"] == "owner"
    assert len(d["device_token"]) >= 32  # 256-bit
    dev = devices.find_device(d["device_id"])
    assert dev["public_key"] == "testpubkey-phone-1"
    assert dev["token_hash"] != d["device_token"]  # 只存哈希
    assert dev["status"] == "active"


def test_build_qr_payload_pairing_id_is_backward_compatible():
    payload_without_id = json.loads(
        devices.build_qr_payload("http://bridge.local:9199", "secret-1"))
    assert payload_without_id["bridge_url"] == "http://bridge.local:9199"
    assert payload_without_id["secret"] == "secret-1"
    assert payload_without_id["pairing_id"] == ""

    payload_with_id = json.loads(devices.build_qr_payload(
        "http://bridge.local:9199", "secret-2", pairing_id="pairing-2"))
    assert payload_with_id["pairing_id"] == "pairing-2"
    assert payload_with_id["secret"] == "secret-2"
    assert payload_with_id["bridge_url"] == "http://bridge.local:9199"


def test_pairing_secret_replay_rejected():
    data = _pair()
    assert _complete(data, "phone-x").status_code == 200
    r = _complete(data, "phone-y")  # 同 secret 第二次消费
    assert r.status_code == 200 and r.json()["code"] == 40100


def test_pairing_secret_expired_rejected():
    import time
    data = _pair()
    devices._pairings[data["pairing_id"]]["expires_at"] = time.time() - 1
    r = _complete(data, "phone-late")
    assert r.json()["code"] == 40100


def test_pairing_wrong_secret_rejected_and_single_attempt():
    data = _pair()
    r = client.post("/api/v1/pairing/complete",
                    json={"pairing_id": data["pairing_id"], "secret": "wrong-secret",
                          "device_name": "intruder", "device_pubkey": "pk"},
                    headers={"Host": "localhost:9199"})
    assert r.json()["code"] == 40100
    # 错误尝试也消费掉 pairing：重放原 secret 一样失败
    assert _complete(data, "second-try").json()["code"] == 40100


def test_device_token_auth_and_viewer_readonly():
    data = _pair(intended_role="viewer")
    d = _complete(data, "viewer-tab").json()["data"]
    vh = {"X-Device-Key": d["device_token"], "Host": "localhost:9199"}
    r = client.get("/api/v1/sessions", headers=vh)
    assert r.status_code == 200
    # Viewer 只读：任何写 403
    r = client.post("/api/v1/sessions", json={}, headers=vh)
    assert r.status_code == 403
    r = client.patch("/api/v1/config", json={}, headers=vh)
    assert r.status_code == 403
    r = client.post("/api/v1/pairing/start", json={}, headers=vh)
    assert r.status_code == 403


def test_operator_write_config_403_but_session_ops_allowed():
    data = _pair(intended_role="operator")
    d = _complete(data, "operator-tab").json()["data"]
    oh = {"X-Device-Key": d["device_token"], "Host": "localhost:9199"}
    # config 写是 Owner 专属
    r = client.patch("/api/v1/config", json={"refresh_interval": 5}, headers=oh)
    assert r.status_code == 403
    r = client.put("/api/v1/cli-config/secrets/FOO", headers=oh)
    assert r.status_code == 403
    # 会话级写操作 Operator 及以上放行（不实际建会话，只验证不再被 403 挡在角色层）
    r = client.post("/api/v1/files", headers=oh)
    assert r.status_code != 403


def test_owner_device_can_manage():
    data = _pair(intended_role="owner")
    d = _complete(data, "owner-tab").json()["data"]
    oh = {"X-Device-Key": d["device_token"], "Host": "localhost:9199"}
    r = client.patch("/api/v1/config", json={"refresh_interval": 7}, headers=oh)
    assert r.status_code == 200
    r = client.post("/api/v1/pairing/start", json={}, headers=oh)
    assert r.status_code == 200


def test_revoke_device_token_immediately_401():
    data = _pair(intended_role="operator")
    d = _complete(data, "doomed").json()["data"]
    dh = {"X-Device-Key": d["device_token"], "Host": "localhost:9199"}
    assert client.get("/api/v1/sessions", headers=dh).status_code == 200

    r = client.post(f"/api/v1/devices/{d['device_id']}/revoke", json={}, headers=_AUTH)
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "revoked"

    # 被吊销设备的 token 一律 401（读/写都拒）
    assert client.get("/api/v1/sessions", headers=dh).status_code == 401
    assert client.post("/api/v1/sessions", json={}, headers=dh).status_code == 401
    # 再吊销一次：404
    r = client.post(f"/api/v1/devices/{d['device_id']}/revoke", json={}, headers=_AUTH)
    assert r.json()["code"] == 40400


def test_bearer_token_still_owner_compat():
    r = client.patch("/api/v1/config", json={"refresh_interval": 5}, headers=_AUTH)
    assert r.status_code == 200


def test_no_credentials_401():
    r = client.get("/api/v1/sessions", headers={"Host": "localhost:9199"})
    assert r.status_code == 401
    r = client.post("/api/v1/sessions", json={}, headers={"Host": "localhost:9199"})
    assert r.status_code == 401
    # pairing/complete 保持开放（设备此时还没有 token）
    r = client.post("/api/v1/pairing/complete", json={}, headers={"Host": "localhost:9199"})
    assert r.status_code != 401


def test_ws_accepts_active_device_tokens_and_rejects_invalid_or_revoked():
    _reset_devices()
    data = _pair(intended_role="operator")
    d = _complete(data, "ws-device").json()["data"]
    device_token = d["device_token"]

    with client.websocket_connect(
        "/api/v1/ws", headers={"X-Device-Key": device_token}
    ) as ws:
        assert json.loads(ws.receive_text())["type"] == "server_hello"

    with client.websocket_connect(
        "/api/v1/ws", headers={"Authorization": f"Bearer {device_token}"}
    ) as ws:
        assert json.loads(ws.receive_text())["type"] == "server_hello"

    with client.websocket_connect(
        "/api/v1/ws", headers={"Authorization": f"Bearer {TOKEN}"}
    ) as ws:
        assert json.loads(ws.receive_text())["type"] == "server_hello"

    for headers in (
        {"X-Device-Key": "invalid-device-token"},
        {"Authorization": "Bearer invalid-device-token"},
    ):
        _assert_ws_rejected(headers)

    assert client.post(
        f"/api/v1/devices/{d['device_id']}/revoke", json={}, headers=_AUTH
    ).status_code == 200
    for headers in (
        {"X-Device-Key": device_token},
        {"Authorization": f"Bearer {device_token}"},
    ):
        _assert_ws_rejected(headers)
