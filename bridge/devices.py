"""联邦 P1 设备配对与设备表：Ed25519 桥身份 + 一次性 pairing + 设备 token。

设计（联邦方案修正版）：
- 每设备独立 Ed25519 密钥对（app 侧生成，桥只存公钥），不共享长期秘密；
- 一次性配对：128-bit secret，5 分钟有效，消费即删（防重放）；
- 设备 token：256-bit CSPRNG，devices.json 只存 sha256；
- 桥自身 Ed25519 密钥对首启生成并持久化，公钥指纹钉进 qr_payload，
  app 首配对即钉住（TOFU）。
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import secrets
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .config import BRIDGE_DIR, DATA_DIR, ensure_dirs, load_bridge_id

DEVICES_FILE = DATA_DIR / "devices.json"
BRIDGE_KEY_FILE = BRIDGE_DIR / "bridge_ed25519.json"

PAIRING_TTL_SECONDS = 300  # 5 分钟

_ROLES = {"owner", "operator", "viewer"}
_LOCK = threading.Lock()

# 内存态一次性 pairing：{pairing_id: {"secret_hash", "expires_at"}}（消费/过期即删）
_pairings: dict[str, dict] = {}


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime(ts))


def load_devices() -> list[dict]:
    if not DEVICES_FILE.exists():
        return []
    try:
        return json.loads(DEVICES_FILE.read_text())
    except Exception:
        return []


def save_devices(devices: list[dict]) -> None:
    _atomic_write_json(DEVICES_FILE, devices)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def find_device_by_token(token: str) -> dict | None:
    th = token_hash(token)
    for dev in load_devices():
        if dev.get("token_hash") == th:
            return dev
    return None


def find_device(device_id: str) -> dict | None:
    for dev in load_devices():
        if dev.get("device_id") == device_id:
            return dev
    return None


def create_pairing(intended_role: str = "viewer",
                   intended_hosts: list[str] | None = None,
                   granted_by: str = "") -> dict:
    """生成一次性配对：128-bit secret + 5 分钟过期，返回 qr_payload 所需字段。

    REALM-P2：intended_role / intended_hosts 在 start（Owner 鉴权）时锁定进
    配对记录，complete 强制使用——完成方不得自由声明角色。
    """
    intended_role = (intended_role or "viewer").lower()
    if intended_role not in _ROLES:
        raise ValueError(f"invalid role: {intended_role}")
    secret = secrets.token_urlsafe(16)  # 16 字节 = 128-bit
    pairing_id = uuid.uuid4().hex
    with _LOCK:
        _purge_expired_pairings()
        _pairings[pairing_id] = {
            "secret_hash": token_hash(secret),
            "expires_at": _now() + PAIRING_TTL_SECONDS,
            "intended_role": intended_role,
            "intended_hosts": [h for h in (intended_hosts or []) if h],
            "granted_by": granted_by,
        }
    pub_b64, fingerprint = bridge_pubkey_fingerprint()
    return {
        "pairing_id": pairing_id,
        "secret": secret,
        "intended_role": intended_role,
        "intended_hosts": _pairings[pairing_id]["intended_hosts"],
        "bridge_pubkey": pub_b64,
        "bridge_pubkey_fingerprint": fingerprint,
        "expires_in": PAIRING_TTL_SECONDS,
    }


def _purge_expired_pairings() -> None:
    now = _now()
    for pid in [p for p, v in _pairings.items() if v["expires_at"] <= now]:
        del _pairings[pid]


def consume_pairing(pairing_id: str, secret: str) -> dict | None:
    """校验并单次消费 secret：成功返回配对意图（intended_role/intended_hosts/
    granted_by），失败返回 None。消费即删，防重放。"""
    with _LOCK:
        _purge_expired_pairings()
        entry = _pairings.get(pairing_id)
        if entry is None:
            return None
        del _pairings[pairing_id]  # 无论 secret 对错都删除——单次尝试
        if not secrets.compare_digest(entry["secret_hash"], token_hash(secret)):
            return None
        return {
            "intended_role": entry["intended_role"],
            "intended_hosts": entry["intended_hosts"],
            "granted_by": entry["granted_by"],
        }


def register_device(device_name: str, device_pubkey: str,
                    role: str | None = None,
                    allowed_hosts: list[str] | None = None,
                    granted_by: str = "", user_id: str = "") -> tuple[dict, str]:
    """录入设备并签发专属 token（只存哈希）。首台设备强制 Owner。

    REALM-P2：role 只能来自配对意图（complete 请求体的 role 不被采信）；
    allowed_hosts 为 "host:backend" 清单（空 = 按角色默认）；granted_by 记
    批准配对的 Owner 设备 id；user_id 为身份层预留（团队版启用后填）。
    """
    devices = load_devices()
    first = not devices
    role = (role or "viewer").lower()
    if role not in _ROLES:
        raise ValueError(f"invalid role: {role}")
    if first:
        role = "owner"
    token = secrets.token_urlsafe(32)  # 32 字节 = 256-bit
    now = _now()
    dev = {
        "device_id": uuid.uuid4().hex,
        "public_key": device_pubkey,
        "name": device_name,
        "role": role,
        "status": "active",
        "created_at": _iso(now),
        "last_seen_at": _iso(now),
        "revoked_at": None,
        "token_hash": token_hash(token),
        "allowed_hosts": [h for h in (allowed_hosts or []) if h],
        "granted_by": granted_by,
        "user_id": user_id,
    }
    devices.append(dev)
    save_devices(devices)
    return dev, token


def this_host_backend() -> str:
    """本桥的 "host:backend" 标识（主机授权矩阵键，如 "mac:kimi"）。"""
    from . import backend
    return f"{socket.gethostname().lower()}:{backend.BACKEND}"


def visible_hosts(dev: dict) -> list[str]:
    """该设备可见主机清单：显式 allowed_hosts 优先；空 = 按角色默认
    （本桥放行，写权限仍由三角色 ACL 管住）。"""
    allowed = dev.get("allowed_hosts") or []
    if allowed:
        return allowed
    return [this_host_backend()]


def host_allowed_for_device(dev: dict, host_backend: str) -> bool:
    """设备 token 访问 host:backend 的授权判定：显式清单外一律拒绝。"""
    allowed = dev.get("allowed_hosts") or []
    if not allowed:
        return True  # 空 = 按角色默认（角色 ACL 照常生效）
    return host_backend in allowed


def revoke_device(device_id: str) -> dict | None:
    """吊销即时生效：status=revoked，之后该设备 token 一律 401。"""
    devices = load_devices()
    for dev in devices:
        if dev.get("device_id") == device_id and dev.get("status") == "active":
            dev["status"] = "revoked"
            dev["revoked_at"] = _iso(_now())
            save_devices(devices)
            return dev
    return None


def touch_device(device_id: str) -> None:
    """更新 last_seen_at（60s 节流，避免每请求落盘）。"""
    devices = load_devices()
    for dev in devices:
        if dev.get("device_id") == device_id:
            if dev.get("last_seen_at") and _now() - _parse_iso(dev["last_seen_at"]) < 60:
                return
            dev["last_seen_at"] = _iso(_now())
            save_devices(devices)
            return


def _parse_iso(s: str) -> float:
    try:
        from datetime import datetime
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def _load_bridge_keypair() -> tuple[bytes, bytes]:
    """桥 Ed25519 密钥对（TOFU 钉住用）：首启生成，0600 持久化。"""
    ensure_dirs()
    import base64
    if BRIDGE_KEY_FILE.exists():
        data = json.loads(BRIDGE_KEY_FILE.read_text())
        return (base64.b64decode(data["public_key"]),
                base64.b64decode(data["secret_key"]))
    from nacl.signing import SigningKey
    sk = SigningKey.generate()
    pub = bytes(sk.verify_key)
    seed = bytes(sk)
    _atomic_write_json(BRIDGE_KEY_FILE, {
        "public_key": base64.b64encode(pub).decode(),
        "secret_key": base64.b64encode(seed).decode(),
    })
    return pub, seed


def bridge_pubkey_fingerprint() -> tuple[str, str]:
    """返回 (公钥 b64, 指纹)。指纹格式：sha256:<64hex>（公钥 32 字节的 SHA-256）。"""
    pub, _ = _load_bridge_keypair()
    import base64
    fp = "sha256:" + hashlib.sha256(pub).hexdigest()
    return base64.b64encode(pub).decode(), fp


def build_qr_payload(bridge_url: str, secret: str, pairing_id: str = "") -> str:
    """qr_payload：桥 URL / bridge_id / pairing_id / 一次性 secret / 桥公钥指纹。"""
    _, fingerprint = bridge_pubkey_fingerprint()
    return json.dumps({
        "v": 1,
        "bridge_url": bridge_url,
        "bridge_id": load_bridge_id(),
        "pairing_id": pairing_id,
        "secret": secret,
        "bridge_pubkey_fingerprint": fingerprint,
    }, ensure_ascii=False, separators=(",", ":"))
