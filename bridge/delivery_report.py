"""RC-02（ADR-RECOVERY-v1 §3 第二层）：Bridge turn 提取 COTYK_DELIVERY_REPORT_V1。

只消费 RC-01 注入到 prompt 的报告块（本模块不改注入逻辑）：对整 turn 的
assistant 输出全文扫描 REPORT_BEGIN/END 标记，产出结构化解析结果：

    cotyk_delivery_report = {
        "parse_status":    FOUND | PARTIAL | NOT_FOUND | PARSE_FAILED
                         | CONFLICTED | SOURCE_UNAVAILABLE,
        "evidence_status": {字段: complete | partial | missing} × 5,
        "report_fields":   {字段: 值}（解析得到的报告字段）,
        "raw_excerpt":     原文摘录（≤2KB；PARSE_FAILED 供 RC-06 二次提取）,
    }

三后端（claude/codex/kimi）消息结构差异在适配层抹平：本模块只接收
统一形态的 turn 消息列表 [{"role": "...", "content": [...]}]，提取纯函数化。
"""
from __future__ import annotations

import json
import os
import re

from .config import BRIDGE_DIR

# 与 ledger/delivery_protocol.py（RC-01）逐字对齐——两侧各自定义，改一处必改另一处
REPORT_BEGIN = "=== COTYK_DELIVERY_REPORT_V1 ==="
REPORT_END = "=== END_COTYK_DELIVERY_REPORT ==="

FIELDS = ("DELIVERY_STATUS", "ROOT_CAUSE", "CHANGES", "VALIDATION", "UNRESOLVED")
DELIVERY_STATUSES = ("COMPLETE", "PARTIAL", "BLOCKED")

PARSE_FOUND = "FOUND"
PARSE_PARTIAL = "PARTIAL"
PARSE_NOT_FOUND = "NOT_FOUND"
PARSE_FAILED = "PARSE_FAILED"
PARSE_CONFLICTED = "CONFLICTED"
PARSE_SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"

EVIDENCE_COMPLETE = "complete"
EVIDENCE_PARTIAL = "partial"
EVIDENCE_MISSING = "missing"

# 填充度判定的占位词（协议约定：ROOT_CAUSE 可 UNKNOWN，VALIDATION 未跑标 NOT_RUN）
_PLACEHOLDER_WORDS = {"UNKNOWN", "NOT_RUN", "NONE", "N/A", "TBD", "无"}

_EXCERPT_MAX = 2048


def _text_of_content(content) -> str:
    """统一消息 content → 纯文本（text 块拼接；块结构差异已在 api 适配层抹平）。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for b in content:
        if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
            parts.append(str(b["text"]))
    return "\n".join(parts)


def turn_text(messages: list[dict]) -> str:
    """整 turn 消息列表 → assistant 输出全文（合同要求：非仅末条消息）。"""
    parts = []
    for m in messages or []:
        if (m or {}).get("role") != "assistant":
            continue
        t = _text_of_content((m or {}).get("content"))
        if t:
            parts.append(t)
    return "\n".join(parts)


def _field_filled(value: str) -> str | None:
    """字段填充度：完整 / partial（占位词）/ None（缺失）。"""
    v = value.strip()
    if not v:
        return None
    if v.upper() in _PLACEHOLDER_WORDS:
        return EVIDENCE_PARTIAL
    return EVIDENCE_COMPLETE


def parse_block(body: str) -> dict | None:
    """单个报告块正文 → 字段 dict；无任何可识别字段行时返回 None（算解析失败）。"""
    fields: dict[str, str] = {}
    current: str | None = None
    for line in body.splitlines():
        m = re.match(r"^\s*([A-Z_]+)\s*:\s?(.*)$", line)
        if m and m.group(1) in FIELDS:
            current = m.group(1)
            fields[current] = m.group(2).strip()
        elif current and line.strip():
            # 字段值折行续接（CHANGES/VALIDATION 常多行）
            fields[current] = (fields[current] + "\n" + line.strip()).strip()
    return fields or None


def _evidence_status(fields: dict[str, str]) -> dict[str, str]:
    out = {}
    for f in FIELDS:
        v = (fields.get(f) or "").strip()
        if f not in fields:
            out[f] = EVIDENCE_MISSING      # 键缺失 = 未填报
        elif f == "DELIVERY_STATUS" and v.upper() in DELIVERY_STATUSES:
            out[f] = EVIDENCE_COMPLETE
        elif f == "DELIVERY_STATUS":
            out[f] = EVIDENCE_PARTIAL  # 非法枚举值：填了但不可信
        else:
            # 显式填报（含空值 "无/无变更"）= complete；占位词（UNKNOWN/NOT_RUN…）= partial
            out[f] = EVIDENCE_PARTIAL if _field_filled(v) == EVIDENCE_PARTIAL else EVIDENCE_COMPLETE
    return out


def extract(text: str | None) -> dict:
    """整 turn 文本 → cotyk_delivery_report 结果（纯函数，六态全覆盖）。"""
    if text is None:
        return {
            "parse_status": PARSE_SOURCE_UNAVAILABLE,
            "evidence_status": {f: EVIDENCE_MISSING for f in FIELDS},
            "report_fields": {},
            "raw_excerpt": None,
        }
    if REPORT_BEGIN not in text:
        return {
            "parse_status": PARSE_NOT_FOUND,
            "evidence_status": {f: EVIDENCE_MISSING for f in FIELDS},
            "report_fields": {},
            "raw_excerpt": None,
        }

    blocks: list[dict] = []  # {fields, raw, ok}
    segments = text.split(REPORT_BEGIN)[1:]
    for seg in segments:
        raw_end = seg.find(REPORT_END)
        body = seg[:raw_end] if raw_end >= 0 else seg
        parsed = parse_block(body)
        raw = (REPORT_BEGIN + body + (REPORT_END if raw_end >= 0 else "")).strip()
        if parsed:
            blocks.append({"fields": parsed, "raw": raw, "ok": raw_end >= 0})
        else:
            blocks.append({"fields": None, "raw": raw, "ok": False})

    excerpt = text[:_EXCERPT_MAX]
    ok_blocks = [b for b in blocks if b["fields"]]
    if not ok_blocks:
        # PARSE_FAILED≠无 RCA：保留原文摘录（前 2KB）供 RC-06 二次提取
        return {
            "parse_status": PARSE_FAILED,
            "evidence_status": {f: EVIDENCE_MISSING for f in FIELDS},
            "report_fields": {},
            "raw_excerpt": excerpt,
        }

    primary = ok_blocks[0]
    fields = primary["fields"]
    ev = _evidence_status(fields)
    status = PARSE_FOUND
    if any(v != EVIDENCE_COMPLETE for v in ev.values()):
        status = PARSE_PARTIAL  # 任一字段缺失或仅占位填报
    # CONFLICTED：同 turn 多个报告块且字段矛盾（任一字段值不一致）
    conflicts = []
    for b in ok_blocks[1:]:
        for f in FIELDS:
            if (fields.get(f) or "") != (b["fields"].get(f) or ""):
                conflicts.append({"field": f,
                                  "first": fields.get(f) or "",
                                  "other": b["fields"].get(f) or ""})
    if conflicts:
        status = PARSE_CONFLICTED
    out = {
        "parse_status": status,
        "evidence_status": ev,
        "report_fields": {f: fields.get(f) or "" for f in FIELDS},
        "raw_excerpt": primary["raw"][:_EXCERPT_MAX],
        "blocks_found": len(blocks),
    }
    if conflicts:
        out["conflicts"] = conflicts
    if any(not b["ok"] for b in blocks):
        out["unterminated_blocks"] = sum(1 for b in blocks if not b["ok"])
    return out


# ---------- 桥侧存储（提取结果随 turn 落盘，调度器经端点拉取） ----------

REPORTS_DIR = BRIDGE_DIR / "delivery_reports"


def report_path(session_id: str, turn_id: str) -> "os.PathLike[str]":
    return REPORTS_DIR / f"{session_id}.{turn_id}.json"


def save_report(session_id: str, turn_id: str, result: dict) -> None:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    with open(report_path(session_id, turn_id), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)


def load_report(session_id: str, turn_id: str) -> dict | None:
    try:
        with open(report_path(session_id, turn_id), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
