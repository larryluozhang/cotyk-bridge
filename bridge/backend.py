"""后端分发：BRIDGE_BACKEND=claude（默认）| codex。

api_* 只调本模块；claude 走 jsonl_store+registry（自管进程），
codex 走 codex_backend（app-server JSON-RPC）。
"""
from __future__ import annotations

import os

BACKEND = os.environ.get("BRIDGE_BACKEND", "claude")

if BACKEND == "codex":
    from . import codex_backend as _b
else:
    _b = None  # claude 路径直接在 api 层用 jsonl_store/registry


def is_codex() -> bool:
    return BACKEND == "codex"


def registry():
    """返回有 get/busy/sessions 的注册表对象。"""
    if is_codex():
        return _b.registry
    from .registry import registry as r
    return r


# ---- 以下为 codex-only 的 async 接口（api 层按 is_codex 分支调用） ----
async def list_sessions(page_size: int = 50, include_archive: bool = False,
                        archived_only: bool = False, deleted_only: bool = False):
    return await _b.list_sessions(page_size, include_archive, archived_only, deleted_only)

async def create_session(cwd: str, workspace_id: str):
    return await _b.create_session(cwd, workspace_id)

async def read_messages(tid: str, page_size: int, before_id: str | None):
    return await _b.read_messages(tid, page_size, before_id)

async def session_usage(tid: str):
    return await _b.session_usage(tid)

async def list_models():
    return await _b.list_models()

async def list_workspaces():
    return await _b.list_workspaces()

async def undo(tid: str, count: int):
    return await _b.undo(tid, count)

async def fork(tid: str):
    return await _b.fork(tid)

async def compact(tid: str):
    return await _b.compact(tid)

async def archive(tid: str):
    if is_codex():
        await _b.archive(tid)

async def ensure_started():
    if is_codex():
        await _b.ensure_rpc()
