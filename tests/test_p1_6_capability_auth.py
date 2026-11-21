"""REALM-P1-6：桥侧设备 capability token 鉴权（ADR-REALM-v1 §1-D3）。

验收：
- 有效 capability token（账本 Ed25519 签名，audience=本桥）→ 放行，角色按账本签发；
- 反向：无效签名 / 错 audience / 过期 / jti 绑定重放 → 401；
- 静态桥 token 回归可用（双验兼容期原样保留）；
- /server-info 广播 capability_auth 能力。
"""
from __future__ import annotations

import base64
import json
import time

import pytest
from fastapi.testclient import TestClient
from nacl.signing import SigningKey

import bridge.main as bridge_main
from bridge import cap_token, config
from bridge.main import TOKEN

REALM_ID = "0f0e-realm-test"
SK = SigningKey.generate()
PUB_HEX = bytes(SK.verify_key).hex()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def make_token(*, aud: str | None = None, exp_delta: int = 600,
               jti: str = "cap-test-1", sub: str = "device-abc",
               realm: str = REALM_ID, role: str = "owner",
               scopes: list[str] | None = None,
               signing_key: SigningKey | None = None,
               iss: str = cap_token.ISSUER) -> str:
    now = int(time.time())
    header = {"alg": "EdDSA", "typ": "JWT"}
    payload = {
        "iss": iss, "aud": aud or f"bridge:{config.load_bridge_id()}",
        "sub": sub, "jti": jti, "realm_id": realm, "role": role,
        "scopes": scopes if scopes is not None else ["config.write"],
        "iat": now, "exp": now + exp_delta,
    }
    signing_input = (_b64(json.dumps(header).encode()) + "."
                     + _b64(json.dumps(payload).encode()))
    sig = (signing_key or SK).sign(signing_input.encode()).signature
    return signing_input + "." + _b64(sig)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("COTYK_REALM_PUBKEY", PUB_HEX)
    monkeypatch.setenv("COTYK_REALM_ID", REALM_ID)
    monkeypatch.delenv("COTYK_LEDGER_URL", raising=False)
    monkeypatch.setattr(cap_token, "MANIFEST_CACHE_FILE",
                        tmp_path / "realm_manifest_lastknown.json")
    cap_token.reset_state()
    yield
    cap_token.reset_state()


def client() -> TestClient:
    return TestClient(bridge_main.app, base_url="http://localhost")


# ---- 正向 ----

def test_valid_capability_token_accepted():
    resp = client().get("/api/v1/grants",
                        headers={"Authorization": f"Bearer {make_token()}"})
    assert resp.status_code == 200
    assert resp.json()["code"] == 0


def test_capability_token_scoped_non_owner_can_read_only():
    token = make_token(role="operator", scopes=["config.write"])
    c = client()
    assert c.get("/api/v1/config",
                 headers={"Authorization": f"Bearer {token}"}).status_code == 200
    # config 写要求 Owner 专属 capability，token 有 config.write → 放行
    assert c.post("/api/v1/config", json={},
                  headers={"Authorization": f"Bearer {token}"}).status_code != 403
    # grants 管理不下放：非静态 token 一律 403
    assert c.get("/api/v1/grants",
                 headers={"Authorization": f"Bearer {token}"}).status_code == 403


# ---- 反向：全部 401 ----

@pytest.mark.parametrize("token_desc,token", [
    ("无效签名", None),  # 运行时构造（换钥签名）
    ("错 audience", make_token(aud="task-ledger")),
    ("过期", make_token(exp_delta=-10)),
    ("错 realm_id", make_token(realm="other-realm")),
    ("错 issuer", make_token(iss="evil-ledger")),
])
def test_invalid_capability_tokens_401(token_desc, token):
    if token is None:
        token = make_token(signing_key=SigningKey.generate())
    resp = client().get("/api/v1/grants",
                        headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401, token_desc


def test_jti_rebinding_replayed_token_401():
    # 同 jti 换 payload（不同 token 内容）→ 重放拒绝 → 回退后匿名 401
    t1 = make_token()
    t2 = make_token(jti="cap-test-1", sub="device-attacker")
    c = client()
    assert c.get("/api/v1/grants",
                 headers={"Authorization": f"Bearer {t1}"}).status_code == 200
    assert c.get("/api/v1/grants",
                 headers={"Authorization": f"Bearer {t2}"}).status_code == 401


def test_same_token_reuse_allowed():
    # 同一 token 正常复用（API 鉴权非一次性）不被 jti 检查误伤
    token = make_token()
    c = client()
    for _ in range(3):
        assert c.get("/api/v1/grants",
                     headers={"Authorization": f"Bearer {token}"}).status_code == 200


# ---- 静态 token 双验回归 ----

def test_static_token_regression_still_owner():
    resp = client().get("/api/v1/grants",
                        headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 200


def test_static_token_write_still_allowed():
    resp = client().post("/api/v1/config", json={},
                         headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code < 500 and resp.status_code != 403


# ---- 验签模块单元 ----

def test_verify_returns_payload():
    payload = cap_token.verify(make_token(), now=time.time())
    assert payload["sub"] == "device-abc"
    assert payload["scopes"] == ["config.write"]


def test_verify_rejects_garbage():
    for bad in ("", "a.b", "x.y.z", f"{TOKEN}.extra"):
        with pytest.raises(cap_token.CapabilityTokenError):
            cap_token.verify(bad)


def test_realm_key_env_missing_and_no_ledger_fails_closed(monkeypatch):
    monkeypatch.delenv("COTYK_REALM_PUBKEY", raising=False)
    with pytest.raises(cap_token.CapabilityTokenError):
        cap_token.verify(make_token())


def test_manifest_last_known_good_used(monkeypatch, tmp_path):
    manifest = {
        "realm_id": REALM_ID, "realm_epoch": 1, "manifest_version": 1,
        "signed_at": "2026-11-21T00:00:00+08:00",
        "expires_at": "2026-11-22T00:00:00+08:00",
        "algorithm": "ed25519", "public_key": PUB_HEX,
    }
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    manifest["signature"] = SK.sign(payload).signature.hex()
    path = tmp_path / "realm_manifest_lastknown.json"
    path.write_text(json.dumps(manifest))
    monkeypatch.delenv("COTYK_REALM_PUBKEY", raising=False)
    monkeypatch.setattr(cap_token, "MANIFEST_CACHE_FILE", path)
    cap_token.reset_state()
    assert cap_token.verify(make_token(), now=time.time())["sub"] == "device-abc"


# ---- 能力广播 ----

def test_server_info_broadcasts_capability_auth():
    resp = client().get("/api/v1/server-info",
                        headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 200
    cap_auth = resp.json()["data"]["capability_auth"]
    assert cap_auth["supported"] is True
    assert cap_auth["audience"] == f"bridge:{config.load_bridge_id()}"
    assert cap_auth["static_token_accepted"] is True
