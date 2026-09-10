"""路径、token、常量。"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

HOME = Path.home()
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CLAUDE_SETTINGS = HOME / ".claude" / "settings.json"
BRIDGE_DIR = HOME / ".claude-bridge"
SESSIONS_META_DIR = BRIDGE_DIR / "sessions"
FILES_DIR = BRIDGE_DIR / "files"
TOKEN_FILE = BRIDGE_DIR / "token"

DEFAULT_PORT = int(os.environ.get("CLAUDE_BRIDGE_PORT", "9100"))


def ensure_dirs() -> None:
    SESSIONS_META_DIR.mkdir(parents=True, exist_ok=True)
    FILES_DIR.mkdir(parents=True, exist_ok=True)


def load_token() -> str:
    """首启生成 token，600 权限；之后复用。"""
    ensure_dirs()
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()
    token = secrets.token_urlsafe(24)
    TOKEN_FILE.write_text(token)
    os.chmod(TOKEN_FILE, 0o600)
    return token


def envelope(data: object = None, code: int = 0, msg: str = "") -> dict:
    """kimi web 响应信封：app 端 checkAuth 要求 code==0。"""
    return {"code": code, "msg": msg, "data": data if data is not None else {}}
