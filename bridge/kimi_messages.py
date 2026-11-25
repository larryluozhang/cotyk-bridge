"""FIX-8：kimi CLI wire.jsonl 解析——桥档案消息历史可读。

kimi 桥会话由 ACP 子进程自存，CLI 侧结构（实测）：
~/.kimi-code/sessions/wd_<wsid>_<hash>/session_<uuid>/agents/main/wire.jsonl
多行 JSON，type 含 metadata / context.append_message(user|assistant) /
context.append_loop_event(tool.call 等) / usage.record 等。

本模块只读翻译：提取可见消息序列（user/assistant），工具调用与结果折叠为
单行摘要；分页语义与 jsonl_store.read_messages 一致（最新在前 + 原始条数）。
单行坏 JSON 跳过，不抛错。

canonical 归一（2026-11-25 A 正典版）：native 方言 wire 统一走
bridge/wire_canonical（WireHistory.kt 语义移植，桥侧唯一 canonical
格式出口）；本模块只服务 SDK 方言行（SDK 桥会话 wire 的兼容路径）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from . import wire_canonical as _wire_canonical
except ImportError:  # 裸模块导入（tests/test_kimi_messages.py sys.path 直插 bridge/）
    import wire_canonical as _wire_canonical

# 搜索根：测试 monkeypatch 此变量指向临时目录
SESSIONS_ROOT = Path.home() / ".kimi-code" / "sessions"

_TZ8 = timezone(timedelta(hours=8))  # 展示时间统一北京时间
_TRUNC = 120


def find_wire(meta_ws_id: str, session_id: str = "") -> Path | None:
    """按桥 meta 的 ws_id 找 CLI 侧 wire.jsonl；多个取 mtime 最新；找不到返 None。
    FIX-20261121-12：桥外创建的会话（原生 CLI 直建，无桥 meta/ws_id）此前直接
    None → 历史恒空 → 界面只剩 WS 实时帧（用户报"前后混在一起"根因）。现无
    ws_id 时按会话 id 直扫兜底。"""
    pats = []
    if meta_ws_id:
        pats.append(f"wd_{meta_ws_id}_*/session_*/agents/main/wire.jsonl")
    elif session_id:
        sid = session_id.removeprefix("session_")
        pats.append(f"*/session_{sid}/agents/main/wire.jsonl")
        pats.append(f"*/session_{session_id}/agents/main/wire.jsonl")
    for pat in pats:
        try:
            candidates = sorted(
                SESSIONS_ROOT.glob(pat),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            continue
        if candidates:
            return candidates[0]
    return None


def _iso(ms: object) -> str:
    """wire 行 time 为 epoch 毫秒；异常时返空串（调用方按行号序兜底）。"""
    try:
        return datetime.fromtimestamp(float(ms) / 1000, _TZ8).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _block_text(blocks: object) -> str:
    """content 块数组 → 文本（text 块拼接；非 dict 块忽略）。"""
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ""
    parts = []
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
            parts.append(str(b["text"]))
    return "\n".join(parts)


def _has_tool_result(blocks: object) -> bool:
    if not isinstance(blocks, list):
        return False
    return any(
        isinstance(b, dict) and b.get("type") in ("tool_result", "toolResult")
        for b in blocks
    )


def _truncate(text: str, limit: int = _TRUNC) -> str:
    text = text.replace("\n", " ").strip()
    return text[:limit]


def _new_item(lineno: int, role: str, text: str, created_at: str) -> dict:
    return {"id": str(lineno), "role": role, "text": text,
            "created_at": created_at}


def _attach_tool_line(items: list[dict], lineno: int, text: str,
                      created_at: str) -> None:
    """工具行折叠进最近一条 assistant；没有则独立成一条（保持顺序）。"""
    if items and items[-1]["role"] == "assistant":
        prev = items[-1]["text"]
        if text not in prev:  # 同一调用可能既在 toolCalls 又有 loop 事件，去重
            items[-1]["text"] = (prev + "\n" + text).strip("\n")
        return
    items.append(_new_item(lineno, "assistant", text, created_at))


def _append_message(d: dict, lineno: int, items: list[dict]) -> None:
    msg = d.get("message") or {}
    role = msg.get("role", "")
    content = msg.get("content")
    created_at = _iso(d.get("time"))
    origin = msg.get("origin") or {}

    if _has_tool_result(content) or origin.get("kind") == "tool_result":
        # tool.result 以 user 角色回填：折叠为单行摘要，不展开全文
        result_text = ""
        for b in content or []:
            if isinstance(b, dict) and b.get("type") in ("tool_result", "toolResult"):
                inner = b.get("content")
                result_text = _block_text(inner) if not isinstance(inner, str) else inner
                break
        _attach_tool_line(items, lineno,
                          f"[工具结果] {_truncate(result_text) or '（空）'}",
                          created_at)
        return

    if role == "user":
        if origin.get("kind") == "injection":
            return  # 系统注入（date_change 等）不进可见历史
        text = _block_text(content)
        if text:
            items.append(_new_item(lineno, "user", text, created_at))
        return

    if role == "assistant":
        lines = []
        think_parts, text_parts = [], []
        for b in content or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "think" and b.get("think"):
                think_parts.append(str(b["think"]))
            elif b.get("type") == "text" and b.get("text"):
                text_parts.append(str(b["text"]))
        if think_parts:
            lines.append("[思考] " + _truncate("\n".join(think_parts), 200))
        if text_parts:
            lines.append("\n".join(text_parts))
        for tc in msg.get("toolCalls") or []:
            if not isinstance(tc, dict):
                continue
            name = tc.get("name") or tc.get("function", {}).get("name") or "?"
            args = tc.get("args") or tc.get("arguments") or {}
            summary = args if isinstance(args, str) else json.dumps(
                args, ensure_ascii=False)
            lines.append(f"[工具] {name}: {_truncate(summary)}")
        if lines:
            items.append(_new_item(lineno, "assistant", "\n".join(lines),
                                   created_at))


def parse_wire(path: Path) -> list[dict]:
    """wire.jsonl → 可见消息序列（旧→新）。id 为行号；坏行跳过。"""
    items: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(d, dict):
                    continue
                t = d.get("type", "")
                if t == "context.append_message":
                    _append_message(d, lineno, items)
                elif t == "context.append_loop_event":
                    ev = d.get("event") or {}
                    et = ev.get("type")
                    created_at = _iso(d.get("time"))
                    if et == "tool.call":
                        name = ev.get("name", "?")
                        args = ev.get("args") or {}
                        summary = args if isinstance(args, str) else json.dumps(
                            args, ensure_ascii=False)
                        _attach_tool_line(
                            items, lineno,
                            f"[工具] {name}: {_truncate(summary)}", created_at)
                    elif et == "tool.result":
                        out = ev.get("output") or ev.get("result") or ""
                        if not isinstance(out, str):
                            out = json.dumps(out, ensure_ascii=False)
                        _attach_tool_line(
                            items, lineno,
                            f"[工具结果] {_truncate(out) or '（空）'}",
                            created_at)
    except OSError:
        return []
    return items


def read_page(items: list[dict], page_size: int = 100,
              before_id: str | None = None) -> tuple[list[dict], int]:
    """分页：返回 (最新在前的一页, 原始条数)，语义对齐 jsonl_store.read_messages。

    before_id 为消息 id（行号）：取它之前（更旧）的一页；缺省取最新一页。
    """
    end = len(items)
    if before_id:
        for i, it in enumerate(items):
            if it["id"] == str(before_id):
                end = i
                break
    page = items[max(0, end - page_size):end]
    page.reverse()
    return page, len(page)


def read_messages(session_id: str, page_size: int = 100,
                  before_id: str | None = None) -> tuple[list[ dict], int]:
    """桥会话 id → meta.ws_id → wire.jsonl → 分页。读不到优雅降级 ([], 0)。"""
    try:
        from . import session_meta
        ws_id = session_meta.get(session_id).get("ws_id", "")
    except Exception:
        return [], 0
    path = find_wire(ws_id, session_id)
    if path is None:
        return [], 0
    if _wire_canonical.looks_native(path):
        # native 方言：canonical 解析（WireHistory 语义），记录结构不变
        return _wire_canonical.read_page(
            _wire_canonical.parse_native_wire(path), page_size, before_id)
    return read_page(parse_wire(path), page_size, before_id)
