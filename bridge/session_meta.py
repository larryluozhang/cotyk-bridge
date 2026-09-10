"""bridge 侧会话元数据存储：~/.claude-bridge/sessions/{session_id}.json

Claude 的 jsonl 只读不写（undo 除外），title/model/plan_mode/archived 等
bridge 侧状态全部放这里。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .config import SESSIONS_META_DIR, ensure_dirs

_DEFAULTS = {
    "title": "",
    "model": "",
    "plan_mode": False,
    "permission_mode": "manual",  # manual / auto / yolo
    "archived": False,
    "workspace_id": "",
    "cwd": "",
    "created_at": 0.0,
}


def _path(session_id: str) -> Path:
    return SESSIONS_META_DIR / f"{session_id}.json"


def get(session_id: str) -> dict:
    ensure_dirs()
    p = _path(session_id)
    if p.exists():
        try:
            return {**_DEFAULTS, **json.loads(p.read_text())}
        except (json.JSONDecodeError, OSError):
            pass
    return dict(_DEFAULTS)


def update(session_id: str, **fields) -> dict:
    meta = get(session_id)
    for k, v in fields.items():
        if k in _DEFAULTS:
            meta[k] = v
    if not meta["created_at"]:
        meta["created_at"] = time.time()
    _path(session_id).write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    return meta
