"""append-only 审计日志：bridge/data/audit.jsonl。

每次写操作（含被 403 拒绝的写请求）落一行 JSON：时间（北京时间 epoch 秒）、
actor、角色、端点、摘要、状态码。只追加不修改；查询走 /api/v1/audit。
"""
from __future__ import annotations

import json
import threading
import time

from .config import AUDIT_FILE, ensure_dirs

_lock = threading.Lock()


def log_event(event: str, *, actor: str = "", role: str = "",
              endpoint: str = "", summary: str = "", status: int = 0,
              user: str = "", **extra) -> dict:
    entry = {
        "ts": time.time(),
        "event": event,
        "actor": actor,
        "role": role,
        "endpoint": endpoint,
        "summary": summary[:500],
        "status": status,
        # REALM-P2 身份层预留：无 user 概念时写 owner-implicit（团队版/SSO 启用后填实）
        "user": user or "owner-implicit",
    }
    entry.update(extra)
    ensure_dirs()
    line = json.dumps(entry, ensure_ascii=False)
    with _lock:
        with AUDIT_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    return entry


def recent(n: int = 50) -> list[dict]:
    """最近 n 条（时间倒序）。损坏行跳过。"""
    if not AUDIT_FILE.exists():
        return []
    out: list[dict] = []
    with AUDIT_FILE.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return list(reversed(out[-n:]))
