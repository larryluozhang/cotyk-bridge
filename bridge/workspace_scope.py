"""工作区归属判定：哪些 cwd 不该作为独立工作区出现在 /workspaces 列表。

背景（2026-12-27 实测）：`GET /api/v1/workspaces` 把会话 cwd 直接聚合成工作区。
调度器派生的机器会话本应折算进「🤖 调度任务」虚拟工作区，判据是会话 meta 的
`owner_agent_id`。但 meta 按桥目录分区（`CLAUDE_BRIDGE_DIR`），跨桥的会话在
本桥查不到 meta，于是逐个任务 worktree（`<WORKTREE_DIR>/<32 位 wsid>`）都被
当成独立工作区，app 工作区下拉框里堆出几十个十六进制名字。

本模块只按路径形状判定，与后端/provider 无关：
- 落在 `WORKTREE_DIR` 之下（本桥配置的任务 worktree 根）；
- 路径任一段是 32 位十六进制（桥的 wsid 格式；同机其他桥目录的 worktree 根
  互不可见，靠形状认定才不漏，worktree 已被回收的遗留路径同样命中）。

命中者由调用方折算进调度虚拟工作区，不再单独成条。
"""
from __future__ import annotations

import re
from pathlib import Path

from .config import WORKTREE_DIR

_WSID_RE = re.compile(r"^[0-9a-f]{32}$")


def is_wsid(name: str) -> bool:
    return bool(_WSID_RE.match(name or ""))


def is_task_worktree(cwd: str, worktree_dir: Path | None = None) -> bool:
    """cwd 是否任务级 worktree（桥 worktree 根之下，或路径含 wsid 段）。"""
    if not cwd:
        return False
    try:
        p = Path(cwd)
    except (TypeError, ValueError):
        return False
    try:
        p.relative_to(Path(worktree_dir or WORKTREE_DIR))
        return True
    except ValueError:
        pass
    return any(is_wsid(part) for part in p.parts)
