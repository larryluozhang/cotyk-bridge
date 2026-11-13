"""路径、token、常量。"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

HOME = Path.home()
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CLAUDE_SETTINGS = HOME / ".claude" / "settings.json"
BRIDGE_DIR = Path(os.environ.get("CLAUDE_BRIDGE_DIR",
                                 str(HOME / ".claude-bridge")))
SESSIONS_META_DIR = BRIDGE_DIR / "sessions"
FILES_DIR = BRIDGE_DIR / "files"
TOKEN_FILE = BRIDGE_DIR / "token"

# E1 worktree：WORKTREE_DIR 各主机自配（146 → /mnt/存储/claude-bridge-worktrees）。
# HUB_DIR：cwd 为 bare 仓时的 anchor 克隆；WORKSPACES_DIR：ops.jsonl 管理域
#（不放 worktree 目录内——worktree 本身可能被销毁）；LOCKS_DIR：仓库级 fcntl 锁。
WORKTREE_DIR = Path(os.environ.get("CLAUDE_BRIDGE_WORKTREE_DIR",
                                   str(BRIDGE_DIR / "worktrees")))
HUB_DIR = Path(os.environ.get("CLAUDE_BRIDGE_HUB_DIR",
                              str(BRIDGE_DIR / "git-work")))
WORKSPACES_DIR = Path(os.environ.get("CLAUDE_BRIDGE_WORKSPACES_DIR",
                                     str(BRIDGE_DIR / "workspaces")))
LOCKS_DIR = Path(os.environ.get("CLAUDE_BRIDGE_LOCKS_DIR",
                                str(BRIDGE_DIR / "locks")))

DEFAULT_PORT = int(os.environ.get("CLAUDE_BRIDGE_PORT", "9100"))


def ensure_dirs() -> None:
    SESSIONS_META_DIR.mkdir(parents=True, exist_ok=True)
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
    LOCKS_DIR.mkdir(parents=True, exist_ok=True)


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
