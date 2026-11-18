"""联邦 P3 团队共享：bridge/data/grants.json（原子写）+ 设备授权解析。

Grant 模型（联邦方案定案）：小团队 Realm+Member+Device+Bridge+Capability ACL，
不建网络控制平面——grants 必须在桥本地强制执行（不能只靠 app 藏按钮）。

条目字段：
- member_id   成员身份（一个人可有多台设备）
- device_id   可选：绑定到具体设备；缺省 = 成员级（对该成员所有设备生效，
              但成员身份本身由该成员任一 device 级 grant 建立）
- bridge_id   后端隔离键（claude/codex/kimi）：grant 只在本后端生效，
              未授权后端一律拒绝（跨 backend 隔离）
- role        owner/operator/viewer（本后端内的三角色）
- capabilities[]  显式能力（config.write / secrets.write / devices.manage /
              session.create），用于 Owner 专属端点的细粒度放行

解析规则（authz 调用）：设备有任一 device 级 grant 即由 grants 全权裁决
（不再回退 devices.json 三角色）；无 grant 的设备回退 P1b 行为，兼容存量。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

from .config import DATA_DIR, ensure_dirs

GRANTS_FILE = DATA_DIR / "grants.json"

_BRIDGES = {"claude", "codex", "kimi"}
_ROLES = {"owner", "operator", "viewer"}
_CAPABILITIES = {"config.write", "secrets.write", "devices.manage", "session.create"}

_LOCK = threading.Lock()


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


def load_grants() -> list[dict]:
    if not GRANTS_FILE.exists():
        return []
    try:
        data = json.loads(GRANTS_FILE.read_text())
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_grants(grants: list[dict]) -> None:
    ensure_dirs()
    _atomic_write_json(GRANTS_FILE, grants)


def validate_grant(entry: dict) -> dict:
    """校验并归一化一条 grant；非法抛 ValueError。"""
    if not isinstance(entry, dict):
        raise ValueError("grant must be an object")
    member_id = (entry.get("member_id") or "").strip()
    if not member_id:
        raise ValueError("member_id is required")
    bridge_id = (entry.get("bridge_id") or "").strip().lower()
    if bridge_id not in _BRIDGES:
        raise ValueError(f"bridge_id must be one of {sorted(_BRIDGES)}")
    role = (entry.get("role") or "viewer").strip().lower()
    if role not in _ROLES:
        raise ValueError(f"role must be one of {sorted(_ROLES)}")
    caps = entry.get("capabilities") or []
    if not isinstance(caps, list):
        raise ValueError("capabilities must be a list")
    caps = [c.strip() for c in caps if isinstance(c, str) and c.strip()]
    unknown = [c for c in caps if c not in _CAPABILITIES]
    if unknown:
        raise ValueError(f"unknown capabilities: {unknown}")
    device_id = (entry.get("device_id") or "").strip() or None
    return {"member_id": member_id, "device_id": device_id,
            "bridge_id": bridge_id, "role": role, "capabilities": caps}


def add_grant(entry: dict) -> dict:
    """新增/替换一条 grant：同 (member_id, device_id, bridge_id) 覆盖旧条目。"""
    grant = validate_grant(entry)
    with _LOCK:
        grants = load_grants()
        key = (grant["member_id"], grant["device_id"], grant["bridge_id"])
        grants = [g for g in grants
                  if (g["member_id"], g.get("device_id"), g["bridge_id"]) != key]
        grants.append(grant)
        save_grants(grants)
    return grant


def delete_grant(member_id: str, bridge_id: str,
                 device_id: str | None = None) -> bool:
    """按 (member_id, bridge_id, device_id?) 删除；返回是否删到。"""
    with _LOCK:
        grants = load_grants()
        key = (member_id, device_id or None, bridge_id)
        kept = [g for g in grants
                if (g["member_id"], g.get("device_id"), g["bridge_id"]) != key]
        if len(kept) == len(grants):
            return False
        save_grants(kept)
    return True


def _rank(role: str) -> int:
    return {"viewer": 0, "operator": 1, "owner": 2}.get(role, -1)


def effective_authz(device_id: str, backend: str) -> dict | None:
    """设备 → 成员 → grants(按后端过滤) → {role, capabilities}。

    返回 None：该设备无 device 级 grant——调用方回退 devices.json 三角色（P1b）。
    返回 {"role": None, "capabilities": []}：设备有 grant 但本后端未授权——
    跨 backend 隔离，一律 403。
    否则返回本后端内的最高角色 + 能力并集（device 级 + 所在成员的成员级）。
    """
    grants = load_grants()
    scoped = [g for g in grants if g.get("device_id") == device_id]
    if not scoped:
        return None
    member_ids = {g["member_id"] for g in scoped}
    pool = scoped + [g for g in grants
                     if not g.get("device_id") and g["member_id"] in member_ids]
    on_backend = [g for g in pool if g["bridge_id"] == backend]
    if not on_backend:
        return {"role": None, "capabilities": []}
    best_role = max((g["role"] for g in on_backend), key=_rank)
    caps: list[str] = []
    for g in on_backend:
        for c in g.get("capabilities", []):
            if c not in caps:
                caps.append(c)
    return {"role": best_role, "capabilities": caps}
