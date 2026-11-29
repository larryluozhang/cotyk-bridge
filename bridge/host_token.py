"""ADR-REALM-v1 M4：桥侧 host 身份 + 短期 capability token。

每桥生成独立 host key（Ed25519，与设备配对用的 bridge_ed25519.json 分离），
向账本注册换取短期 capability token。token 范围恒为
BRIDGE_HOST_CAPABILITIES 四项（bridge.heartbeat / session.report /
artifact.submit / worker.control），绝不包含 task.dispatch / grant.manage。

未启用（默认）或注册失败时回退旧共享 token，并对每次旧 token 调用写
审计（event=ledger_legacy_call），供逐桥灰度期统计流量归零。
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

from .config import BRIDGE_DIR, ensure_dirs, load_bridge_id
from . import audit

HOST_KEY_FILE = BRIDGE_DIR / "host_ed25519.json"

# M4 定案：桥 host token 恒为此四项，不含 task.dispatch / grant.manage
BRIDGE_HOST_CAPABILITIES = (
    "bridge.heartbeat",
    "session.report",
    "artifact.submit",
    "worker.control",
)

REG_SIGNING_PREFIX = "cotyk-host-reg-v1"
# 提前刷新：token 剩余寿命 < 20% 时换新
REFRESH_MARGIN_RATIO = 0.2
DEFAULT_TOKEN_TTL_SECONDS = 900


def _atomic_write_json(path, payload: dict) -> None:
    tmp = path.with_suffix(f".tmp.{secrets.token_hex(4)}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    tmp.chmod(0o600)
    os.replace(tmp, path)


def _load_host_keypair() -> tuple[bytes, bytes]:
    """桥 host 密钥对：首启生成，0600 持久化（与设备配对密钥分离）。"""
    ensure_dirs()
    if HOST_KEY_FILE.exists():
        data = json.loads(HOST_KEY_FILE.read_text())
        return (base64.b64decode(data["public_key"]),
                base64.b64decode(data["secret_key"]))
    from nacl.signing import SigningKey
    sk = SigningKey.generate()
    pub = bytes(sk.verify_key)
    seed = bytes(sk)
    _atomic_write_json(HOST_KEY_FILE, {
        "public_key": base64.b64encode(pub).decode(),
        "secret_key": base64.b64encode(seed).decode(),
    })
    return pub, seed


def host_pubkey_fingerprint() -> tuple[str, str]:
    """返回 (公钥 b64, 指纹)。指纹：sha256:<64hex>。"""
    pub, _ = _load_host_keypair()
    fp = "sha256:" + hashlib.sha256(pub).hexdigest()
    return base64.b64encode(pub).decode(), fp


def host_reg_signing_bytes(*, realm_id: str, bridge_id: str,
                           public_key_b64: str, nonce: str) -> bytes:
    """注册签名原文；与 registry cotyk-reg-v1 同风格，前缀区分用途。"""
    return "|".join([REG_SIGNING_PREFIX, realm_id, bridge_id,
                     public_key_b64, nonce]).encode()


def register_host(ledger_url: str, *, realm_id: str = "default",
                  timeout: float = 10.0) -> dict:
    """向账本注册 host，换取短期 capability token。

    账本侧端点随 P0-2 后落地；未上线（404）抛 HostRegistrationError，
    调用方回退旧共享 token 并照常打审计。
    """
    import json as _json
    from nacl.signing import SigningKey
    pub, seed = _load_host_keypair()
    pub_b64 = base64.b64encode(pub).decode()
    nonce = secrets.token_hex(16)
    signing = SigningKey(seed)
    sig = signing.sign(
        host_reg_signing_bytes(realm_id=realm_id,
                               bridge_id=load_bridge_id(),
                               public_key_b64=pub_b64, nonce=nonce)).signature
    body = _json.dumps({
        "v": 1,
        "bridge_id": load_bridge_id(),
        "realm_id": realm_id,
        "public_key": pub_b64,
        "nonce": nonce,
        "signature": base64.b64encode(sig).decode(),
        "capabilities": list(BRIDGE_HOST_CAPABILITIES),
    }).encode()
    req = urllib.request.Request(
        ledger_url.rstrip("/") + "/api/v1/hosts/register",
        data=body, method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise HostRegistrationError(
                "账本未开 M4 注册端点（404），回落现状",
                unsupported=True) from e
        raise HostRegistrationError(f"账本注册失败 HTTP {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HostRegistrationError(f"账本不可达: {e}") from e
    token = data.get("capability_token") or ""
    if not token:
        raise HostRegistrationError("账本响应缺 capability_token")
    scopes = data.get("scopes") or list(BRIDGE_HOST_CAPABILITIES)
    unexpected = set(scopes) - set(BRIDGE_HOST_CAPABILITIES)
    if unexpected:
        raise HostRegistrationError(
            f"账本签发越界 scopes: {sorted(unexpected)}")
    return {
        "capability_token": token,
        "scopes": scopes,
        "expires_at": float(data.get("expires_at") or
                            (time.time() + DEFAULT_TOKEN_TTL_SECONDS)),
    }


class HostRegistrationError(Exception):
    def __init__(self, message: str, *, unsupported: bool = False):
        super().__init__(message)
        self.unsupported = unsupported


class HostTokenManager:
    """缓存 + 自动续期的 host capability token；失败回退旧共享 token。"""

    def __init__(self, *, enabled: bool | None = None,
                 ledger_url: str | None = None,
                 legacy_token_provider=None,
                 realm_id: str | None = None):
        self.enabled = (os.environ.get("COTYK_HOST_TOKEN_ENROLL", "").strip()
                        in {"1", "true", "yes"}
                        if enabled is None else enabled)
        self.ledger_url = ledger_url or os.environ.get("COTYK_LEDGER_URL", "")
        self.realm_id = realm_id or os.environ.get("COTYK_REALM_ID",
                                                   "default")
        self._legacy_token_provider = (legacy_token_provider
                                       or self._default_legacy_token)
        self._lock = threading.Lock()
        self._token: str = ""
        self._expires_at: float = 0.0

    @staticmethod
    def _default_legacy_token() -> str:
        # 兼容期回落：bootstrap 凭证经 token:refresh 换短期 token；
        # 账本未开 M4（404）时其内部回落静态 token 现状，不炸。
        try:
            from .ledger_token import get_ledger_token_manager
            return get_ledger_token_manager().get_token() or \
                get_ledger_token_manager()._bootstrap_provider() or ""
        except Exception:
            try:
                from .config import load_token
                return load_token()
            except Exception:
                return ""

    def _refresh(self) -> dict:
        info = register_host(self.ledger_url, realm_id=self.realm_id)
        self._token = info["capability_token"]
        self._expires_at = info["expires_at"]
        return info

    def get_capability_token(self) -> str:
        """启用时返回有效 host token（不够新鲜先续期）；失败回退 None。"""
        if not self.enabled or not self.ledger_url:
            return ""
        with self._lock:
            now = time.time()
            if self._token and self._expires_at - now > \
                    DEFAULT_TOKEN_TTL_SECONDS * REFRESH_MARGIN_RATIO:
                return self._token
            try:
                self._refresh()
                return self._token
            except HostRegistrationError as e:
                audit.log_event(
                    event="ledger_host_register_failed",
                    endpoint="/api/v1/hosts/register",
                    summary=str(e), status=0)
                if e.unsupported:
                    try:
                        from .ledger_token import get_ledger_token_manager
                        get_ledger_token_manager().note_unsupported()
                    except Exception:
                        pass
                return ""

    def get_ledger_headers(self, capability: str) -> dict:
        """账本调用的 Authorization 头；host token 优先，回退旧共享 token。

        capability 不在 M4 白名单时一律走旧共享 token 并审计（灰度观察期，
        task.dispatch / grant.manage 迁移由 M5+ 决定，不在本模块范围）。
        """
        legacy_used = False
        token = ""
        if capability in BRIDGE_HOST_CAPABILITIES:
            token = self.get_capability_token()
        if not token:
            token = self._legacy_token_provider() or ""
            legacy_used = True
        if legacy_used:
            audit.log_event(
                event="ledger_legacy_call",
                summary=capability, status=0)
        return {"Authorization": f"Bearer {token}"} if token else {}


_manager: HostTokenManager | None = None
_manager_lock = threading.Lock()


def get_manager() -> HostTokenManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = HostTokenManager()
        return _manager
