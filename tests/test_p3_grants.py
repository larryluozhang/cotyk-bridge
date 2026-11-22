"""P3 联邦团队共享测试：grants CRUD（Owner 专属）+ 桥本地强制执行（device→member→grant→capability）。

双人流水线模拟：Owner 桥 token 给第二台设备（Partner）签 claude 后端的 grant——
它能建 claude 会话，不能写配置/secrets，看不了 kimi 会话（跨 backend 隔离）。
"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from bridge import audit, devices, grants
from bridge.grants import GRANTS_FILE
from bridge.main import TOKEN, app

client = TestClient(app, raise_server_exceptions=False)
_AUTH = {"Authorization": f"Bearer {TOKEN}", "Host": "localhost:9199"}


def _reset():
    if GRANTS_FILE.exists():
        GRANTS_FILE.unlink()
    if devices.DEVICES_FILE.exists():
        devices.DEVICES_FILE.unlink()
    devices._pairings.clear()


def _pair_device(name: str, role: str | None = None) -> dict:
    """走完整配对流水线注册一台设备，返回 {device_id, token, role}。"""
    body = {"intended_role": role} if role else {}
    r = client.post("/api/v1/pairing/start", json=body, headers=_AUTH)
    assert r.status_code == 200
    data = r.json()["data"]
    r = client.post("/api/v1/pairing/complete",
                    json={"pairing_id": data["pairing_id"], "secret": data["secret"],
                          "device_name": name, "device_pubkey": "testpubkey-" + name},
                    headers={"Host": "localhost:9199"})
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _partner_headers(tok: str) -> dict:
    return {"X-Device-Key": tok, "Host": "localhost:9199"}


def test_grant_crud_owner_only():
    _reset()
    # 合法新增
    g = {"member_id": "alice", "device_id": "dev-1", "bridge_id": "claude",
         "role": "operator", "capabilities": ["session.create"]}
    r = client.post("/api/v1/grants", json=g, headers=_AUTH)
    assert r.status_code == 200 and r.json()["code"] == 0, r.text
    r = client.get("/api/v1/grants", headers=_AUTH)
    items = r.json()["data"]["items"]
    assert len(items) == 1 and items[0]["member_id"] == "alice"

    # 同键覆盖（幂等 upsert，不产生重复条目）
    g["role"] = "viewer"
    client.post("/api/v1/grants", json=g, headers=_AUTH)
    assert len(client.get("/api/v1/grants", headers=_AUTH).json()["data"]["items"]) == 1

    # 校验拒绝：非法 bridge_id / 未知 capability
    bad = dict(g, bridge_id="slack")
    assert client.post("/api/v1/grants", json=bad, headers=_AUTH).json()["code"] == 40000
    bad = dict(g, capabilities=["root.everything"])
    assert client.post("/api/v1/grants", json=bad, headers=_AUTH).json()["code"] == 40000

    # 删除
    r = client.delete("/api/v1/grants?member_id=alice&bridge_id=claude&device_id=dev-1",
                      headers=_AUTH)
    assert r.json()["data"]["deleted"] is True
    assert client.get("/api/v1/grants", headers=_AUTH).json()["data"]["items"] == []

    # grants 端点对设备/匿名一律 403/401（读写均 Owner 专属，不下放）。
    # P1b 语义：首台配对设备强制 Owner，这里第二台才是受限设备。
    _pair_device("phone-owner")
    partner = _pair_device("phone-partner", role="viewer")
    assert partner["role"] == "viewer"
    ph = _partner_headers(partner["device_token"])
    assert client.get("/api/v1/grants", headers=ph).status_code == 403
    assert client.post("/api/v1/grants", json=g, headers=ph).status_code == 403


def test_partner_two_party_pipeline():
    """双人流水线：Partner 设备（仅 claude 读写）——能建 claude 会话、
    不能写配置、不能看 kimi 会话。"""
    _reset()
    owner_dev = _pair_device("phone-owner")  # 首台 Owner
    assert owner_dev["role"] == "owner"
    partner = _pair_device("laptop-partner", role="viewer")

    # Owner 签发 grant：Partner 在 claude 后端 = operator + session.create
    r = client.post("/api/v1/grants", json={
        "member_id": "partner", "device_id": partner["device_id"],
        "bridge_id": "claude", "role": "operator",
        "capabilities": ["session.create"],
    }, headers=_AUTH)
    assert r.status_code == 200, r.text
    ph = _partner_headers(partner["device_token"])

    # ① 能建 claude 会话（operator + session.create，中间件放行，端点正常建 meta）
    r = client.post("/api/v1/sessions", json={"metadata": {"cwd": "/tmp"}},
                    headers=ph)
    assert r.status_code == 200 and r.json()["code"] == 0, r.text
    assert r.json()["data"]["id"]

    # ② 不能写 config（无 config.write，403 + 审计）
    r = client.patch("/api/v1/config", json={"extra_hosts": ["x.example"]}, headers=ph)
    assert r.status_code == 403
    # ③ 不能写 secrets（无 secrets.write，403）
    r = client.put("/api/v1/cli-config/secrets/API_KEY", json={"value": "v"},
                   headers=ph)
    assert r.status_code == 403
    # ④ 跨 backend 隔离：kimi 后端无 grant，读会话也 403
    from bridge import backend as backend_mod
    saved = backend_mod.BACKEND
    backend_mod.BACKEND = "kimi"
    try:
        r = client.get("/api/v1/sessions", headers=ph)
        assert r.status_code == 403
    finally:
        backend_mod.BACKEND = saved

    # 403 均落审计
    events = [e["event"] for e in audit.recent(20)]
    assert "acl_denied" in events

    # ⑤ 撤销 grant 后回退设备三角色（viewer）：建会话被拒
    r = client.delete(
        "/api/v1/grants?member_id=partner&bridge_id=claude"
        f"&device_id={partner['device_id']}", headers=_AUTH)
    assert r.json()["data"]["deleted"] is True
    r = client.post("/api/v1/sessions", json={"metadata": {"cwd": "/tmp"}}, headers=ph)
    assert r.status_code == 403


def test_member_level_grant_applies_across_devices():
    """成员级 grant（无 device_id）对同成员其他已建立身份的设备生效。"""
    _reset()
    d1 = _pair_device("phone-a", role="viewer")
    d2 = _pair_device("phone-b", role="viewer")
    member = "alice"
    # 设备级 grant 建立成员身份（d1、d2 都是 alice）
    for dev in (d1, d2):
        r = client.post("/api/v1/grants", json={
            "member_id": member, "device_id": dev["device_id"],
            "bridge_id": "claude", "role": "viewer", "capabilities": [],
        }, headers=_AUTH)
        assert r.status_code == 200
    # 成员级 grant：claude 后端 operator + session.create
    r = client.post("/api/v1/grants", json={
        "member_id": member, "bridge_id": "claude",
        "role": "operator", "capabilities": ["session.create"],
    }, headers=_AUTH)
    assert r.status_code == 200
    # d2 未被直接授予 operator，仅靠成员级 grant 即可建会话
    r = client.post("/api/v1/sessions", json={"metadata": {"cwd": "/tmp"}},
                    headers=_partner_headers(d2["device_token"]))
    assert r.status_code == 200, r.text


def test_grants_store_atomic_write():
    _reset()
    grants.add_grant({"member_id": "bob", "bridge_id": "codex",
                      "role": "viewer", "capabilities": []})
    raw = json.loads(GRANTS_FILE.read_text())
    assert raw[0]["member_id"] == "bob" and raw[0]["device_id"] is None
    # 无 grant 设备回退 None；有 grant 设备在本后端外拿到隔离裁决
    assert grants.effective_authz("no-such-device", "claude") is None
    grants.add_grant({"member_id": "bob", "device_id": "d9",
                      "bridge_id": "codex", "role": "operator",
                      "capabilities": ["session.create"]})
    assert grants.effective_authz("d9", "kimi") == {"role": None, "capabilities": []}
    az = grants.effective_authz("d9", "codex")
    assert az["role"] == "operator" and az["capabilities"] == ["session.create"]
