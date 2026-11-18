"""E1 git worktree 闭环（设计冻结 2026-11-12，两轮 ChatGPT 评审；详见 ROADMAP E1 与 memos）。

锚点模型：会话 cwd 所在仓库即 anchor（git 顶层）；cwd 为 bare 仓时自动维护 hub clone
作 anchor——中心 bare 仓保持纯推送端点，所有 worktree/分支元数据操作只碰 anchor。
每会话一个 worktree + 分支 bridge/<wsid>，base SHA 创建时固化不可变。

纪律（评审红线）：
- 普通会话零 Git 依赖；worktree 创建失败必须补偿清理，绝不留"显示成功实际没有"的会话
- ops.jsonl 放 bridge 管理域（不放 worktree 目录内）；JSON 原子写；恢复以 git 真实状态为准
- 销毁默认拒绝：base 后有提交 / 有任何改动 / 有 untracked 均需 force（git worktree
  原生的 dirty 保护拦不住"干净但有新提交"的销毁，必须由本模块判定）
- 仓库级 fcntl 短锁只包 git 元数据操作，不包 agent 整个工作周期
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

from . import runtime_config, session_meta
from .config import (HUB_DIR, LOCKS_DIR, SESSIONS_META_DIR, WORKSPACES_DIR,
                     WORKTREE_DIR)

PATCH_BUDGET = 200 * 1024  # API 响应预算；超了只回 stat+文件清单，patch 按文件另取（不回半截 patch）


class WorktreeError(Exception):
    pass


def _git(args: list[str], cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    """参数数组执行 git，绝不走 shell（防注入）。"""
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          timeout=timeout, errors="replace")


def _git_ok(args: list[str], cwd: Path | None = None, timeout: int = 120) -> str:
    r = _git(args, cwd, timeout)
    if r.returncode != 0:
        raise WorktreeError(f"git {' '.join(args[:2])} 失败: {r.stderr.strip()[:300]}")
    return r.stdout


@contextlib.contextmanager
def _repo_lock(key: str):
    """仓库级短锁：只包 worktree add/remove、branch 增删等 git 元数据操作。"""
    LOCKS_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in key)[:120]
    f = open(LOCKS_DIR / f"{safe}.lock", "w")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        f.close()


def _ops_log(wsid: str, op: str, ok: bool, detail: dict | None = None) -> None:
    """append-only 事件日志（读方容忍尾部截断：跳过坏行，不丢前序事件）。"""
    d = WORKSPACES_DIR / wsid
    d.mkdir(parents=True, exist_ok=True)
    rec = {"ts": time.time(), "seq": uuid.uuid4().hex[:12],
           "op": op, "ok": ok, "detail": detail or {}}
    with open(d / "ops.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _anchor_of_worktree(wt: Path) -> Path | None:
    """从 worktree 反查 anchor（git-common-dir 的宿主仓库；bare 时为 hub）。"""
    r = _git(["rev-parse", "--git-common-dir"], cwd=wt)
    if r.returncode != 0:
        return None
    common = Path(r.stdout.strip())
    # "..." 相对路径时相对 worktree 解析
    if not common.is_absolute():
        common = (wt / common).resolve()
    return common.parent if common.name == ".git" else common


def anchor_for(cwd: str) -> Path:
    """解析 anchor（非 bare 仓路径）。cwd 指向 bare 仓 → 自动 hub clone（幂等，先 fetch）。"""
    if not cwd:
        raise WorktreeError("worktree 模式必须提供 cwd")
    p = Path(cwd).expanduser()
    if not p.exists():
        raise WorktreeError(f"目录不存在: {cwd}")
    r = _git(["rev-parse", "--is-bare-repository"], cwd=p)
    if r.returncode != 0:
        raise WorktreeError(f"不是 git 仓库: {cwd}")
    if r.stdout.strip() != "true":
        return Path(_git_ok(["rev-parse", "--show-toplevel"], cwd=p).strip())
    # bare 仓：中心仓只做推送端点，worktree 元数据挂 hub clone
    name = p.name[:-4] if p.name.endswith(".git") else p.name
    hub = HUB_DIR / name
    with _repo_lock(f"hub-{name}"):
        if (hub / ".git").exists():
            fr = _git(["fetch", "origin", "--prune"], cwd=hub, timeout=300)
            if fr.returncode != 0:
                raise WorktreeError(f"hub fetch 失败: {fr.stderr.strip()[:200]}")
        else:
            HUB_DIR.mkdir(parents=True, exist_ok=True)
            cr = _git(["clone", str(p), str(hub)], timeout=600)
            if cr.returncode != 0:
                raise WorktreeError(f"hub clone 失败: {cr.stderr.strip()[:200]}")
    return hub


# ---------- create ----------

def _resolve_base(anchor: Path, base_ref: str) -> tuple[str, str | None]:
    """以配置的 base_ref 定 worktree 基点（默认 origin/main，防本地分叉/陈旧）。

    fetch origin（60s 超时）失败不阻断——降级用本地现状并记 warning；
    base_ref 不存在时依次回退 origin/HEAD → HEAD。
    返回 (base_sha, warning)；warning 非空由调用方记 ops 日志。
    """
    fr = _git(["fetch", "origin", "--quiet"], cwd=anchor, timeout=60)
    warnings: list[str] = []
    if fr.returncode != 0:
        warnings.append(f"fetch origin 失败，降级用本地现状: {fr.stderr.strip()[:200]}")
    ref = base_ref or "HEAD"
    r = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=anchor)
    if r.returncode != 0 and ref.startswith("origin/") and ref != "origin/HEAD":
        ref = "origin/HEAD"
        r = _git(["rev-parse", "--verify", "--quiet", ref], cwd=anchor)
    if r.returncode != 0:
        warnings.append(f"base_ref {base_ref} 不存在，降级用本地 HEAD")
        ref = "HEAD"
        r = _git(["rev-parse", "--verify", "--quiet", "HEAD"], cwd=anchor)
    if r.returncode != 0:
        raise WorktreeError(f"无法解析基点 {base_ref}（仓库无任何可用 commit）")
    return r.stdout.strip(), ("; ".join(warnings) or None)


def create(session_id: str, cwd: str) -> dict:
    """为会话建 worktree。幂等：已 ready 直接返回现状。"""
    meta = session_meta.get(session_id)
    if meta["worktree_state"] == "ready" and meta["worktree_path"]:
        return diff(session_id)
    anchor = anchor_for(cwd)
    base_ref = runtime_config.worktree_base_ref()
    wsid = meta["ws_id"] or uuid.uuid4().hex
    branch = f"bridge/{wsid}"
    wt = WORKTREE_DIR / wsid
    session_meta.update(session_id, ws_id=wsid, worktree_state="creating",
                        host_id=socket.gethostname())
    _ops_log(wsid, "create.begin", True,
             {"anchor": str(anchor), "branch": branch, "cwd": cwd,
              "base_ref": base_ref})
    try:
        with _repo_lock(str(anchor.resolve())):
            base, warning = _resolve_base(anchor, base_ref)
            if warning:
                _ops_log(wsid, "create.degrade", True, {"warning": warning[:400]})
            r = _git(["worktree", "add", str(wt), "-b", branch, base],
                     cwd=anchor, timeout=300)
            if r.returncode != 0:
                raise WorktreeError(f"worktree add 失败: {r.stderr.strip()[:300]}")
        session_meta.update(session_id, worktree_path=str(wt),
                            worktree_branch=branch, worktree_base=base,
                            worktree_state="ready")
        _ops_log(wsid, "create.done", True, {"base": base, "path": str(wt)})
    except Exception as e:
        # 补偿清理半建 worktree；补偿也失败则留 failed 待 recover（不静默、不丢现场）
        _ops_log(wsid, "create.failed", False, {"error": str(e)[:300]})
        _compensate(anchor, wt, branch, wsid)
        session_meta.update(session_id, worktree_state="failed")
        raise
    return diff(session_id)


def _compensate(anchor: Path, wt: Path, branch: str, wsid: str) -> None:
    try:
        r = _git(["worktree", "remove", "--force", str(wt)], cwd=anchor)
        _ops_log(wsid, "create.compensate", r.returncode == 0,
                 {"stderr": r.stderr.strip()[:200]})
    except Exception as e:  # 补偿异常不能掩盖原始错误
        _ops_log(wsid, "create.compensate", False, {"error": str(e)[:200]})


# ---------- inspect / diff ----------

def _status(wt: Path) -> dict:
    """解析 git status --porcelain：untracked / conflicted / dirty（tracked 有改动）。"""
    out = _git(["status", "--porcelain"], cwd=wt).stdout
    untracked, conflicted = [], []
    dirty = False
    for line in out.splitlines():
        if line.startswith("??"):
            untracked.append(line[3:])
            continue
        code = line[:2]
        if "U" in code or code in ("AA", "DD"):
            conflicted.append(line[3:])
        dirty = True
    return {"dirty": dirty, "untracked": untracked, "conflicted": conflicted}


def diff(session_id: str, file: str = "") -> dict:
    """Workspace Diff：merge-base 后相对 base 的净变化 + untracked + 冲突 + 提交数。

    注意区分：这是"工作区最终文件树 vs base"的 diff，agent merge/rebase 后依然成立
    （merge-base 取当前历史中 base 的真实祖先）；base 本身固化不可变。
    patch 超预算时不回半截 patch（半截 patch 不能 git apply），按 file 参数单文件取。
    """
    meta = session_meta.get(session_id)
    wsid = meta["ws_id"]
    # plain 会话（返工续现场）无 worktree 登记，但 meta.cwd 就指向 worktree 目录——
    # 门禁/证据页依赖本端点的 path，缺失会连锁假败（2026-11-17 两任务重派死循环）
    path = meta["worktree_path"] or ""
    if not path:
        cwd = meta.get("cwd") or ""
        if cwd and "worktrees" in cwd:
            path = cwd
    out = {
        "ws_id": wsid,
        "state": meta["worktree_state"] or ("ready" if path else ""),
        "path": path,
        "branch": meta["worktree_branch"],
        "base": meta["worktree_base"],
        "host_id": meta["host_id"],
        "exists": False,
        "files": [], "untracked": [], "conflicted": [],
        "commits_ahead": None, "patch": None, "truncated": False,
    }
    if not wsid and not path:
        raise WorktreeError("会话没有 worktree")
    wt = Path(path or "")
    if not wt.exists():
        return out
    out["exists"] = True
    base = meta["worktree_base"]
    mb = (_git(["merge-base", "HEAD", base], cwd=wt).stdout.strip() or base) if base else "HEAD"
    # 文件级统计（--numstat：二进制显示 "-"）
    for line in _git_ok(["diff", "--numstat", mb], cwd=wt).splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            out["files"].append({"path": parts[2],
                                 "add": None if parts[0] == "-" else int(parts[0]),
                                 "del": None if parts[1] == "-" else int(parts[1]),
                                 "binary": parts[0] == "-"})
    st = _status(wt)
    out["untracked"], out["conflicted"], dirty = st["untracked"], st["conflicted"], st["dirty"]
    # base 仍是祖先时才能给出有意义的 ahead 计数（rebase 后 base 可能不是祖先）
    if base and _git(["merge-base", "--is-ancestor", base, "HEAD"], cwd=wt).returncode == 0:
        out["commits_ahead"] = int(
            _git_ok(["rev-list", "--count", f"{base}..HEAD"], cwd=wt).strip() or 0)
    # patch：整份超预算 → truncated，按 file 单取
    target = ["--", file] if file else []
    patch = _git_ok(["diff", mb, *target], cwd=wt)
    if file:
        out["patch"] = patch
    elif len(patch.encode()) <= PATCH_BUDGET:
        out["patch"] = patch
    else:
        out["truncated"] = True  # 附 files 清单，app 按需逐文件取
    out["dirty"] = dirty
    return out


# ---------- push / close ----------

def push(session_id: str) -> dict:
    """push 分支到 origin。默认拒绝 force；被拒返回明确冲突状态，绝不覆盖远端。"""
    meta = session_meta.get(session_id)
    wt = Path(meta["worktree_path"] or "")
    if not meta["ws_id"] or not wt.exists():
        raise WorktreeError("worktree 不存在，无法 push")
    branch = meta["worktree_branch"]
    r = _git(["push", "-u", "origin", branch], cwd=wt, timeout=300)
    ok = r.returncode == 0
    _ops_log(meta["ws_id"], "push", ok, {"stderr": r.stderr.strip()[-300:]})
    if not ok:
        raise WorktreeError(f"push 被拒绝（不自动覆盖远端）: {r.stderr.strip()[-200:]}")
    return {"pushed": True, "branch": branch}


def close(session_id: str, force: bool = False, do_push: bool = False) -> dict:
    """安全销毁：先 push（可选）→ 价值检查（改动/提交/untracked 挡默认销毁）→ 拆+删分支。

    CLI 进程是否还在跑由 API 层用 registry.busy 把关（git 不知道 CLI 死活）。
    """
    meta = session_meta.get(session_id)
    wsid = meta["ws_id"]
    wt = Path(meta["worktree_path"] or "")
    if not wsid:
        raise WorktreeError("会话没有 worktree")
    if not wt.exists():
        session_meta.update(session_id, worktree_state="removed")
        return {"closed": True, "already_gone": True}
    branch = meta["worktree_branch"]
    anchor = _anchor_of_worktree(wt)
    if do_push:
        push(session_id)
    d = diff(session_id)
    remains = (d["dirty"] or d["untracked"] or d["conflicted"]
               or (d["commits_ahead"] or 0) > 0)
    if remains and not force:
        raise WorktreeError(
            "工作区仍有未交付内容（改动/untracked/未汇流提交），拒绝销毁；"
            "确认无误后带 force=true 重试")
    _ops_log(wsid, "close.begin", True, {"force": force, "push": do_push})
    with _repo_lock(str(anchor) if anchor else str(wt)):
        r = _git(["worktree", "remove", "--force", str(wt)], cwd=anchor or wt)
        if r.returncode != 0:
            _ops_log(wsid, "close.failed", False, {"stderr": r.stderr.strip()[:200]})
            raise WorktreeError(f"worktree remove 失败: {r.stderr.strip()[:200]}")
        # 分支：只有确认已 push（origin 可达该提交）才删；否则保留——分支是业务成果，
        # 与 worktree（文件系统空间）是两个资源，绝不随销毁自动删
        kept = True
        if do_push and anchor is not None:
            dr = _git(["branch", "-D", branch], cwd=anchor)
            kept = dr.returncode != 0
            if kept:
                _ops_log(wsid, "branch.delete_failed", False,
                         {"stderr": dr.stderr.strip()[:200]})
    session_meta.update(session_id, worktree_state="removed")
    _ops_log(wsid, "close.done", True, {"branch_kept": kept})
    return {"closed": True, "branch_kept": kept, "pushed": do_push}


# ---------- 启动对账（recover） ----------

def recover() -> list[str]:
    """启动时三方对账：session_meta × git 记录 × 文件系统；以 git 真实状态为准。

    覆盖崩溃窗口：git 建成功但 meta 没写成 / meta 写成但目录被外力删除 /
    半建状态进程被杀。不静默丢弃任何未交付现场——判断不了的标 orphaned/failed 等人。
    """
    report: list[str] = []
    for f in SESSIONS_META_DIR.glob("*.json"):
        sid = f.stem
        m = session_meta.get(sid)
        st = m.get("worktree_state") or ""
        if st not in ("creating", "ready", "failed", "removing") or not m.get("ws_id"):
            continue
        sid, wsid = f.stem, m["ws_id"]
        wt = Path(m.get("worktree_path") or (WORKTREE_DIR / wsid))
        fs_ok = wt.exists() and (wt / ".git").exists()
        git_ok = False
        if fs_ok:
            rr = _git(["rev-parse", "--is-inside-work-tree"], cwd=wt)
            git_ok = rr.returncode == 0 and rr.stdout.strip() == "true"
        new = st
        if st in ("creating", "removing"):
            new = "ready" if (fs_ok and git_ok) else "failed"
        elif st == "ready":
            if not fs_ok:
                new = "failed"  # 目录没了：分支可能还在 anchor，不自动删，报告等人裁决
            elif not git_ok:
                new = "orphaned"  # 目录在但 git 不认（.git 指针损坏）：可 worktree repair
        if new != st:
            session_meta.update(sid, worktree_state=new)
            _ops_log(wsid, "recover", True, {"from": st, "to": new,
                                             "fs_ok": fs_ok, "git_ok": git_ok})
            report.append(f"{sid[:8]} {st}→{new}")
    return report
