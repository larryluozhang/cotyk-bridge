"""REALM-P2 联邦安全三补丁测试：配对意图锁定 + 主机授权矩阵 + 用户字段预留。

验收断言：
- complete 声明 owner 但 intended=viewer → 注册为 viewer（提权漏洞闭环）
- 清单外主机访问 403 + 审计
- 审计日志含 user 字段（当前为空写 owner-implicit）
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from bridge import audit, devices
from bridge.devices import DEVICES_FILE
from bridge.main import TOKEN, app

client = TestClient(app, raise_server_exceptions=False)
_AUTH = {"Authorization": f"Bearer {TOKEN}", "Host": "localhost:9199"}
_HB = devices.this_host_backend()


def _reset():
    if DEVICES_FILE.exists():
        DEVICES_FILE.unlink()
    devices._pairings.clear()


def _start(intended_role=None, intended_hosts=None, headers=_AUTH):
    body = {}
    if intended_role:
        body["intended_role"] = intended_role
    if intended_hosts is not None:
        body["intended_hosts"] = intended_hosts
    r = client.post("/api/v1/pairing/start", json=body, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _complete(data, name, role=None):
    body = {"pairing_id": data["pairing_id"], "secret": data["secret"],
            "device_name": name, "device_pubkey": "pk-" + name}
    if role:
        body["role"] = role
    return client.post("/api/v1/pairing/complete", json=body,
                       headers={"Host": "localhost:9199"})


def _last_audit(event: str) -> dict:
    items = audit.recent(50)
    for item in items:
        if item["event"] == event:
            return item
    raise AssertionError(f"no audit event {event}: {[i['event'] for i in items]}")


def _owner_device(name="p2-owner"):
    """注册首台 Owner（绕开首台强制 Owner），返回其 token 头。"""
    owner = _complete(_start(intended_role="owner"), name).json()["data"]
    return {"X-Device-Key": owner["device_token"], "Host": "localhost:9199"}, owner


def test_complete_cannot_escalate_role():
    _reset()
    _owner_device()
    data = _start(intended_role="viewer")
    r = _complete(data, "attacker", role="owner")
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["role"] == "viewer"
    dev = devices.find_device(d["device_id"])
    assert dev["role"] == "viewer"
    # 兼容期：请求方传的 role 被忽略并记录告警审计
    assert _last_audit("pairing_role_override_ignored")["summary"]


def test_default_intended_role_is_viewer():
    _reset()
    _owner_device()
    data = _start()
    assert data["intended_role"] == "viewer"
    d = _complete(data, "quiet-device").json()["data"]
    assert d["role"] == "viewer"


def test_first_device_forced_owner_despite_intent():
    _reset()
    data = _start(intended_role="viewer")
    d = _complete(data, "first").json()["data"]
    assert d["role"] == "owner"


def test_outside_allowed_hosts_403_and_audited():
    _reset()
    _owner_device()
    data = _start(intended_role="operator", intended_hosts=["remote-host:kimi"])
    d = _complete(data, "scoped-op").json()["data"]
    dh = {"X-Device-Key": d["device_token"], "Host": "localhost:9199"}
    r = client.get("/api/v1/sessions", headers=dh)
    assert r.status_code == 403
    entry = _last_audit("acl_denied")
    assert "not in device allowed_hosts" in entry["summary"]
    assert entry["status"] == 403


def test_allowed_hosts_this_backend_ok():
    _reset()
    _owner_device()
    data = _start(intended_role="viewer", intended_hosts=[_HB, "remote:kimi"])
    d = _complete(data, "in-scope").json()["data"]
    assert d["allowed_hosts"] == [_HB, "remote:kimi"]
    dh = {"X-Device-Key": d["device_token"], "Host": "localhost:9199"}
    assert client.get("/api/v1/sessions", headers=dh).status_code == 200


def test_empty_allowed_hosts_role_default():
    _reset()
    _owner_device()
    data = _start(intended_role="viewer", intended_hosts=[])
    d = _complete(data, "default-v").json()["data"]
    assert d["allowed_hosts"] == []
    dh = {"X-Device-Key": d["device_token"], "Host": "localhost:9199"}
    # 空 = 按角色默认：本桥放行（只读由角色 ACL 管住）
    assert client.get("/api/v1/sessions", headers=dh).status_code == 200
    assert client.post("/api/v1/sessions", json={}, headers=dh).status_code == 403


def test_server_info_exposes_host_backend_and_visible_hosts():
    _reset()
    _owner_device()
    data = _start(intended_role="viewer", intended_hosts=[_HB, "alpha:kimi"])
    d = _complete(data, "vis").json()["data"]
    dh = {"X-Device-Key": d["device_token"], "Host": "localhost:9199"}
    r = client.get("/api/v1/server-info", headers=dh)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["host_backend"] == _HB
    assert data["visible_hosts"] == [_HB, "alpha:kimi"]


def test_granted_by_and_audit_user_field():
    _reset()
    owner = _complete(_start(intended_role="owner"), "owner-dev").json()["data"]
    oh = {"X-Device-Key": owner["device_token"], "Host": "localhost:9199"}
    data = _start(intended_role="operator", intended_hosts=[_HB], headers=oh)
    d = _complete(data, "child-dev").json()["data"]
    dev = devices.find_device(d["device_id"])
    assert dev["granted_by"] == owner["device_id"]
    assert dev["user_id"] == ""
    entry = _last_audit("pairing_complete")
    assert entry["user"] == owner["device_id"]
    # Owner 发起（device actor）时 user 字段落 Owner 设备 id，不再隐式
    start_entry = _last_audit("pairing_start")
    assert start_entry["user"] == owner["device_id"]


def test_audit_user_defaults_to_owner_implicit():
    _reset()
    data = _start(intended_role="viewer")
    _complete(data, "u-default")
    entry = _last_audit("pairing_start")
    assert entry["user"] == "owner-implicit"


def test_invalid_intended_role_rejected():
    _reset()
    r = client.post("/api/v1/pairing/start",
                    json={"intended_role": "root"}, headers=_AUTH)
    assert r.json()["code"] == 40000
