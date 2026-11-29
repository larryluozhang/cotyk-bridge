"""M4 桥侧短期 token：换发 / 1-3-TTL 轮换 / 404 回落 / 退避重试 / env scrub。"""
from __future__ import annotations

import json
import time
import urllib.error

import pytest

from bridge import ledger_token
from bridge.ledger_token import (
    LedgerTokenError,
    LedgerTokenManager,
    refresh_short_token,
    scrub_credentials_env,
)


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self._payload).encode()


def _ok_payload(token="cap-1", ttl=900, now=1000.0):
    return {"token": token, "token_type": "capability",
            "expires_at": now + ttl, "expires_in": ttl}


def _mgr(clock, monkeypatch, *, url="http://ledger:9300",
         bootstrap="static-tok", behavior=None):
    """behavior: list，元素为 payload dict 或 Exception；每次 refresh 弹出。"""
    calls = []
    behavior = list(behavior or [])

    def fake_refresh(ledger_url, *, route, credential, ttl_seconds=900,
                     timeout=10.0):
        calls.append({"ledger_url": ledger_url, "route": route,
                      "credential": credential})
        item = behavior.pop(0) if behavior else _ok_payload(now=clock())
        if isinstance(item, Exception):
            raise item
        return {"token": item["token"], "expires_at": item["expires_at"],
                "expires_in": item.get("expires_in", 900)}

    monkeypatch.setattr(ledger_token, "refresh_short_token", fake_refresh)
    mgr = LedgerTokenManager(ledger_url=url, route="bridge-x",
                             bootstrap_provider=lambda: bootstrap,
                             now_fn=clock)
    return mgr, calls


# ---------- refresh_short_token HTTP 层 ----------

def test_refresh_posts_to_token_refresh_endpoint(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["auth"] = req.headers.get("Authorization")
        seen["body"] = json.loads(req.data)
        return _Resp(_ok_payload("cap-xyz", now=time.time()))

    monkeypatch.setattr(ledger_token.urllib.request, "urlopen", fake_urlopen)
    info = refresh_short_token("http://ledger:9300/", route="x1:claude",
                               credential="static-tok")
    assert info["token"] == "cap-xyz"
    assert seen["url"] ==         "http://ledger:9300/api/v1/bridges/x1%3Aclaude/token:refresh"
    assert seen["auth"] == "Bearer static-tok"
    assert seen["body"] == {"ttl_seconds": 900}


def test_refresh_404_raises_unsupported(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 404, "nf", None, None)

    monkeypatch.setattr(ledger_token.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(LedgerTokenError) as ei:
        refresh_short_token("http://ledger:9300", route="r", credential="c")
    assert ei.value.kind == "unsupported" and ei.value.status == 404


def test_refresh_network_error_kind(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.URLError("conn refused")

    monkeypatch.setattr(ledger_token.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(LedgerTokenError) as ei:
        refresh_short_token("http://ledger:9300", route="r", credential="c")
    assert ei.value.kind == "network"


def test_refresh_missing_token_field(monkeypatch):
    monkeypatch.setattr(ledger_token.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp({"expires_at": 1}))
    with pytest.raises(LedgerTokenError) as ei:
        refresh_short_token("http://ledger:9300", route="r", credential="c")
    assert ei.value.kind == "bad_payload"


# ---------- 换发 ----------

def test_first_call_exchanges_bootstrap_for_short_token(monkeypatch):
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch)
    headers = mgr.ledger_headers()
    assert headers["Authorization"] == "Bearer cap-1"
    assert len(calls) == 1
    assert calls[0]["credential"] == "static-tok"  # bootstrap 凭证换发
    assert calls[0]["route"] == "bridge-x"


def test_fresh_token_cached_no_repeat_refresh(monkeypatch):
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch)
    assert mgr.get_token() == "cap-1"
    clock.t += 100  # 剩余 800 > 900/3=300，仍在新鲜窗口
    assert mgr.get_token() == "cap-1"
    assert len(calls) == 1


def test_no_ledger_url_returns_empty(monkeypatch):
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch, url="")
    assert mgr.get_token() == ""
    assert mgr.ledger_headers()["Authorization"] == "Bearer static-tok"
    assert calls == []


# ---------- 轮换：剩余 < 1/3 TTL 主动刷新 ----------

def test_rotates_when_below_third_of_ttl(monkeypatch):
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch, behavior=[
        _ok_payload("cap-1", ttl=900, now=1000.0),
        _ok_payload("cap-2", ttl=900, now=1601.0),
    ])
    assert mgr.get_token() == "cap-1"
    clock.t = 1600.0  # 剩余 300，恰在 1/3 边界（不 > 即刷新）
    assert mgr.get_token() == "cap-2"
    assert len(calls) == 2
    # 轮换时用 bootstrap 凭证换发（静态 token 并存窗口内服务端仍认）
    assert calls[1]["credential"] == "static-tok"


def test_rotation_uses_measured_ttl(monkeypatch):
    """短 TTL 签发按实际 expires_in 计算 1/3 阈值。"""
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch, behavior=[
        _ok_payload("cap-1", ttl=120, now=1000.0),   # 阈值 40s
        _ok_payload("cap-2", ttl=120, now=1081.0),
    ])
    assert mgr.get_token() == "cap-1"
    clock.t = 1079.0  # 剩余 41 > 40，仍新鲜
    assert mgr.get_token() == "cap-1"
    assert len(calls) == 1
    clock.t = 1081.0  # 剩余 39 < 40，刷新
    assert mgr.get_token() == "cap-2"
    assert len(calls) == 2


# ---------- 刷新失败退避 + 并存窗口不断联 ----------

def test_refresh_failure_keeps_old_token_within_coexist(monkeypatch):
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch, behavior=[
        _ok_payload("cap-1", ttl=900, now=1000.0),
        LedgerTokenError("boom", kind="network"),
    ])
    assert mgr.get_token() == "cap-1"
    clock.t = 1601.0  # 低于 1/3 阈值，触发刷新但失败
    # 旧 token 虽过 1/3 阈值但未过期，并存窗口内继续用（不断联）
    assert mgr.get_token() == "cap-1"
    assert len(calls) == 2


def test_backoff_skips_refresh_until_retry_at(monkeypatch):
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch, behavior=[
        LedgerTokenError("boom", kind="network"),
        _ok_payload("cap-ok", ttl=900, now=1031.0),
    ])
    # 第一次：无缓存 token + 刷新失败 → 回落 bootstrap
    mgr2, calls2 = _mgr(clock, monkeypatch, behavior=[
        LedgerTokenError("boom", kind="network"),
        _ok_payload("cap-ok", ttl=900, now=1031.0),
    ])
    assert mgr2.ledger_headers()["Authorization"] == "Bearer static-tok"
    assert len(calls2) == 1
    clock.t += 10   # 退避中（<30s）：不再请求，直接回落
    assert mgr2.ledger_headers()["Authorization"] == "Bearer static-tok"
    assert len(calls2) == 1
    clock.t += 25   # 过退避窗口：重试成功
    assert mgr2.get_token() == "cap-ok"
    assert len(calls2) == 2


def test_expired_token_beyond_grace_falls_back_to_bootstrap(monkeypatch):
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch, behavior=[
        _ok_payload("cap-1", ttl=900, now=1000.0),
        LedgerTokenError("down", kind="network"),
        LedgerTokenError("down", kind="network"),
    ])
    assert mgr.get_token() == "cap-1"
    clock.t = 1601.0  # 刷新失败，旧 token 并存窗口续命
    assert mgr.get_token() == "cap-1"
    clock.t = 1000.0 + 900 + 601  # 超过过期+并存宽限（600s）
    # 退避早已过（上次失败在 1601），再次刷新失败 → 回落 bootstrap
    assert mgr.ledger_headers()["Authorization"] == "Bearer static-tok"


# ---------- 兼容期：账本未开 M4（404）回落静态 ----------

def test_404_falls_back_to_static_and_caches(monkeypatch):
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch, behavior=[
        LedgerTokenError("nf", kind="unsupported", status=404),
    ])
    assert mgr.ledger_headers()["Authorization"] == "Bearer static-tok"
    assert len(calls) == 1
    clock.t += 100  # 404 状态缓存期内不再请求
    assert mgr.ledger_headers()["Authorization"] == "Bearer static-tok"
    assert len(calls) == 1
    assert mgr.status()["mode"] == "unsupported_fallback"


def test_404_cache_expires_and_recovers(monkeypatch):
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch, behavior=[
        LedgerTokenError("nf", kind="unsupported", status=404),
        _ok_payload("cap-up", ttl=900, now=1400.0),
    ])
    assert mgr.ledger_headers()["Authorization"] == "Bearer static-tok"
    clock.t += ledger_token.UNSUPPORTED_CACHE_SECONDS + 1  # 账本已升级
    assert mgr.get_token() == "cap-up"
    assert len(calls) == 2


def test_note_unsupported_marks_fallback(monkeypatch):
    clock = _Clock()
    mgr, calls = _mgr(clock, monkeypatch)
    mgr.note_unsupported()
    assert mgr.ledger_headers()["Authorization"] == "Bearer static-tok"
    assert calls == []


# ---------- 凭证不落日志 ----------

def test_token_never_in_audit(monkeypatch):
    clock = _Clock()
    events = []
    monkeypatch.setattr(ledger_token.audit, "log_event",
                        lambda **kw: events.append(kw))
    mgr, _ = _mgr(clock, monkeypatch, behavior=[
        _ok_payload("cap-secret-1", ttl=900, now=1000.0),
        LedgerTokenError("boom", kind="network"),
    ])
    mgr.get_token()
    clock.t = 1601.0
    mgr.get_token()  # 触发失败审计
    blob = json.dumps(events, ensure_ascii=False)
    assert "cap-secret-1" not in blob
    assert "static-tok" not in blob


# ---------- env scrub ----------

def test_scrub_removes_bridge_and_credential_env():
    src = {
        "PATH": "/usr/bin",
        "HOME": "/home/x",
        "COTYK_LEDGER_URL": "http://ledger:9300",
        "COTYK_LEDGER_TOKEN": "abc",
        "COTYK_REALM_PUBKEY": "deadbeef",
        "CLAUDE_BRIDGE_TOKEN": "static-tok",
        "WIRE_ACTIVITY_WEBHOOK_URL": "http://ledger:9300/hook",
        "MY_API_KEY": "k",
        "DB_PASSWORD": "p",
        "APP_SECRET": "s",
        "SSH_PRIVATE_KEY": "pk",
        "AWS_CREDENTIAL_FILE": "cf",
        "FREELLMAPI_API_KEY": "cli-own-key",
        "KIMI_SHARE_DIR": "/tmp/kimi",
    }
    out = scrub_credentials_env(src)
    assert out["PATH"] == "/usr/bin"
    assert out["HOME"] == "/home/x"
    assert out["KIMI_SHARE_DIR"] == "/tmp/kimi"
    for k in ("COTYK_LEDGER_URL", "COTYK_LEDGER_TOKEN", "COTYK_REALM_PUBKEY",
              "CLAUDE_BRIDGE_TOKEN", "WIRE_ACTIVITY_WEBHOOK_URL",
              "MY_API_KEY", "DB_PASSWORD", "APP_SECRET", "SSH_PRIVATE_KEY",
              "AWS_CREDENTIAL_FILE", "FREELLMAPI_API_KEY"):
        assert k not in out, k


def test_scrub_does_not_mutate_input():
    src = {"CLAUDE_BRIDGE_TOKEN": "x", "PATH": "/bin"}
    out = scrub_credentials_env(src)
    assert src["CLAUDE_BRIDGE_TOKEN"] == "x"
    assert "CLAUDE_BRIDGE_TOKEN" not in out


def test_scrub_defaults_to_os_environ(monkeypatch):
    monkeypatch.setenv("COTYK_LEDGER_TOKEN", "leak")
    monkeypatch.setenv("BRIDGE_NORMAL_VAR", "keep")
    out = scrub_credentials_env()
    assert "COTYK_LEDGER_TOKEN" not in out
    assert out["BRIDGE_NORMAL_VAR"] == "keep"


# ---------- 凭证文件 0600 复核 ----------

def test_credential_file_perm_fixed(tmp_path, monkeypatch):
    tok = tmp_path / "token"
    tok.write_text("s3cr3t")
    tok.chmod(0o644)
    monkeypatch.setattr(ledger_token, "TOKEN_FILE", tok)
    monkeypatch.setattr(ledger_token, "BRIDGE_ID_FILE", tmp_path / "nope")
    monkeypatch.setattr(ledger_token, "DATA_DIR", tmp_path / "data")
    events = []
    monkeypatch.setattr(ledger_token.audit, "log_event",
                        lambda **kw: events.append(kw))
    ledger_token.audit_credential_files_once()
    assert (tok.stat().st_mode & 0o777) == 0o600
    assert [e["event"] for e in events] == ["credential_file_perm_fixed"]
    assert "s3cr3t" not in json.dumps(events)
