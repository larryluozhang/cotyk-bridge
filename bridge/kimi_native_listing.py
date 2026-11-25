"""~/.kimi-code 会话档案扫描（kimi SDK 后端列表第二来源，同店双视图）。

背景（2026-11-24 同店架构实测）：kimi-agent-sdk 会话与 native kimi-code
落在同一档案库 ~/.kimi-code/sessions/wd_*/{session_,ses_}*/，桥自建会话
在 bridge session_meta 有记录，native 存量没有——此前 GET /api/v1/sessions
只出 meta 里的桥自建会话，native 不现身，app 档案看不到它们。

本模块以只读方式扫描 ~/.kimi-code 会话目录（state.json + wire.jsonl
存在性过滤），供 api_sessions 与 bridge_meta 求并集：native 会话
origin=native，桥自建 origin=bridge。目录规模数十级，5s TTL 缓存即可，
不做递归深扫（glob 深度固定 3 层）。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger("uvicorn")

_TTL = 5.0  # 秒；目录数十级，扫描开销可忽略，但列表高频调用不必每次 stat
_cache: tuple[float, list[dict]] = (0.0, [])


def _root() -> Path:
    """延迟解析：测试可 monkeypatch Path.home / 本函数。"""
    return Path.home() / ".kimi-code" / "sessions"


def _read_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (json.JSONDecodeError, OSError):
        return {}


def scan(ttl: float = _TTL) -> list[dict]:
    """扫描 ~/.kimi-code/sessions/wd_*/session_*/ 与 ses_*/，返回会话摘要列表。

    每项：{id, title, cwd, archived, created_at, updated_at, last_prompt,
           dir_mtime}（updated_at 取 state.json updatedAt 毫秒 epoch，缺省
    回落目录 mtime）。wire.jsonl 或 state.json 缺失的目录跳过（残骸/半成品）。
    TTL 内重复调用直接回缓存（浅拷贝，调用方不得改元素）。
    """
    global _cache
    now = time.time()
    if now - _cache[0] < ttl and _cache[1]:
        return list(_cache[1])
    out: list[dict] = []
    root = _root()
    try:
        wd_dirs = [d for d in root.iterdir() if d.is_dir() and d.name.startswith("wd_")]
    except OSError:
        wd_dirs = []
    for wd in wd_dirs:
        try:
            sess_dirs = [d for d in wd.iterdir()
                         if d.is_dir() and (d.name.startswith("session_")
                                            or d.name.startswith("ses_"))]
        except OSError:
            continue
        for sd in sess_dirs:
            state_path = sd / "state.json"
            wire_path = sd / "agents" / "main" / "wire.jsonl"
            if not state_path.is_file() or not wire_path.is_file():
                continue  # 存在性过滤：残骸目录不进列表
            st = _read_state(state_path)
            if not st:
                continue
            try:
                dir_mtime = sd.stat().st_mtime
            except OSError:
                dir_mtime = 0.0
            # HOTFIX 2026-11-25：updated_at 取三者最新——state.json 的
            # updatedAt 字段在活跃会话里会滞后（实测差 24h，正在运行的
            # 对话沉底找不到）；活跃真相 = max(字段, 目录 mtime, wire mtime)
            try:
                wire_mtime = wire_path.stat().st_mtime
            except OSError:
                wire_mtime = 0.0
            updated_ms = st.get("updatedAt") or 0
            created_ms = st.get("createdAt") or 0
            updated_at = max(updated_ms / 1000.0, dir_mtime, wire_mtime)
            out.append({
                "id": st.get("id") or sd.name,
                "title": st.get("title") or "",
                "cwd": st.get("cwd") or "",
                "archived": bool(st.get("archived")),
                "last_prompt": (st.get("lastPrompt") or "")[:200],
                "created_at": created_ms / 1000.0 if created_ms else 0.0,
                "updated_at": updated_at,
                "dir_mtime": dir_mtime,
            })
    out.sort(key=lambda x: x["updated_at"], reverse=True)
    _cache = (now, out)
    return list(out)


def invalidate() -> None:
    """测试/调试用：清缓存。"""
    global _cache
    _cache = (0.0, [])
