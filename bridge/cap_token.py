"""ADR-REALM-v1 §1-D3（REALM-P1-6）：桥侧设备 capability token 验签。

app 持设备身份（realm 配对的设备私钥/账本签发的短期 capability token），
桥不再要求客户端维护静态桥 token。token 为账本 Ed25519 签名的 JWT 风格
三段式（与 ledger/auth.py issue_capability_token 同构）：
    base64url(header).base64url(payload).base64url(sig)

校验链：验签（Realm 公钥）→ iss/realm_id → audience（本桥）→ exp/nbf
→ scopes 存在 → jti 绑定重放检查（同 jti 换 token 内容即拒；
同一 token 正常复用不受影响——API 鉴权 token 非一次性）。

Realm 公钥来源（按序）：
1. env COTYK_REALM_PUBKEY（hex，离线/测试覆盖）；
2. 内存缓存（TTL 6h）；
3. last-known-good 落盘（data/realm_manifest_lastknown.json）；
4. 拉账本 GET /api/v1/realm/manifest（用旧静态 token 鉴权），验 manifest
   自签名后入库。

任何失败（签名/受众/过期/重放/公钥不可得）抛 CapabilityTokenError，
调用方（authz）回退静态 token 双验路径——迁移期静态 token 原样保留。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request

from .config import DATA_DIR, ensure_dirs, load_bridge_id, load_token

ISSUER = "cotyk-ledger"
ALGORITHM = "EdDSA"

MANIFEST_CACHE_FILE = DATA_DIR / "realm_manifest_lastknown.json"
MANIFEST_REFRESH_SECONDS = 6 * 3600  # manifest 本身 24h 有效，取 1/4 刷新
CLOCK_SKEW_SECONDS = 30

_REALM_ROLES = {"owner", "operator", "viewer"}


class CapabilityTokenError(Exception):
    """capability token 校验失败（reason 供审计/401）。"""


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def audience() -> str:
    """本桥的 token audience：env 覆盖，默认 bridge:<bridge_id>。"""
    env = os.environ.get("COTYK_BRIDGE_AUDIENCE", "").strip()
    if env:
        return env
    return f"bridge:{load_bridge_id()}"


# ---- jti 绑定重放检查（内存态；单进程桥足够，jti 随 exp 淘汰） ----

_JTI_LOCK = threading.Lock()
_JTI_SEEN: dict[str, tuple[str, int]] = {}  # jti -> (token_fingerprint, exp)


def _token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _check_jti_replay(payload: dict, token: str) -> None:
    jti = payload.get("jti") or ""
    if not jti:
        raise CapabilityTokenError("token 缺 jti")
    fp = _token_fingerprint(token)
    now = int(time.time())
    with _JTI_LOCK:
        for k in [k for k, (_, exp) in _JTI_SEEN.items() if exp <= now]:
            del _JTI_SEEN[k]
        seen = _JTI_SEEN.get(jti)
        if seen is not None and seen[0] != fp:
            raise CapabilityTokenError("jti 已被其他 token 使用（重放拒绝）")
        _JTI_SEEN[jti] = (fp, int(payload.get("exp") or 0))


def reset_state() -> None:
    """测试钩子：清空 jti 表与公钥缓存。"""
    with _JTI_LOCK:
        _JTI_SEEN.clear()
    with _KEY_LOCK:
        _KEY_CACHE["pub_hex"] = ""
        _KEY_CACHE["fetched_at"] = 0.0


# ---- Realm 公钥缓存（TTL + last-known-good + 失效回退） ----

_KEY_LOCK = threading.Lock()
_KEY_CACHE: dict = {"pub_hex": "", "fetched_at": 0.0}


def _manifest_self_signature_ok(manifest: dict) -> bool:
    """manifest 自签名校验（public_key 字段即签名公钥，TOFU 入库）。"""
    from nacl.signing import VerifyKey
    material = {k: v for k, v in manifest.items() if k != "signature"}
    payload = json.dumps(material, sort_keys=True,
                         separators=(",", ":")).encode()
    try:
        VerifyKey(bytes.fromhex(manifest["public_key"])).verify(
            payload, bytes.fromhex(manifest["signature"]))
        return True
    except Exception:
        return False


def _fetch_realm_pubkey_from_ledger(ledger_url: str,
                                    timeout: float = 10.0) -> str | None:
    """账本拉签署 manifest，取 realm 公钥（hex）；用旧静态 token 鉴权。"""
    token = load_token()
    req = urllib.request.Request(
        ledger_url.rstrip("/") + "/api/v1/realm/manifest",
        headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError):
        return None
    manifest = data.get("manifest") or {}
    if manifest.get("public_key") and _manifest_self_signature_ok(manifest):
        ensure_dirs()
        tmp = MANIFEST_CACHE_FILE.with_suffix(f".tmp.{secrets.token_hex(4)}")
        tmp.write_text(json.dumps(manifest, ensure_ascii=False))
        tmp.chmod(0o600)
        os.replace(tmp, MANIFEST_CACHE_FILE)
        return manifest["public_key"]
    return None


def _last_known_good_pubkey() -> str:
    try:
        manifest = json.loads(MANIFEST_CACHE_FILE.read_text())
        pub = manifest.get("public_key") or ""
        if pub and _manifest_self_signature_ok(manifest):
            return pub
    except Exception:
        pass
    return ""


def realm_public_key(ledger_url: str | None = None) -> str:
    """Realm 签名公钥（hex）；env 覆盖 → 缓存 → last-known-good → 拉账本。

    全部不可得抛 CapabilityTokenError（调用方回退静态 token）。
    """
    env = os.environ.get("COTYK_REALM_PUBKEY", "").strip()
    if env:
        return env
    with _KEY_LOCK:
        now = time.time()
        if _KEY_CACHE["pub_hex"] and \
                now - _KEY_CACHE["fetched_at"] < MANIFEST_REFRESH_SECONDS:
            return _KEY_CACHE["pub_hex"]
    pub = _last_known_good_pubkey()
    if not pub and ledger_url:
        pub = _fetch_realm_pubkey_from_ledger(ledger_url) or ""
    if not pub:
        raise CapabilityTokenError("realm 公钥不可得（账本未配置/不可达）")
    with _KEY_LOCK:
        _KEY_CACHE["pub_hex"] = pub
        _KEY_CACHE["fetched_at"] = time.time()
    return pub


def _ledger_url() -> str:
    return os.environ.get("COTYK_LEDGER_URL", "").strip()


# ---- 验签主入口 ----

def verify(token: str, *, audience_expected: str | None = None,
           now: float | None = None, ledger_url: str | None = None,
           realm_id: str | None = None) -> dict:
    """校验设备 capability token，通过返回 payload，失败抛
    CapabilityTokenError（authz 捕获后回退静态 token 双验）。"""
    audience_expected = audience_expected or audience()
    ledger_url = ledger_url if ledger_url is not None else _ledger_url()
    realm_id = realm_id or os.environ.get("COTYK_REALM_ID", "default")
    now = time.time() if now is None else now

    parts = token.split(".")
    if len(parts) != 3:
        raise CapabilityTokenError("token 格式非法")
    try:
        header = json.loads(_b64d(parts[0]))
        payload = json.loads(_b64d(parts[1]))
        sig = _b64d(parts[2])
    except (ValueError, json.JSONDecodeError):
        raise CapabilityTokenError("token 编码非法") from None
    if header.get("alg") != ALGORITHM:
        raise CapabilityTokenError(f"alg 不支持: {header.get('alg')!r}")

    pub_hex = realm_public_key(ledger_url)
    from nacl.exceptions import BadSignatureError
    from nacl.signing import VerifyKey
    try:
        VerifyKey(bytes.fromhex(pub_hex)).verify(
            (parts[0] + "." + parts[1]).encode(), sig)
    except (BadSignatureError, ValueError):
        raise CapabilityTokenError("token 签名校验失败") from None

    if payload.get("iss") != ISSUER:
        raise CapabilityTokenError(f"iss 不符: {payload.get('iss')!r}")
    if payload.get("realm_id") != realm_id:
        raise CapabilityTokenError(
            f"realm_id 不符: {payload.get('realm_id')!r}")
    if payload.get("aud") != audience_expected:
        raise CapabilityTokenError(f"audience 不符: {payload.get('aud')!r}")
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp <= now:
        raise CapabilityTokenError("token 已过期")
    nbf = payload.get("nbf")
    if isinstance(nbf, (int, float)) and nbf > now + CLOCK_SKEW_SECONDS:
        raise CapabilityTokenError("token 尚未生效")
    if not payload.get("sub"):
        raise CapabilityTokenError("token 缺 sub（设备身份）")
    if not isinstance(payload.get("scopes"), list):
        raise CapabilityTokenError("token 缺 scopes")
    _check_jti_replay(payload, token)
    return payload


def role_of(payload: dict) -> str:
    """payload → 三角色名；账本未显式签 role 时取保守默认 viewer。"""
    role = (payload.get("role") or "viewer").lower()
    return role if role in _REALM_ROLES else "viewer"
