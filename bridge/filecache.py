"""图片文件缓存：POST /files 落盘换 file_id；GET /files/{id} 回二进制。

id = sha256(bytes)[:16]；mime 存同名 .meta sidecar。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .config import FILES_DIR, ensure_dirs


def save(data: bytes, mime: str = "application/octet-stream") -> str:
    ensure_dirs()
    fid = hashlib.sha256(data).hexdigest()[:16]
    p = FILES_DIR / fid
    if not p.exists():
        p.write_bytes(data)
        (FILES_DIR / f"{fid}.meta").write_text(json.dumps({"mime": mime}))
    return fid


def load(file_id: str) -> tuple[bytes, str]:
    p = FILES_DIR / file_id
    if not p.is_file():
        raise FileNotFoundError(file_id)
    mime = "application/octet-stream"
    mp = FILES_DIR / f"{file_id}.meta"
    if mp.exists():
        try:
            mime = json.loads(mp.read_text()).get("mime", mime)
        except (json.JSONDecodeError, OSError):
            pass
    return p.read_bytes(), mime


def load_or_store_base64(source: dict) -> str:
    """claude jsonl 里的 base64 image 块 → 落缓存换 file_id（幂等）。"""
    import base64
    data = base64.b64decode(source.get("data", ""))
    return save(data, source.get("media_type", "image/png"))
