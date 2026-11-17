"""FIX-11：codex 会话枚举过滤 worktree 测试产物（防污染 app 普通对话区）。

纯 stdlib unittest 裸跑：python3 tests/test_codex_worktree_filter.py
不启真桥：rpc 用假对象，meta 目录指向临时目录。
"""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import codex_backend, session_meta  # noqa: E402

WT = "/tmp/x/.claude-bridge/worktrees/w1"


class FakeRpc:
    """只实现 list_sessions 用到的 start/call，thread/list 返回固定数据。"""

    def __init__(self, threads):
        self.threads = threads

    async def start(self):
        pass

    async def call(self, method, params=None):
        assert method == "thread/list"
        return {"data": self.threads}


class CodexWorktreeFilterTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_dir = session_meta.SESSIONS_META_DIR
        self._old_rpc = codex_backend.rpc
        session_meta.SESSIONS_META_DIR = Path(self._tmp.name)
        # 四条 thread：worktree 无标记（应滤）/ worktree 有标记（应留）/
        # 非 worktree 无标记（应留）/ 非 worktree 有标记（应留）
        self.threads = [
            {"id": "t-wt-nomark", "cwd": WT, "preview": "probe"},
            {"id": "t-wt-dispatch", "cwd": WT, "preview": "dispatched"},
            {"id": "t-plain", "cwd": "/Users/cherrot/kimi-mobile-app", "preview": "hi"},
            {"id": "t-plain-dispatch", "cwd": "/Users/cherrot/proj", "preview": "task"},
        ]
        session_meta.update("t-wt-dispatch", dispatch_id="d-1",
                            owner_agent_id="dispatcher")
        session_meta.update("t-plain-dispatch", dispatch_id="d-2")
        self._install()

    def _install(self):
        codex_backend.rpc = FakeRpc(self.threads)

    def tearDown(self):
        codex_backend.rpc = self._old_rpc
        session_meta.SESSIONS_META_DIR = self._old_dir
        self._tmp.cleanup()

    def list_ids(self):
        return {i["id"] for i in asyncio.run(
            codex_backend.list_sessions(page_size=50))}

    def test_worktree_without_dispatch_mark_filtered(self):
        self.assertNotIn("t-wt-nomark", self.list_ids())

    def test_worktree_with_dispatch_mark_kept(self):
        self.assertIn("t-wt-dispatch", self.list_ids())

    def test_non_worktree_sessions_untouched(self):
        ids = self.list_ids()
        self.assertIn("t-plain", ids)
        self.assertIn("t-plain-dispatch", ids)

    def test_meta_cwd_fallback(self):
        """thread/list 不回 cwd 时，用 session_meta 里存的 cwd 判定。"""
        self.threads[0] = {"id": "t-wt-nomark", "preview": "probe"}
        session_meta.update("t-wt-nomark", cwd=WT)
        self.assertNotIn("t-wt-nomark", self.list_ids())


if __name__ == "__main__":
    unittest.main()
