"""FIX-8：kimi_messages 单测（纯 stdlib unittest 裸跑）。

python3 tests/test_kimi_messages.py
fixture 在临时目录造 wire.jsonl，monkeypatch 搜索根，禁读真实 ~/.kimi-code。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "bridge" / "bridge"))

from kimi_messages import find_wire, parse_wire, read_page  # noqa: E402

WS_ID = "testws123"


def _wire_dir(tmp: Path, tag: str) -> Path:
    d = tmp / f"wd_{WS_ID}_{tag}" / f"session_{tag}" / "agents" / "main"
    d.mkdir(parents=True)
    return d


def _wire_lines() -> list[str]:
    """8 行：metadata / append user / append assistant(文本+think) /
    tool.call / tool.result / append user(块数组) / append assistant / usage.record"""
    def line(t, **kw):
        return json.dumps({"type": t, **kw}, ensure_ascii=False)

    lines = [
        line("metadata", protocol_version="1.5"),
        line("context.append_message", time=1700000000000, message={
            "role": "user",
            "content": [{"type": "text", "text": "帮我查磁盘"}],
            "origin": {"kind": "user"},
        }),
        line("context.append_message", time=1700000001000, message={
            "role": "assistant",
            "content": [
                {"type": "think", "think": "先跑 df -h"},
                {"type": "text", "text": "好的，我来查。"},
            ],
            "toolCalls": [{"name": "Bash", "args": {"command": "df -h"}}],
        }),
        line("context.append_loop_event", event={
            "type": "tool.call", "name": "Bash", "args": {"command": "df -h"},
        }),
        line("context.append_loop_event", event={
            "type": "tool.result", "output": "Filesystem Size ... 磁盘 92% 已用",
        }),
        line("context.append_message", time=1700000002000, message={
            "role": "user",
            "content": [
                {"type": "text", "text": "第一块"},
                {"type": "text", "text": "第二块"},
            ],
            "origin": {"kind": "user"},
        }),
        line("context.append_message", time=1700000003000, message={
            "role": "assistant",
            "content": [{"type": "text", "text": "磁盘 92% 已用，建议清理。"}],
        }),
        line("usage.record", usage={"inputOther": 0, "output": 58}),
    ]
    return [l + "\n" for l in lines]


class TestKimiMessages(unittest.TestCase):
    def setUp(self):
        import kimi_messages as km
        self._km = km
        self._old_root = km.SESSIONS_ROOT
        self.tmp = tempfile.mkdtemp(prefix="kimi_test_")
        km.SESSIONS_ROOT = Path(self.tmp)

    def tearDown(self):
        self._km.SESSIONS_ROOT = self._old_root
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, tag: str, lines=None):
        d = _wire_dir(Path(self.tmp), tag)
        p = d / "wire.jsonl"
        p.write_text("".join(lines or _wire_lines()), encoding="utf-8")
        return p

    def test_parse_wire_visible_messages(self):
        p = self._write("a")
        items = parse_wire(p)
        self.assertEqual(len(items), 4)  # 2 user + 2 assistant
        self.assertEqual([it["role"] for it in items],
                         ["user", "assistant", "user", "assistant"])
        self.assertEqual(items[0]["text"], "帮我查磁盘")
        self.assertEqual(items[2]["text"], "第一块\n第二块")
        self.assertEqual(items[3]["text"], "磁盘 92% 已用，建议清理。")
        # assistant：think 摘要 + 工具调用折叠 + 工具结果折叠，均在同一条内
        a1 = items[1]
        self.assertIn("[思考] 先跑 df -h", a1["text"])
        self.assertIn("[工具] Bash:", a1["text"])
        self.assertIn("df -h", a1["text"])
        self.assertIn("[工具结果]", a1["text"])
        self.assertIn("磁盘 92%", a1["text"])
        # 工具结果折叠为单行摘要（"Filesystem Size ..." 整段原文不出现）
        result_lines = [l for l in a1["text"].split("\n") if l.startswith("[工具结果]")]
        self.assertEqual(len(result_lines), 1)
        self.assertEqual(len(a1["text"].split("\n")), 4)  # 思考/正文/工具/工具结果
        # id 为行号（1-based），created_at 取行 time
        self.assertEqual(items[0]["id"], "2")
        self.assertTrue(items[0]["created_at"].startswith("202"))

    def test_parse_wire_bad_lines_skipped(self):
        lines = _wire_lines()
        lines.insert(2, "{broken json\n")
        p = self._write("bad", lines)
        items = parse_wire(p)
        self.assertEqual(len(items), 4)

    def test_read_page_newest_first(self):
        p = self._write("b")
        items = parse_wire(p)
        page, raw = read_page(items, page_size=2)
        self.assertEqual(raw, 2)
        self.assertEqual([it["id"] for it in page], ["7", "6"])  # 最新在前
        self.assertEqual(page[0]["text"], "磁盘 92% 已用，建议清理。")

    def test_read_page_before_id(self):
        p = self._write("c")
        items = parse_wire(p)
        # before_id=6（第 3 条消息）：取它之前的一页
        page, raw = read_page(items, page_size=100, before_id="6")
        self.assertEqual(raw, 2)
        self.assertEqual([it["id"] for it in page], ["3", "2"])
        page2, _ = read_page(items, page_size=1, before_id="6")
        self.assertEqual([it["id"] for it in page2], ["3"])

    def test_find_wire_newest_mtime(self):
        import time
        p_old = self._write("old")
        p_new = self._write("new")
        old_t, new_t = time.time() - 60, time.time()
        os.utime(p_old, (old_t, old_t))
        os.utime(p_new, (new_t, new_t))
        path = find_wire(WS_ID)
        self.assertIsNotNone(path)
        self.assertEqual(path, p_new)

    def test_find_wire_missing_returns_none(self):
        self.assertIsNone(find_wire("no_such_ws"))
        self.assertIsNone(find_wire(""))
        self.assertIsNone(find_wire(WS_ID))  # tmp 根下本用例未写文件


if __name__ == "__main__":
    unittest.main()
