"""FIX-20b：worktree.create 基于可配 base_ref（默认 origin/main）定基点。

覆盖：本地 HEAD 落后 origin/main 时新 worktree 取远端基点；fetch 失败降级；
worktree_base_ref="HEAD" 回退旧行为。运行：cd bridge && python -m pytest tests/test_worktree_base_ref.py -q
"""
import json
import subprocess
from pathlib import Path

import pytest

from bridge import runtime_config, session_meta, worktree


def git(args, cwd, check=True):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r


def commit_file(repo: Path, name: str, content: str) -> str:
    (repo / name).write_text(content)
    git(["add", "."], repo)
    git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", name], repo)
    return git(["rev-parse", "HEAD"], repo).stdout.strip()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    meta_dir = tmp_path / "sessions-meta"
    dirs = {
        "SESSIONS_META_DIR": meta_dir,
        "WORKTREE_DIR": tmp_path / "worktrees",
        "HUB_DIR": tmp_path / "git-work",
        "WORKSPACES_DIR": tmp_path / "workspaces",
        "LOCKS_DIR": tmp_path / "locks",
    }
    for attr, d in dirs.items():
        if hasattr(session_meta, attr):
            monkeypatch.setattr(session_meta, attr, d)
        if hasattr(worktree, attr):
            monkeypatch.setattr(worktree, attr, d)
        d.mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(runtime_config, "CONFIG_FILE", cfg)
    monkeypatch.setattr(runtime_config, "CONFIG_BAK_FILE", tmp_path / "config.bak")
    return tmp_path


def make_origin_and_clone(tmp_path: Path):
    """origin（bare）+ 落后于远端的本地 clone。返回 (clone, bare)。"""
    seed = tmp_path / "seed"
    seed.mkdir()
    git(["init", "-b", "main"], seed)
    git(["config", "user.email", "t@t"], seed)
    git(["config", "user.name", "t"], seed)
    commit_file(seed, "a.txt", "v1\n")
    bare = tmp_path / "origin.git"
    git(["clone", "--bare", str(seed), str(bare)], tmp_path)
    clone = tmp_path / "clone"
    git(["clone", str(bare), str(clone)], tmp_path)
    git(["config", "user.email", "t@t"], clone)
    git(["config", "user.name", "t"], clone)
    # 远端前进两个 commit，本地 clone 不 pull → HEAD 落后
    ahead = tmp_path / "ahead"
    git(["clone", str(bare), str(ahead)], tmp_path)
    git(["config", "user.email", "t@t"], ahead)
    git(["config", "user.name", "t"], ahead)
    seed_sha = git(["rev-parse", "HEAD"], clone).stdout.strip()
    sha_a = commit_file(ahead, "b.txt", "remote work 1\n")
    sha_b = commit_file(ahead, "c.txt", "remote work 2\n")
    git(["push", "origin", "main"], ahead)
    return clone, bare, seed_sha, sha_b


def test_base_is_origin_main_when_local_behind(env):
    clone, bare, seed_sha, sha_b = make_origin_and_clone(env)
    assert git(["rev-parse", "HEAD"], clone).stdout.strip() == seed_sha  # 本地落后 2 个
    info = worktree.create("sid-20b-1", str(clone))
    assert info["state"] == "ready"
    assert info["base"] == sha_b, "新 worktree 基点必须是 origin/main 而非本地 HEAD"


def test_fetch_failure_degrades_to_local_head(env):
    repo = env / "solo"
    repo.mkdir()
    git(["init", "-b", "main"], repo)
    git(["config", "user.email", "t@t"], repo)
    git(["config", "user.name", "t"], repo)
    sha = commit_file(repo, "a.txt", "local only\n")
    info = worktree.create("sid-20b-2", str(repo))
    assert info["state"] == "ready"
    assert info["base"] == sha, "fetch 失败应降级用本地 HEAD，不阻断创建"
    wsid = session_meta.get("sid-20b-2")["ws_id"]
    ops = (worktree.WORKSPACES_DIR / wsid / "ops.jsonl").read_text()
    assert '"create.degrade"' in ops, "降级必须记 ops warning"


def test_base_ref_head_fallback_old_behavior(env):
    clone, bare, seed_sha, _sha_b = make_origin_and_clone(env)
    runtime_config.patch({"worktree_base_ref": "HEAD"})
    info = worktree.create("sid-20b-3", str(clone))
    assert info["base"] == seed_sha, 'worktree_base_ref="HEAD" 应回退旧行为（本地 HEAD）'


def test_missing_origin_main_falls_back_to_origin_head_then_local(env):
    # 本地仓分支叫 master 且无 origin：origin/main 与 origin/HEAD 均缺 → 降级 HEAD
    repo = env / "master-only"
    repo.mkdir()
    git(["init", "-b", "master"], repo)
    git(["config", "user.email", "t@t"], repo)
    git(["config", "user.name", "t"], repo)
    sha = commit_file(repo, "a.txt", "m\n")
    info = worktree.create("sid-20b-4", str(repo))
    assert info["base"] == sha


def test_config_default_and_patch_whitelist(env):
    assert runtime_config.worktree_base_ref() == "origin/main"
    cfg, err = runtime_config.patch({"worktree_base_ref": "HEAD"})
    assert not err, err
    assert runtime_config.worktree_base_ref() == "HEAD"
    assert json.loads(runtime_config.CONFIG_FILE.read_text())["worktree_base_ref"] == "HEAD"
    _, err = runtime_config.patch({"worktree_base_ref": 123})
    assert err, "非法类型应被白名单校验拦截"
    _, err = runtime_config.patch({"worktree_base_refx": "HEAD"})
    assert err, "白名单外字段应被拦截"
