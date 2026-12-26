"""workspace_scope：/workspaces 聚合前的路径归属判定回归测试。

纯 stdlib unittest 裸跑：python3 tests/test_workspace_scope.py
覆盖 wsid 形状、桥 worktree 根之下、以及普通项目目录不被误判。
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import workspace_scope

WSID = "2e8ddbcc12884d4688bc94e93ecbc4f1"


class TaskWorktreeTest(unittest.TestCase):
    def test_wsid_segment_under_any_bridge_dir(self):
        # 同机多个桥目录并存，彼此的 worktree 根互不可见 → 按形状认定
        for cwd in (
            f"/Users/x/.claude-bridge/worktrees/{WSID}",
            f"/Users/x/.kimi-bridge/worktrees/{WSID}",
            f"/Users/x/.claude-bridge/workspaces/{WSID}",
            f"/mnt/storage/claude-bridge-worktrees/{WSID}",
        ):
            self.assertTrue(workspace_scope.is_task_worktree(cwd), cwd)

    def test_worktree_root_below(self):
        wt_root = Path(tempfile.mkdtemp(prefix="bridge-wt-"))
        self.assertTrue(
            workspace_scope.is_task_worktree(str(wt_root / "repo-wt"), worktree_dir=wt_root))
        self.assertFalse(
            workspace_scope.is_task_worktree(str(wt_root.parent), worktree_dir=wt_root))

    def test_normal_project_untouched(self):
        for cwd in ("/Users/x/cotyk", "/Users/x/kimi-desktop", "/Users/x/电商运营", "/tmp"):
            self.assertFalse(workspace_scope.is_task_worktree(cwd), cwd)

    def test_non_hex_32_segment_is_not_wsid(self):
        # 只有 32 位小写十六进制才算 wsid；普通长目录名不得被吃掉
        self.assertFalse(workspace_scope.is_wsid("2e8ddbcc12884d4688bc94e93ecbc4f1".upper()))
        self.assertFalse(workspace_scope.is_wsid("z" * 32))
        self.assertFalse(workspace_scope.is_task_worktree("/Users/x/projects/" + "z" * 32))

    def test_empty_cwd(self):
        self.assertFalse(workspace_scope.is_task_worktree(""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
