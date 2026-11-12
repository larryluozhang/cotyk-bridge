"""E1b GC 单元测试：五道门槛 + 两阶段宽限 + 分支保留。

运行：cd bridge && python3 tests/test_gc_worktree.py
（阈值全部 patch 为 0/极小，目录重定向到临时区）
"""
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import gc_worktree, session_meta, worktree  # noqa: E402

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def git(args, cwd, check=True):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r


def make_repo(path: Path) -> tuple[Path, Path]:
    path.mkdir(parents=True)
    git(["init", "-b", "main"], path)
    git(["config", "user.email", "t@t"], path)
    git(["config", "user.name", "t"], path)
    (path / "a.txt").write_text("hello\n")
    git(["add", "."], path)
    git(["commit", "-m", "init"], path)
    bare = path.parent / "central.git"
    git(["clone", "--bare", str(path), str(bare)], path.parent)
    git(["remote", "add", "origin", str(bare)], path)
    git(["push", "-q", "origin", "main"], path)
    return path, bare


def main():
    tmp = Path(tempfile.mkdtemp(prefix="gc-test-"))
    session_meta.SESSIONS_META_DIR = tmp / "sessions-meta"
    worktree.SESSIONS_META_DIR = session_meta.SESSIONS_META_DIR
    gc_worktree.SESSIONS_META_DIR = session_meta.SESSIONS_META_DIR
    worktree.WORKTREE_DIR = tmp / "worktrees"
    worktree.HUB_DIR = tmp / "git-work"
    worktree.WORKSPACES_DIR = tmp / "workspaces"
    worktree.LOCKS_DIR = tmp / "locks"
    gc_worktree.WORKSPACES_DIR = worktree.WORKSPACES_DIR
    for d in (session_meta.SESSIONS_META_DIR, worktree.WORKTREE_DIR,
              worktree.HUB_DIR, worktree.WORKSPACES_DIR, worktree.LOCKS_DIR):
        d.mkdir(parents=True, exist_ok=True)
    # 阈值清零（除宽限期用 0.01 天≈15 分钟控制）
    gc_worktree.RETENTION_DAYS = 0
    gc_worktree.ACTIVITY_DAYS = 0
    gc_worktree.GRACE_DAYS = 0.01
    gc_worktree._transcript_activity = lambda: {}

    try:
        repo, _bare = make_repo(tmp / "repo")

        # 1) 未删除的会话 → 跳过
        sid1 = "gc-1"
        worktree.create(sid1, str(repo))
        assert gc_worktree.run(apply=False) == 0
        assert session_meta.get(sid1)["worktree_state"] == "ready"
        ok("未删除会话：跳过（状态保持 ready）")

        # 2) 已删除 + 干净 + 已 push → --apply 标 cleanup_pending（不直接删）
        session_meta.update(sid1, deleted=True)
        gc_worktree.run(apply=True)
        assert session_meta.get(sid1)["worktree_state"] == "cleanup_pending"
        assert Path(session_meta.get(sid1)["worktree_path"]).exists(), "宽限期内不得删除"
        ok("五门全过：标 cleanup_pending，宽限期内目录仍在")

        # 3) 伪造宽限期已过 → 再次 apply 真正回收；分支保留
        wsid = session_meta.get(sid1)["ws_id"]
        # 改 ops.jsonl 里 cleanup_pending 的 ts 为 1 天前
        ops = worktree.WORKSPACES_DIR / wsid / "ops.jsonl"
        lines = [json.loads(l) for l in ops.read_text().splitlines() if l.strip()]
        for l in lines:
            if l.get("op") == "cleanup_pending":
                l["ts"] = time.time() - 90000
        ops.write_text("\n".join(json.dumps(l, ensure_ascii=False) for l in lines) + "\n")
        branch = session_meta.get(sid1)["worktree_branch"]
        gc_worktree.run(apply=True)
        m = session_meta.get(sid1)
        assert m["worktree_state"] == "removed" and not Path(m["worktree_path"]).exists()
        br = git(["branch", "--list", branch], repo).stdout
        assert br.strip(), "分支必须保留"
        ok("宽限已过：回收目录，分支保留在 anchor")

        # 4) untracked 存在 → 拒清
        sid2 = "gc-2"
        info = worktree.create(sid2, str(repo))
        wt2 = Path(info["path"])
        (wt2 / "junk.bin").write_bytes(b"x" * 10)
        session_meta.update(sid2, deleted=True)
        gc_worktree.run(apply=True)
        m2 = session_meta.get(sid2)
        assert wt2.exists(), "有 untracked 不得回收"
        assert m2["worktree_state"] == "ready", m2["worktree_state"]
        ok("untracked 存在：拒绝回收")

        # 5) 有未推送提交 → 拒清
        git(["add", "junk.bin"], wt2)
        git(["-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-m", "unpushed"], wt2)
        gc_worktree.run(apply=True)
        assert Path(session_meta.get(sid2)["worktree_path"]).exists(), "有未推送提交不得回收"
        ok("未推送提交：拒绝回收")

        # 6) push 后（文件已提交、工作区干净）→ 可进宽限
        git(["push", "-q", "origin", session_meta.get(sid2)["worktree_branch"]], wt2)
        gc_worktree.run(apply=True)
        assert session_meta.get(sid2)["worktree_state"] == "cleanup_pending"
        ok("已推送+干净：进入 cleanup_pending")

        # 7) 目录被外力删除 + meta ready → 报出跳过，不自动动 meta
        sid3 = "gc-3"
        i3 = worktree.create(sid3, str(repo))
        shutil.rmtree(i3["path"])
        session_meta.update(sid3, deleted=True)
        gc_worktree.run(apply=True)  # 不应抛异常
        assert session_meta.get(sid3)["worktree_state"] == "ready"
        ok("目录缺失：报出跳过，meta 不动（人工核对分支）")

        print(f"\n全部通过：{len(PASS)} 项")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
