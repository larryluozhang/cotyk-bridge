"""native 会话活跃锁探针（kimi-bridge-unify 段二，2026-11-25）。

背景：9102 列表端出 native 会话后，app 点开即 POST prompts；若该会话
正被 native kimi 进程（:58627，kimi code 自带 HTTP API）持有，SDK
Session.resume 会造出与 native 并行的"空壳"上下文（实测：消息落进
空壳、前文不可见）。resume 前必须先探活。

探针方案（依据，2026-11-25 实测）：
kimi code 的会话级锁落在 ~/.kimi-code/locks/sessions/<session_id>.lock，
内容为 JSON：{"pid": <持锁进程 pid>, "clientIdentity": "kimi_code_cli",
"hostname": ..., "startedAt": ...}。判定规则：
1. 锁文件不存在 → 未占用；
2. 锁文件存在且 pid 存活（os.kill(pid, 0) 不抛 ProcessLookupError）
   → 活跃占用；
3. 锁文件存在但 pid 已死 → 陈旧锁（kimi 异常退出残留），视为未占用
   （实测：13 个锁文件里 12 个 pid 已死，均属此类）。

注意与桥级锁区分：~/.kimi-bridge/locks/（config.LOCKS_DIR）是桥的仓库级
fcntl 锁，与本探针无关；本探针只读 ~/.kimi-code/locks/sessions/。
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def _locks_root() -> Path:
    """延迟解析：测试可 monkeypatch。"""
    return Path.home() / ".kimi-code" / "locks" / "sessions"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # 无权限 kill 说明进程存在（属其他用户）；本机场景视为存活
        return True
    except OSError:
        return False
    return True


def native_holder(session_id: str) -> dict | None:
    """返回持锁信息 dict（含 pid/clientIdentity）；未占用返回 None。

    session_id 兼容带不带 "session_" 前缀两种形态（锁文件名与
    ~/.kimi-code/sessions 目录名一致，带 session_/ses_ 前缀）。
    """
    sid = session_id if session_id.startswith(("session_", "ses_")) \
        else f"session_{session_id}"
    for name in ({sid, f"session_{session_id.removeprefix('session_')}",
                  f"ses_{session_id.removeprefix('ses_')}"}):
        lock = _locks_root() / f"{name}.lock"
        try:
            raw = lock.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            info = json.loads(raw)
        except json.JSONDecodeError:
            # 锁文件损坏：保守视为占用（宁可误拒，不造空壳）
            return {"pid": 0, "clientIdentity": "unknown",
                    "reason": "lock file unreadable"}
        pid = int(info.get("pid") or 0)
        if _pid_alive(pid):
            return info
        # 陈旧锁：持锁进程已死，视为未占用
    return None


def is_native_active(session_id: str) -> bool:
    return native_holder(session_id) is not None
