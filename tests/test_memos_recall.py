"""memos-recall 注入（kimi 桥首条 prompt 前）单测。

覆盖纯逻辑（parse_hits / format_block / fail-open），不启真桥、不依赖
memos 服务可服务性：检索超时/服务不可达/无命中/query 过短一律返回 ""，
绝不阻塞对话。

纯 stdlib unittest 裸跑：python3 tests/test_memos_recall.py
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import memos_recall as mr  # noqa: E402


class ParseHitsTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(mr.parse_hits({}), [])
        self.assertEqual(mr.parse_hits({"data": {}}), [])

    def test_filters_zero_relativity(self):
        doc = {"data": {"text_mem": [{"memories": [
            {"id": "a", "memory": "no score", "metadata": {}},
            {"id": "b", "memory": "neg", "metadata": {"relativity": -1}},
        ]}]}}
        self.assertEqual(mr.parse_hits(doc), [])

    def test_sorted_desc_by_score(self):
        doc = {"data": {"text_mem": [{"memories": [
            {"id": "a", "memory": "AAA",
             "metadata": {"relativity": 0.5, "memory_type": "text"}},
            {"id": "b", "memory": "BBB",
             "metadata": {"relativity": 0.9, "memory_type": "LongTermMemory"}},
        ]}]}}
        hits = mr.parse_hits(doc)
        self.assertEqual([h[0] for h in hits], [0.9, 0.5])
        self.assertEqual(hits[0][1], "LongTermMemory")

    def test_dedup_by_id(self):
        doc = {"data": {"text_mem": [{"memories": [
            {"id": "x", "memory": "dup",
             "metadata": {"relativity": 0.7}},
            {"id": "x", "memory": "dup2",
             "metadata": {"relativity": 0.8}},
        ]}]}}
        self.assertEqual(len(mr.parse_hits(doc)), 1)


class FormatBlockTest(unittest.TestCase):
    def test_format(self):
        hits = [(0.9, "text", "CCC"), (0.5, "LongTermMemory", "BBB")]
        block = mr.format_block(hits)
        self.assertIn("【记忆速览·memos】", block)
        self.assertIn("[0.900] (text) CCC", block)
        self.assertIn("[0.500] (LongTermMemory) BBB", block)
        self.assertIn("daike-user,shared,daike", block)
        self.assertIn("请优先参考以上记忆再继续", block)

    def test_truncated_to_top_k(self):
        hits = [(float(i), "text", f"m{i}") for i in range(20, 0, -1)]
        block = mr.format_block(hits)
        self.assertIn("m20", block)
        self.assertIn("m15", block)   # 前 6 高命中在
        self.assertNotIn("m14", block)  # 第 7 高命中被 top_k=6 截断


class FailOpenTest(unittest.TestCase):
    def test_unreachable_host(self):
        old = mr.MEMOS_URL
        mr.MEMOS_URL = "http://127.0.0.1:9"
        try:
            self.assertEqual(mr.recall_block(
                "FreeLLMAPI 部署在哪台机器、用什么端口？"), "")
        finally:
            mr.MEMOS_URL = old

    def test_short_query_skips_search(self):
        self.assertEqual(mr.recall_block("ok"), "")

    def test_missing_token_fail_open(self):
        old = mr.MEMOS_TOKEN_PATH
        mr.MEMOS_TOKEN_PATH = "/nonexistent/definitely-no-token"
        try:
            self.assertEqual(mr.recall_block("FreeLLMAPI 部署在哪台机器"), "")
        finally:
            mr.MEMOS_TOKEN_PATH = old


if __name__ == "__main__":
    unittest.main(verbosity=2)
