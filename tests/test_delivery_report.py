"""RC-02：Bridge turn 提取 COTYK_DELIVERY_REPORT_V1 单测（纯 stdlib unittest 裸跑）。

python3 tests/test_delivery_report.py

覆盖合同第 7 条：六态（FOUND/PARTIAL/NOT_FOUND/PARSE_FAILED/CONFLICTED/
SOURCE_UNAVAILABLE）× 三后端消息形态（claude jsonl / codex JSON-RPC 翻译 /
kimi wire 翻译后的统一 items），以及黄金样本（RC-05 fixtures/cp-web-01）的
FOUND/PARTIAL/BLOCKED 三场景报告文本。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="rc02-test-")
os.environ.setdefault("CLAUDE_BRIDGE_DIR", _TMP)  # 必须在 bridge.config 求值前

from bridge import delivery_report as dr  # noqa: E402


# ---------- 黄金样本（RC-05 evidence.json 三场景报告，按 RC-01 协议格式构造） ----------

GOLDEN_FOUND = """完成了修复并跑通验证。

=== COTYK_DELIVERY_REPORT_V1 ===
DELIVERY_STATUS: COMPLETE
ROOT_CAUSE: 前端构建无 bundler，原生 ESM 下相对路径缺 .js 后缀导致模块加载 404
CHANGES: ledger/admin_api.py +196; ledger/admin_static/index.html +251;
  ledger/api.py +17; ledger/auth.py +3 -1; tests/test_cp_web_admin.py +148
VALIDATION: python3 -m unittest tests/test_cp_web_admin.py 全绿（148 行断言）
UNRESOLVED:
=== END_COTYK_DELIVERY_REPORT ===
"""

GOLDEN_PARTIAL = """阶段进展如下。

=== COTYK_DELIVERY_REPORT_V1 ===
DELIVERY_STATUS: PARTIAL
ROOT_CAUSE: UNKNOWN
CHANGES: ledger/admin_api.py（鉴权部分完成）
VALIDATION: NOT_RUN
UNRESOLVED: 前端静态页尚未接入真实 API
=== END_COTYK_DELIVERY_REPORT ===
"""

GOLDEN_BLOCKED = """无法继续。

=== COTYK_DELIVERY_REPORT_V1 ===
DELIVERY_STATUS: BLOCKED
ROOT_CAUSE: 合同允许路径外的工作区目录缺失，无法落盘
CHANGES:
VALIDATION: NOT_RUN
UNRESOLVED: 等待调度器确认 worktree 路径
=== END_COTYK_DELIVERY_REPORT ===
"""

# RC-05 evidence.json scenario_C 合成样本（对抗性缺证据）
GOLDEN_NOT_FOUND_TURN = "COTYK_DELIVERY_REPORT_V1 块完全缺失（NOT_FOUND）"


def _msg(role, text, mid=""):
    return {"id": mid, "role": role,
            "content": [{"type": "text", "text": text}]}


def _turn_items(report_text: str, backend_flavor: str = "claude"):
    """构造一个 turn 的统一 items（时间正序），按三后端消息形态微差。

    claude：assistant 多条消息（文本 + 工具后总结）；
    codex：assistant 文本含 code 块外仍有 text 块（翻译层产物）；
    kimi：assistant content 里混 think 块（wire 翻译层已剥，但测试再验一次容错）。
    """
    preamble = "先看代码，再改。\n（工具调用略）"
    if backend_flavor == "codex":
        return [
            _msg("user", "修一下 cp-web-01", "u1"),
            _msg("assistant", preamble, "a1"),
            _msg("assistant", report_text, "a2"),
        ]
    if backend_flavor == "kimi":
        return [
            _msg("user", "修一下 cp-web-01", "u1"),
            {"id": "a1", "role": "assistant", "content": [
                {"type": "think", "think": "先跑测试"},
                {"type": "text", "text": preamble},
            ]},
            {"id": "a2", "role": "assistant", "content": [
                {"type": "text", "text": report_text},
            ]},
        ]
    return [  # claude
        _msg("user", "修一下 cp-web-01", "u1"),
        _msg("assistant", preamble, "a1"),
        _msg("assistant", report_text, "a2"),
    ]


class TestParseStatus(unittest.TestCase):
    def test_found(self):
        r = dr.extract(dr.turn_text(_turn_items(GOLDEN_FOUND)))
        self.assertEqual(r["parse_status"], "FOUND")
        self.assertEqual(r["report_fields"]["DELIVERY_STATUS"], "COMPLETE")
        self.assertIn("admin_api.py", r["report_fields"]["CHANGES"])

    def test_partial(self):
        r = dr.extract(dr.turn_text(_turn_items(GOLDEN_PARTIAL)))
        self.assertEqual(r["parse_status"], "PARTIAL")
        self.assertEqual(r["evidence_status"]["ROOT_CAUSE"], "partial")
        self.assertEqual(r["evidence_status"]["VALIDATION"], "partial")
        self.assertEqual(r["evidence_status"]["UNRESOLVED"], "complete")

    def test_blocked_found(self):
        r = dr.extract(dr.turn_text(_turn_items(GOLDEN_BLOCKED)))
        self.assertEqual(r["parse_status"], "PARTIAL")  # VALIDATION=NOT_RUN 占位
        self.assertEqual(r["report_fields"]["DELIVERY_STATUS"], "BLOCKED")

    def test_not_found(self):
        r = dr.extract(GOLDEN_NOT_FOUND_TURN)
        self.assertEqual(r["parse_status"], "NOT_FOUND")
        self.assertIsNone(r["raw_excerpt"])

    def test_parse_failed_keeps_excerpt(self):
        text = "前后文\n" + dr.REPORT_BEGIN + "\n乱写的正文没有任何字段行\n"
        r = dr.extract(text)
        self.assertEqual(r["parse_status"], "PARSE_FAILED")
        self.assertIn("乱写的正文", r["raw_excerpt"])
        self.assertLessEqual(len(r["raw_excerpt"]), 2048)

    def test_unterminated_block_flagged(self):
        text = dr.REPORT_BEGIN + "\nDELIVERY_STATUS: COMPLETE"  # 无 END
        r = dr.extract(text)
        self.assertEqual(r["parse_status"], "PARTIAL")  # 其余字段缺失
        self.assertEqual(r["unterminated_blocks"], 1)

    def test_conflicted(self):
        text = GOLDEN_FOUND + "\n\n" + GOLDEN_BLOCKED
        r = dr.extract(text)
        self.assertEqual(r["parse_status"], "CONFLICTED")
        self.assertTrue(any(c["field"] == "DELIVERY_STATUS"
                            for c in r["conflicts"]))

    def test_source_unavailable(self):
        r = dr.extract(None)
        self.assertEqual(r["parse_status"], "SOURCE_UNAVAILABLE")

    def test_whole_turn_scan_not_last_message_only(self):
        # 报告块在 turn 中间消息（非末条）：整 turn 扫描必须命中
        items = _turn_items(GOLDEN_FOUND, "claude")
        items.append(_msg("assistant", "报告之后还有一句收尾。", "a3"))
        items.append(_msg("user", "tool_result", "u2"))
        r = dr.extract(dr.turn_text(items))
        self.assertEqual(r["parse_status"], "FOUND")

    def test_empty_delivery_status_rejected_enum(self):
        text = (dr.REPORT_BEGIN + "\nDELIVERY_STATUS: 没好\nROOT_CAUSE: x\n"
                "CHANGES: y\nVALIDATION: z\nUNRESOLVED:\n" + dr.REPORT_END)
        r = dr.extract(text)
        self.assertEqual(r["evidence_status"]["DELIVERY_STATUS"], "partial")

    def test_excerpt_capped_2kb(self):
        text = dr.REPORT_BEGIN + "\n" + "x" * 5000 + "\n" + dr.REPORT_END
        r = dr.extract(text)
        self.assertLessEqual(len(r["raw_excerpt"]), 2048)


class TestThreeBackends(unittest.TestCase):
    """六态 × 三后端消息形态：提取逻辑对统一 items 一视同仁。"""

    def test_all_flavors_found(self):
        for flavor in ("claude", "codex", "kimi"):
            r = dr.extract(dr.turn_text(_turn_items(GOLDEN_FOUND, flavor)))
            self.assertEqual(r["parse_status"], "FOUND", flavor)

    def test_all_flavors_not_found(self):
        for flavor in ("claude", "codex", "kimi"):
            items = _turn_items("普通回复，无报告。", flavor)
            r = dr.extract(dr.turn_text(items))
            self.assertEqual(r["parse_status"], "NOT_FOUND", flavor)

    def test_all_flavors_conflicted(self):
        for flavor in ("claude", "codex", "kimi"):
            r = dr.extract(dr.turn_text(
                _turn_items(GOLDEN_FOUND + "\n" + GOLDEN_BLOCKED, flavor)))
            self.assertEqual(r["parse_status"], "CONFLICTED", flavor)


class TestTurnSlice(unittest.TestCase):
    """api 适配层 turn 切分（_slice_turn 逻辑等价：以真实 user 行为界）。"""

    def _slice(self, items, turn_id):
        # 与 api_sessions._slice_turn 同构的最小复现（避免拉起 FastAPI 依赖）
        sys.path.insert(0, str(ROOT))
        from bridge.api_sessions import _slice_turn  # noqa: F401
        return _slice_turn(list(reversed(items)), turn_id)

    def test_latest_and_explicit(self):
        items = _turn_items(GOLDEN_FOUND, "claude")
        turn, tid = self._slice(items, "latest")
        self.assertEqual(tid, "u1")
        self.assertEqual(turn[0]["id"], "u1")

    def test_unknown_turn(self):
        turn, tid = self._slice(_turn_items("x", "claude"), "nope")
        self.assertEqual(turn, [])
        self.assertEqual(tid, "")


class TestStore(unittest.TestCase):
    def test_save_load_roundtrip(self):
        r = dr.extract(dr.turn_text(_turn_items(GOLDEN_FOUND)))
        dr.save_report("sess1", "u1", r)
        self.assertEqual(dr.load_report("sess1", "u1")["parse_status"], "FOUND")
        self.assertIsNone(dr.load_report("sess1", "missing"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
