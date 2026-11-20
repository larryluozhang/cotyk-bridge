"""ADR-REALM-v1 M4 桥侧：host key / 注册签名 / token 管理 / 旧 token 回退审计。"""
from __future__ import annotations

import base64
import json
import time

import pytest
from nacl.signing import SigningKey

from bridge import host_token
from bridge.host_token import (
    BRIDGE_HOST_CAPABILITIES,
    HostRegistrationError,
    HostTokenManager,
    host_reg_signing_bytes,
    host_pubkey_fingerprint,
    register_host,
)


def test_scopes_fixed_no_dispatch_grant():
    assert BRIDGE_HOST_CAPABILITIES == (
        "bridge.heartbeat", "session.report",
        "artifact.submit", "worker.control")
    assert "task.dispatch" not in BRIDGE_HOST_CAPABILITIES
    assert "grant.manage" not in BRIDGE_HOST_CAPABILITIES


def test_host_key_persisted_and_fingerprint(tmp_path, monkeypatch):
    monkeypatch.setattr(host_token, "HOST_KEY_FILE",
                        tmp_path / "host_ed25519.json")
    pub1, fp1 = host_pubkey_fingerprint()
    assert fp1.startswith("sha256:") and len(fp1) == 71
    # 二次读取同一密钥；文件权限 0600
    pub2, fp2 = host_pubkey_fingerprint()
    assert pub1 == pub2 and fp1 == fp2
    mode = (tmp_path / "host_ed25519.json").stat().st_mode & 0o777
    assert mode == 0o600


def test_registration_signature_verifies(tmp_path, monkeypatch):
    monkeypatch.setattr(host_token, "HOST_KEY_FILE",
                        tmp_path / "host_ed25519.json")
    pub_b64, _ = host_pubkey_fingerprint()
    raw = host_reg_signing_bytes(realm_id="default", bridge_id="b1",
                                 public_key_b64=pub_b64, nonce="n0nce")
    assert raw.startswith(b"cotyk-host-reg-v1|")
    seed = base64.b64decode(
        json.loads((tmp_path / "host_ed25519.json").read_text())["secret_key"])
    sig = SigningKey(seed).sign(raw).signature
    SigningKey(seed).verify_key.verify(raw, sig)  # 不抛即验签通过


def test_register_host_parses_token(tmp_path, monkeypatch):
    monkeypatch.setattr(host_token, "HOST_KEY_FILE",
                        tmp_path / "host_ed25519.json")

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({
                "capability_token": "cap-tok-1",
                "expires_at": time.time() + 900,
                "scopes": list(BRIDGE_HOST_CAPABILITIES),
            }).encode()

    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["body"] = json.loads(req.data)
        return Resp()

    monkeypatch.setattr(host_token.urllib.request, "urlopen", fake_urlopen)
    info = register_host("http://ledger:9300")
    assert info["capability_token"] == "cap-tok-1"
    assert info["expires_at"] > time.time()
    assert seen["url"].endswith("/api/v1/hosts/register")
    assert set(seen["body"]["capabilities"]) == set(BRIDGE_HOST_CAPABILITIES)


def test_register_host_rejects_overbroad_scopes(tmp_path, monkeypatch):
    monkeypatch.setattr(host_token, "HOST_KEY_FILE",
                        tmp_path / "host_ed25519.json")

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({
                "capability_token": "t",
                "scopes": list(BRIDGE_HOST_CAPABILITIES) + ["task.dispatch"],
            }).encode()

    monkeypatch.setattr(host_token.urllib.request, "urlopen",
                        lambda req, timeout=None: Resp())
    with pytest.raises(HostRegistrationError, match="越界"):
        register_host("http://ledger:9300")


def _mgr(tmp_path, monkeypatch, *, enabled=True, url="http://ledger:9300",
         fail=False):
    monkeypatch.setattr(host_token, "HOST_KEY_FILE",
                        tmp_path / "host_ed25519.json")
    monkeypatch.delenv("COTYK_HOST_TOKEN_ENROLL", raising=False)
    events = []
    monkeypatch.setattr(host_token.audit, "log_event",
                        lambda **kw: events.append(kw))

    if fail:
        def bad_urlopen(req, timeout=None):
            raise host_token.urllib.error.HTTPError(
                req.full_url, 404, "not found", None, None)
        monkeypatch.setattr(host_token.urllib.request, "urlopen",
                            bad_urlopen)
    else:
        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({
                    "capability_token": "fresh-token",
                    "expires_at": time.time() + 900,
                }).encode()
        monkeypatch.setattr(host_token.urllib.request, "urlopen",
                            lambda req, timeout=None: Resp())
    mgr = HostTokenManager(enabled=enabled, ledger_url=url,
                           legacy_token_provider=lambda: "legacy-tok")
    return mgr, events


def test_manager_whitelisted_caps_use_host_token(tmp_path, monkeypatch):
    for cap in BRIDGE_HOST_CAPABILITIES:
        mgr, events = _mgr(tmp_path, monkeypatch)
        headers = mgr.get_ledger_headers(cap)
        assert headers["Authorization"] == "Bearer fresh-token"
        assert events == []


def test_manager_non_whitelisted_caps_stay_legacy(tmp_path, monkeypatch):
    mgr, events = _mgr(tmp_path, monkeypatch)
    for cap in ("task.dispatch", "grant.manage"):
        headers = mgr.get_ledger_headers(cap)
        assert headers["Authorization"] == "Bearer legacy-tok"
    assert [e["event"] for e in events] == ["ledger_legacy_call"] * 2
    assert [e["summary"] for e in events] == ["task.dispatch", "grant.manage"]


def test_manager_disabled_or_unconfigured(tmp_path, monkeypatch):
    mgr, events = _mgr(tmp_path, monkeypatch, enabled=False)
    assert mgr.get_capability_token() == ""
    assert mgr.get_ledger_headers("bridge.heartbeat")["Authorization"] == \
        "Bearer legacy-tok"
    assert [e["event"] for e in events] == ["ledger_legacy_call"]

    mgr2, _ = _mgr(tmp_path, monkeypatch, enabled=True, url="")
    assert mgr2.get_capability_token() == ""
    assert mgr2.get_ledger_headers("bridge.heartbeat")["Authorization"] == \
        "Bearer legacy-tok"


def test_manager_falls_back_on_register_failure(tmp_path, monkeypatch):
    mgr, events = _mgr(tmp_path, monkeypatch, fail=True)
    assert mgr.get_capability_token() == ""
    headers = mgr.get_ledger_headers("bridge.heartbeat")
    assert headers["Authorization"] == "Bearer legacy-tok"
    kinds = [e["event"] for e in events]
    assert "ledger_host_register_failed" in kinds
    assert "ledger_legacy_call" in kinds


def test_manager_refreshes_near_expiry(tmp_path, monkeypatch):
    mgr, events = _mgr(tmp_path, monkeypatch)
    # 手动置一个即将过期的缓存 token（剩余寿命 < 20% TTL）
    mgr._token = "stale-token"
    mgr._expires_at = time.time() + 60  # 60 < 900*0.2
    assert mgr.get_capability_token() == "fresh-token"
    # 新鲜缓存内不发起网络刷新
    mgr._token = "fresh-token"
    mgr._expires_at = time.time() + 800
    assert mgr.get_capability_token() == "fresh-token"
    assert events == []
