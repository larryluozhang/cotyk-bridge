"""kimi_native_lock 探针单测：活跃/陈旧/无锁/损坏四态判定。

裸跑：python3 tests/test_kimi_native_lock.py
锁目录 monkeypatch 到临时目录，不触真 ~/.kimi-code。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import kimi_native_lock as L  # noqa: E402


class TestNativeLock(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._old = L._locks_root
        L._locks_root = lambda: self.tmp

    def tearDown(self):
        L._locks_root = self._old

    def _write_lock(self, sid: str, pid: int):
        (self.tmp / f"session_{sid}.lock").write_text(
            json.dumps({"pid": pid, "clientIdentity": "kimi_code_cli"}))

    def test_active_lock_returns_holder(self):
        self._write_lock("aaa", os.getpid())  # 当前进程必存活
        h = L.native_holder("aaa")
        self.assertIsNotNone(h)
        self.assertEqual(h["pid"], os.getpid())
        self.assertTrue(L.is_native_active("aaa"))

    def test_stale_lock_returns_none(self):
        # 找一个必不存在的 pid
        dead = 2 ** 22 + 12345
        while True:
            try:
                os.kill(dead, 0)
                dead += 1
            except (ProcessLookupError, OverflowError):
                break
            except PermissionError:
                dead += 1
        self._write_lock("bbb", dead)
        self.assertIsNone(L.native_holder("bbb"))
        self.assertFalse(L.is_native_active("bbb"))

    def test_no_lock_returns_none(self):
        self.assertIsNone(L.native_holder("nonexistent"))

    def test_corrupt_lock_conservative_active(self):
        (self.tmp / "session_ccc.lock").write_text("{not json")
        h = L.native_holder("ccc")
        self.assertIsNotNone(h)  # 保守视为占用，不造空壳

    def test_prefix_normalization(self):
        self._write_lock("ddd", os.getpid())
        # 带 session_ 前缀与不带前缀都应命中同一锁文件
        self.assertIsNotNone(L.native_holder("session_ddd"))
        self.assertIsNotNone(L.native_holder("ddd"))


if __name__ == "__main__":
    unittest.main()
