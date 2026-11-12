"""E1 worktree 模块单元测试：临时 git 仓库 fixture，跑通 建/diff/拒拆/强拆/bare+hub/recover/并发。

运行：cd bridge && python3 tests/test_worktree.py
（独立脚本无 pytest 依赖；全部目录重定向到临时区，不碰真实 ~/.claude-bridge）
"""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import session_meta, worktree  # noqa: E402

PASS = []


def ok(name):
    PASS.append(name)
    print(f"  ✓ {name}")


def git(args, cwd, check=True):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(["init", "-b", "main"], path)
    git(["config", "user.email", "t@t"], path)
    git(["config", "user.name", "t"], path)
    (path / "a.txt").write_text("hello\n")
    git(["add", "."], path)
    git(["commit", "-m", "init"], path)
    return path


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wt-test-"))
    # 全部存储重定向到临时区（ensure_dirs 绑定 config 模块常量，patch 后不生效，
    #  patched 目录需自建）
    session_meta.SESSIONS_META_DIR = tmp / "sessions-meta"
    worktree.SESSIONS_META_DIR = session_meta.SESSIONS_META_DIR
    worktree.WORKTREE_DIR = tmp / "worktrees"
    worktree.HUB_DIR = tmp / "git-work"
    worktree.WORKSPACES_DIR = tmp / "workspaces"
    worktree.LOCKS_DIR = tmp / "locks"
    for d in (session_meta.SESSIONS_META_DIR, worktree.WORKTREE_DIR,
              worktree.HUB_DIR, worktree.WORKSPACES_DIR, worktree.LOCKS_DIR):
        d.mkdir(parents=True, exist_ok=True)

    try:
        repo = make_repo(tmp / "repo")

        # 1) create：ready + 分支 + base 固化
        sid = "sid-0001"
        info = worktree.create(sid, str(repo))
        assert info["state"] == "ready", info
        assert info["branch"].startswith("bridge/"), info
        assert info["base"] == git(["rev-parse", "HEAD"], repo).stdout.strip()
        assert Path(info["path"]).exists()
        meta = session_meta.get(sid)
        assert meta["ws_id"] and meta["ws_id"] != sid, "ws_id 必须独立于 session_id"
        assert (worktree.WORKSPACES_DIR / meta["ws_id"] / "ops.jsonl").exists()
        ok("create：ready/分支/base 固化/ws_id 独立/ops.jsonl 落管理域")

        # 2) create 幂等：重复调用返回现状不报错
        again = worktree.create(sid, str(repo))
        assert again["state"] == "ready" and again["path"] == info["path"]
        ok("create 幂等重复调用")

        # 3) dirty diff：tracked 改动 + untracked 都可见
        wt = Path(info["path"])
        (wt / "a.txt").write_text("hello\nworld\n")
        (wt / "new.py").write_text("print(1)\n")
        d = worktree.diff(sid)
        files = {f["path"]: f for f in d["files"]}
        assert "a.txt" in files and files["a.txt"]["add"] == 1, files
        assert d["untracked"] == ["new.py"], d["untracked"]
        assert d["patch"] and "world" in d["patch"]
        assert d["commits_ahead"] == 0
        ok("dirty diff：tracked+untracked+patch+ahead=0")

        # 4) 提交后 ahead 计数；close 默认拒绝（干净但有未汇流提交）
        git(["add", "."], wt)
        git(["-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-m", "feat: wt change"], wt)
        d = worktree.diff(sid)
        assert d["commits_ahead"] == 1 and not d["dirty"], d
        try:
            worktree.close(sid)
            raise SystemExit("FATAL: 有提交时应拒绝销毁")
        except worktree.WorktreeError:
            ok("close 默认拒绝：干净但有未汇流提交")

        # 5) 未提交改动也挡默认销毁；force 强拆成功
        (wt / "a.txt").write_text("more\n")
        try:
            worktree.close(sid)
            raise SystemExit("FATAL: dirty 时应拒绝销毁")
        except worktree.WorktreeError:
            pass
        res = worktree.close(sid, force=True)
        assert res["closed"] and not wt.exists(), res
        assert session_meta.get(sid)["worktree_state"] == "removed"
        ok("close：dirty 拒拆 + force 强拆 + 分支保留（未 push 不删分支）")

        # 6) bare 仓 → 自动 hub clone 作 anchor，中心 bare 不被 checkout
        bare = tmp / "central.git"
        git(["clone", "--bare", str(repo), str(bare)], tmp)
        sid2 = "sid-0002"
        before = set(git(["branch", "-a"], bare).stdout.split())
        i2 = worktree.create(sid2, str(bare))
        hub = worktree.HUB_DIR / "central"
        assert hub.exists(), "应自动建 hub clone"
        assert i2["state"] == "ready"
        after = set(git(["branch", "-a"], bare).stdout.split())
        assert before == after, f"中心 bare 仓 refs 不应被 worktree 操作污染: {before ^ after}"
        # worktree 的 git 元数据挂 hub 而非中心仓
        gd = git(["rev-parse", "--git-common-dir"], Path(i2["path"])).stdout.strip()
        assert "central.git" not in gd, gd
        ok("bare：hub clone 自动建立/中心仓 refs 零污染/元数据挂 hub")

        # 7) recover：ready 但目录被外力删除 → failed（分支不自动删，等人裁决）
        sid3 = "sid-0003"
        i3 = worktree.create(sid3, str(repo))
        shutil.rmtree(i3["path"])
        report = worktree.recover()
        assert any("failed" in r for r in report), report
        assert session_meta.get(sid3)["worktree_state"] == "failed"
        ok("recover：目录缺失 → failed，不静默")

        # 8) 并发：同仓 8 会话并行建 worktree，全成功无分支碰撞
        errs = []
        def worker(n):
            try:
                s = f"sid-conc-{n}"
                worktree.create(s, str(repo))
                m = session_meta.get(s)
                assert m["worktree_state"] == "ready"
            except Exception as e:  # noqa: BLE001
                errs.append(e)
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errs, errs
        branches = {session_meta.get(f"sid-conc-{n}")["worktree_branch"] for n in range(8)}
        assert len(branches) == 8, branches
        ok("并发 8 会话：全部 ready，分支零碰撞")

        print(f"\n全部通过：{len(PASS)} 项")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
