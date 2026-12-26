"""bridge 侧会话元数据存储：~/.claude-bridge/sessions/{session_id}.json

Claude 的 jsonl 只读不写（undo 除外），title/model/plan_mode/archived 等
bridge 侧状态全部放这里。
"""
from __future__ import annotations

import json
import os
import fcntl
import threading
import time
from contextlib import contextmanager
from typing import Iterator
from pathlib import Path

from .config import SESSIONS_META_DIR, ensure_dirs, load_bridge_id

_DEFAULTS = {
    "title": "",
    # 标题锁定（2026-11-27 标题首锁）：false=自动路径可播种/更新；
    # true=用户显式命名（PATCH /sessions/{id}/title 置位），任何自动
    # 路径不得覆盖——kimi CLI 会周期性重写 native 标题（state.json
    # custom_title），桥列表以 meta 为准不跟随（owner 主控对话被改名实证）
    "title_pinned": False,
    "model": "",
    "plan_mode": False,
    "permission_mode": "manual",  # manual / auto / yolo
    # 显式设置标记（2026-11-28 模式回退根治）：false=从未在 app 设置过——
    # GET profile 回 ""（app 显示"随服务端"）、native 代理不代发模式
    # （原生会话保持 CLI 侧所设）；true=用户显式设置，各路径以其为准。
    # 此前默认 manual 被当作真实选择随每条 prompt 强灌原生，CLI 设的
    # 放权模式每条消息被打回"始终询问"（owner 实证）。
    "permission_mode_set": False,
    "archived": False,
    "deleted": False,  # 软删除标志（bridge-only；旧 JSON 文件无此键时 get() 缺省回填 false）
    "deleted_at": 0.0,  # 软删除时刻 epoch；旧数据缺省 0（jsonl 有新活动时自动恢复的判据）
    "workspace_id": "",  # app 侧工作区分组（jsonl 派生），勿与 ws_id 混淆
    "cwd": "",
    "created_at": 0.0,
    # --- E1 worktree（设计冻结 2026-11-12，见 ROADMAP E1 / memos）---
    # ws_id：worktree 工作区稳定身份，独立于 session_id（未来 Task Ledger 关联键）；
    # task_id / parent_ws_id / owner_agent_id 为 ledger 预留，现留空。
    "ws_id": "",
    "worktree_path": "",
    "worktree_branch": "",
    "worktree_base": "",      # 创建时固化的 base SHA（不可变）
    "worktree_state": "",     # creating/ready/failed/removing/removed/orphaned
    "task_id": "",
    "parent_ws_id": "",
    "host_id": "",
    "owner_agent_id": "",
    # E2.2 调度器派单归属：client 生成的幂等键，调度器重启后按它找回会话
    # （关闭"bridge 已建会话但 ledger 未记录"窗口的对账依据）
    "dispatch_id": "",
    # 后端归属（claude/codex/kimi 共享 meta 池，调度器重派校验用）。
    # 必须在 _DEFAULTS 声明：update() 按 _DEFAULTS 过滤字段，缺此键导致
    # 所有 update(backend=...) 被静默丢弃 → 会话永不带归属 → 重派永不复用
    # 会话（2026-11-18 FED-0 十连新会话根因）
    "backend": "",
    # P0：建会话时自动记录所在桥（联邦方案 Bridge 决定执行边界的关联键）
    "bridge_id": "",
    # 会话来源（同店双视图去重：app 可按此字段合并/过滤桥 spawn 会话）。
    # bridge_owned=1 表示本会话由 cotyk-bridge 创建并拥有（SDK 布局）；
    # bridge_native=1 表示由桥经原生服务（:58627）创建、元数据留在桥侧
    # （对外 origin 统一输出 "native"，路由一律走原生代理，绝不进 SDK）。
    "origin": "",
    # bridge_native 会话在原生服务侧的 workspace_id（wd_* 格式，与桥 sha1
    # workspace_id 不同；原生返回什么存什么，便于对账）
    "native_id": "",
    "native_workspace_id": "",
    # 会话级运行方式真源（2026-11-29 session-runtime-state-01）：每次
    # POST /sessions/{id}/prompts 被受理时记录本次实际生效值，GET 列表/详情
    # 下发给所有客户端——此前权限模式/模型只是各端本地 Prefs 档案偏好、
    # 发送时随 prompt 携带，谁发谁覆盖，多端显示各说各话。
    # last_permission_mode：空串=未知（native 存量会话从未经桥受理 prompt，
    # 不做臆测回填，客户端自行回落）。
    "last_permission_mode": "",
    # last_model：空串=未知（同上；body 未带 model 时如实记空=服务端默认）。
    "last_model": "",
    "driver": "",
    "driver_version": "",
}


class DriverConflictError(Exception):
    def __init__(self, existing: str, requested: str):
        self.existing = existing
        self.requested = requested
        super().__init__(
            f"session driver mismatch: bound to {existing}, requested {requested}"
        )


_driver_locks_guard = threading.Lock()
_driver_locks: dict[str, threading.Lock] = {}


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


def exists(session_id: str) -> bool:
    """bridge 侧是否已有该会话的元数据文件（:delete/:restore 校验会话存在性用）"""
    ensure_dirs()
    return _path(session_id).exists()


@contextmanager
def _driver_file_lock(session_id: str) -> Iterator[None]:
    """Serialize driver binding across threads and local bridge processes."""
    with _driver_locks_guard:
        process_lock = _driver_locks.setdefault(session_id, threading.Lock())
    lock_path = SESSIONS_META_DIR / f"{session_id}.json.lock"
    lock_path.touch(mode=0o600, exist_ok=True)
    try:
        lock_file = lock_path.open("a+")
    except FileNotFoundError:
        ensure_dirs()
        lock_path.touch(mode=0o600, exist_ok=True)
        lock_file = lock_path.open("a+")
    with process_lock:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()


def list_all() -> list[dict]:
    """全量列出会话 meta（kimi 后端会话列表的事实来源：ACP 会话不落 claude jsonl）。

    每项附加 session_id（文件名）与 _mtime（文件 mtime）；JSON 损坏/读失败跳过。
    kimi 列表的 updated_at 取 _mtime 优先、created_at 兜底：meta 无 updated 字段，
    mtime 随归档/删除等 meta 更新而前进，比 created_at 更接近"最近变化"。
    """
    ensure_dirs()
    out = []
    for f in SESSIONS_META_DIR.glob("*.json"):
        try:
            d = json.loads(f.read_text())
            mtime = f.stat().st_mtime
        except (json.JSONDecodeError, OSError):
            continue
        out.append({**_DEFAULTS, **d, "session_id": f.stem, "_mtime": mtime})
    return out


def update(session_id: str, **fields) -> dict:
    requested_driver = fields.pop("driver", "")
    if requested_driver:
        driver_version = fields.get("driver_version") or ""
        bind_driver(session_id, requested_driver, driver_version)
        if not fields:
            return get(session_id)
    meta = get(session_id)
    for k, v in fields.items():
        if k in _DEFAULTS:
            meta[k] = v
    if not meta["created_at"]:
        meta["created_at"] = time.time()
        meta["bridge_id"] = load_bridge_id()
    # 原子写（tmp + os.replace）：进程崩溃不留下半截 JSON（E1 恢复对账依赖完整 meta）
    tmp = _path(session_id).with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    os.replace(tmp, _path(session_id))
    return meta


def bind_driver(session_id: str, driver: str, driver_version: str = "") -> dict:
    """First-write-freeze the session's driver ownership."""
    driver = str(driver)
    if not driver:
        raise ValueError("driver must not be empty")
    ensure_dirs()
    with _driver_file_lock(session_id):
        meta = get(session_id)
        existing = str(meta.get("driver", ""))
        if existing:
            if existing != driver:
                raise DriverConflictError(existing, driver)
            return meta
        meta["driver"] = driver
        if driver_version:
            meta["driver_version"] = driver_version
        tmp = _path(session_id).with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
        os.replace(tmp, _path(session_id))
        return get(session_id)


def seed_native_title(session_id: str, native_title: str) -> dict:
    """native 会话首次进桥列表时把当时的 native 标题播种进 meta。

    只播种一次：meta 已有标题（含播种过的、用户显式命名的）或
    title_pinned=True 时不动——此后 CLI 侧改名桥不跟随。
    """
    meta = get(session_id)
    if meta["title_pinned"] or meta["title"] or not native_title:
        return meta
    return update(session_id, title=native_title)


def rename(session_id: str, title: str) -> dict:
    """用户显式重命名（PATCH /sessions/{id}/title）。

    非空 title → 写入并置 title_pinned=True（最高优先级，任何自动路径
    不得覆盖）；空 title → 清除标题并解除锁定（回落自动：下次列表
    重新播种 native 当前标题，或走自动命名）。
    """
    title = title.strip()
    if title:
        return update(session_id, title=title, title_pinned=True)
    return update(session_id, title="", title_pinned=False)
