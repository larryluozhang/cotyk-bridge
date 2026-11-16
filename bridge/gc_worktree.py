"""E1b worktree 垃圾回收：独立 cron，五道门槛 + 两阶段宽限，不自动删分支。

设计冻结（2026-11-12 两轮 ChatGPT 评审，详见 ROADMAP/mem）：
- 五道门槛全过才进候选：①session 软删除 tombstone ②保留期 30 天 ③长期无活动
  ④全部提交已 push ⑤工作区完全干净（untracked 存在即拒）⑥无 CLI 进程占用
- 两阶段：先标 cleanup_pending，7 天宽限后才真正 remove（防"刚标记就后悔"）
- 自动清理只处理完全干净的工作区 → 无需 diff 备份（无未交付内容可丢）；
  提交在分支上，分支是业务成果，绝不随销毁删除
- 只报告不硬来：判断不了的一律标 reason 等人处理，不静默删除

用法：
    python3 -m bridge.gc_worktree            # dry-run（默认，只报告）
    python3 -m bridge.gc_worktree --apply    # 实际清理
cron（每天一次，避开整点）：
    17 3 * * *  cd ~/kimi-mobile-app/bridge && .venv/bin/python3 -m bridge.gc_worktree --apply >> ~/.claude-bridge/logs/gc.log 2>&1
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from . import session_meta
from .config import SESSIONS_META_DIR, WORKSPACES_DIR, WORKTREE_DIR

RETENTION_DAYS = 30          # 保留期：创建超过 N 天且长期无活动才可回收
ACTIVITY_DAYS = 30           # 无活动阈值（取 transcript/ops/目录 mtime 最晚者）
GRACE_DAYS = 7               # cleanup_pending 宽限期
STALE_STATES = ("ready", "failed", "orphaned", "cleanup_pending")

# GC 豁免（2026-11-17 事故）：交付现场（待合并/待人工）的 worktree 不可回收。
LEDGER_DB = Path(os.environ.get("LEDGER_DB",
                                str(Path.home() / "task-ledger" / "data" / "task-ledger.db")))
OPEN_MR_STATUSES = ("open",)   # 仍待合并的 MR 引用 → 分支是交付现场
ACTIVE_TASK_STATUSES = ("awaiting_merge", "blocked", "reviewing", "changes_requested")


def _ledger_conn() -> sqlite3.Connection | None:
    """ledger 库只读连接；不可用时返回 None（调用方保守拒清）。"""
    if not LEDGER_DB.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{LEDGER_DB}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return None
    return conn


def ledger_exempt(wsid: str, conn: sqlite3.Connection) -> tuple[bool, str]:
    """该 worktree 是否被 ledger 交付现场引用：(豁免?, 原因)。
    ①open MR 引用该 ws 的 attempt ②任务处于待人工/待合并态（非 MR 路径兜底）。"""
    row = conn.execute(
        "SELECT mr.merge_request_id FROM merge_requests mr "
        "JOIN attempts a ON a.attempt_id = mr.attempt_id "
        "WHERE a.workspace_id = ? AND mr.status IN (%s) LIMIT 1"
        % ",".join("?" * len(OPEN_MR_STATUSES)),
        (wsid, *OPEN_MR_STATUSES)).fetchone()
    if row:
        return True, f"open MR {row[0]} 引用该 worktree（交付现场）"
    row = conn.execute(
        "SELECT t.task_id, t.status FROM tasks t "
        "JOIN attempts a ON a.task_id = t.task_id "
        "WHERE a.workspace_id = ? AND t.status IN (%s) LIMIT 1"
        % ",".join("?" * len(ACTIVE_TASK_STATUSES)),
        (wsid, *ACTIVE_TASK_STATUSES)).fetchone()
    if row:
        return True, f"任务 {row[0]} 状态 {row[1]}（待人工，交付现场）"
    return False, ""


def can_gc(wsid: str, conn: sqlite3.Connection | None) -> bool:
    """是否允许 GC 该 ws：ledger 豁免检查（conn None = 不可判断 → 保守拒清）。"""
    if conn is None:
        return False
    try:
        return not ledger_exempt(wsid, conn)[0]
    except sqlite3.Error:
        return False


def _git(args: list[str], cwd: Path, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, timeout=timeout, errors="replace")


def _latest_ts(p: Path) -> float:
    """文件的最新内容时间（mtime 只是代理指标：取目录树内文件 mtime 最大值）。"""
    latest = 0.0
    try:
        for f in p.rglob("*"):
            if f.is_file() and ".git" not in f.parts:
                latest = max(latest, f.stat().st_mtime)
    except OSError:
        pass
    return latest


def _ops_latest_ts(wsid: str) -> float:
    p = WORKSPACES_DIR / wsid / "ops.jsonl"
    latest = 0.0
    if not p.exists():
        return latest
    for line in p.read_text(errors="replace").splitlines():
        try:
            latest = max(latest, json.loads(line).get("ts", 0))
        except json.JSONDecodeError:
            continue  # 容忍尾部截断
    return latest


def _ops_mark(wsid: str, op: str, detail: dict) -> None:
    d = WORKSPACES_DIR / wsid
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "ops.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), "op": op, "ok": True,
                            "detail": detail}, ensure_ascii=False) + "\n")


def _pending_marked_at(wsid: str) -> float | None:
    """cleanup_pending 标记时间（取该 op 最新一条）。"""
    p = WORKSPACES_DIR / wsid / "ops.jsonl"
    if not p.exists():
        return None
    marked = None
    for line in p.read_text(errors="replace").splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("op") == "cleanup_pending":
            marked = d.get("ts")
    return marked


def _transcript_activity() -> dict[str, float]:
    """sid → 转录最后更新时间（CLI 有效活动的代理）。扫描失败时返回空表。"""
    try:
        from . import jsonl_store
        return {s["id"]: s["updated_at"] for s in jsonl_store.list_sessions()}
    except Exception:
        return {}


def _cli_busy(wt: Path) -> bool | None:
    """worktree 目录是否被 CLI 进程占用。lsof 不可用 → None（视为不可判断，保守拒清）。"""
    try:
        r = subprocess.run(["lsof", "-t", "+D", str(wt)], capture_output=True,
                           text=True, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if r.returncode == 1 and not r.stdout.strip():
        return False  # lsof: 无占用
    return bool(r.stdout.strip())


def _all_pushed(wt: Path, branch: str) -> bool | None:
    """HEAD 是否已全部在远端（fetch 后校验；无法判断 → None 保守拒清）。"""
    fr = _git(["fetch", "origin", "--prune"], cwd=wt, timeout=300)
    if fr.returncode != 0:
        return None
    # 远端分支存在且 HEAD 无未推送提交
    rr = _git(["rev-list", "--count", f"origin/{branch}..HEAD"], cwd=wt)
    if rr.returncode == 0:
        return rr.stdout.strip() == "0"
    # 远端无同名分支（如零提交 worktree）：HEAD 被任一远端分支包含即算已交付
    cr = _git(["branch", "-r", "--contains", "HEAD"], cwd=wt)
    if cr.returncode != 0:
        return None  # 不可判断
    return bool(cr.stdout.strip())


def evaluate(sid: str, m: dict, now: float,
             transcript: dict[str, float]) -> tuple[bool, list[str]]:
    """五道门槛逐项检查，返回 (是否候选, 未过原因列表)。cleanup_pending 由调用方处理宽限。"""
    reasons = []
    if not m.get("deleted"):
        reasons.append("session 未删除")
    created = m.get("created_at") or 0
    if now - created < RETENTION_DAYS * 86400:
        reasons.append("保留期未满")
    activity = max(_latest_ts(Path(m["worktree_path"])),
                   _ops_latest_ts(m["ws_id"]),
                   transcript.get(sid, 0))
    if now - activity < ACTIVITY_DAYS * 86400:
        reasons.append("近期有活动")
    pushed = _all_pushed(Path(m["worktree_path"]), m["worktree_branch"]) \
        if m.get("worktree_path") and Path(m["worktree_path"]).exists() else None
    if pushed is not True:
        reasons.append("未全部推送或不可判断")
    st = _git(["status", "--porcelain"], cwd=Path(m["worktree_path"])) \
        if m.get("worktree_path") and Path(m["worktree_path"]).exists() else None
    if st is None or st.returncode != 0 or st.stdout.strip():
        reasons.append("工作区不干净")
    busy = _cli_busy(Path(m["worktree_path"])) \
        if m.get("worktree_path") and Path(m["worktree_path"]).exists() else None
    if busy is not False:
        reasons.append("CLI 进程占用或不可判断")
    return not reasons, reasons


def run(apply: bool) -> int:
    now = time.time()
    transcript = _transcript_activity()
    ledger = _ledger_conn()
    if ledger is None:
        print(f"[豁免检查] ledger 库不可用（{LEDGER_DB}），无法核实交付现场 → 本轮只跳过不回收")
    candidates, skipped, removed, errors = [], [], [], []
    for f in sorted(SESSIONS_META_DIR.glob("*.json")):
        sid = f.stem
        m = session_meta.get(sid)
        st = m.get("worktree_state") or ""
        if st not in STALE_STATES or not m.get("ws_id") or not m.get("worktree_path"):
            continue
        wt = Path(m["worktree_path"])
        if not wt.exists():
            # 目录已不在：meta 标 ready 类状态属于异常，报出但不自动删 meta
            skipped.append((sid, "目录不存在（待人工核对分支后清理 meta）"))
            continue
        ok, reasons = evaluate(sid, m, now, transcript)
        if not ok:
            skipped.append((sid, "; ".join(reasons)))
            continue
        # 硬豁免：分支仍被交付现场（open MR / 待人工任务）引用 → 一律跳过
        if not can_gc(m["ws_id"], ledger):
            why = ledger_exempt(m["ws_id"], ledger)[1] if ledger \
                else "ledger 不可判断，保守拒清"
            skipped.append((sid, f"豁免：{why}"))
            continue
        # 两阶段宽限
        marked = _pending_marked_at(m["ws_id"])
        if st != "cleanup_pending":
            candidates.append((sid, "标记 cleanup_pending，宽限 %d 天" % GRACE_DAYS))
            if apply:
                session_meta.update(sid, worktree_state="cleanup_pending")
                _ops_mark(m["ws_id"], "cleanup_pending", {"gate": "all_passed"})
        elif marked and now - marked < GRACE_DAYS * 86400:
            candidates.append((sid, "宽限期中（%s）" % time.strftime(
                "%Y-%m-%d", time.localtime(marked))))
        else:
            # 真正回收：只拆 worktree，分支保留（业务成果）
            if not apply:
                candidates.append((sid, "宽限已过，可回收（dry-run 未执行）"))
                continue
            anchor = None
            ar = _git(["rev-parse", "--git-common-dir"], cwd=wt)
            if ar.returncode == 0:
                common = Path(ar.stdout.strip())
                anchor = (wt / common).resolve() if not common.is_absolute() else common
                anchor = anchor.parent if anchor.name == ".git" else anchor
            rr = _git(["worktree", "remove", "--force", str(wt)], cwd=anchor or wt)
            if rr.returncode == 0:
                session_meta.update(sid, worktree_state="removed")
                _ops_mark(m["ws_id"], "gc.removed", {"branch_kept": m["worktree_branch"]})
                removed.append((sid, m["worktree_branch"]))
            else:
                errors.append((sid, rr.stderr.strip()[:200]))

    print(f"== worktree GC（{'apply' if apply else 'dry-run'}）{time.strftime('%F %T')} ==")
    print(f"回收: {len(removed)}  待宽限: {len(candidates)}  跳过: {len(skipped)}  失败: {len(errors)}")
    for sid, why in candidates:
        print(f"  [宽限] {sid[:8]} {why}")
    for sid, why in skipped:
        print(f"  [跳过] {sid[:8]} {why}")
    for sid, err in errors:
        print(f"  [失败] {sid[:8]} {err}")
    for sid, br in removed:
        print(f"  [已回收] {sid[:8]} 分支保留: {br}")
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="worktree 垃圾回收（五道门槛+两阶段宽限）")
    ap.add_argument("--apply", action="store_true", help="实际清理（默认 dry-run）")
    args = ap.parse_args()
    return run(apply=args.apply)


if __name__ == "__main__":
    sys.exit(main())
