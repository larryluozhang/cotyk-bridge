"""kimi 桥会话首条 prompt 前的 memos 回忆注入（ACP/SDK 两路径共用）。

背景：kimi ACP 子进程不触发 SessionStart/UserPromptSubmit hook（实证
$TMPDIR/memos-hook-stdin.jsonl 无 ACP 条目），claude/codex 由 hook 注入的
「记忆速览·memos」对 kimi 桥会话缺失。本模块在桥侧于首条 prompt 转发给
kimi 前同步检索一次并把命中拼成同款「记忆速览·memos」文本块，补齐回忆
上下文。ACP 回退路径（KimiSession）与 SDK 路径（KimiSdkSession）共用此
注入点——两路径都经 api_sessions.send_prompt 汇聚。

契约（对齐 ~/.claude/hooks/memos-sync.mjs 的 searchMemories/emitSearchContext）：
- POST http://192.168.2.146:8000/product/search
- Header: Authorization: Bearer <token>（token 读 ~/.claude/mcp/.memos_token）
- body: {user_id:"daike-user", query, mode:"fast", top_k:6,
         readable_cube_ids:["daike-user","shared","daike"]}
- 超时 8 秒；任何异常/无命中均 fail-open 返回 ""，绝不阻塞或阻断对话。
- 命中按 metadata.relativity 降序取前 6，拼「记忆速览·memos」文本块。
"""
from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path

MEMOS_URL = os.environ.get("MEMOS_URL", "http://192.168.2.146:8000")
MEMOS_USER = os.environ.get("MEMOS_USER", "daike-user")
MEMOS_READ_CUBES = ["daike-user", "shared", "daike"]
MEMOS_TOKEN_PATH = os.environ.get(
    "MEMOS_TOKEN_PATH", str(Path.home() / ".claude" / "mcp" / ".memos_token"))
SEARCH_TIMEOUT_S = float(os.environ.get("MEMOS_RECALL_TIMEOUT_S", "8"))
TOP_K = 6

_HEADER = "【记忆速览·memos】"  # 与 hook 同款锚点，便于 grep 验证

_SEARCH_PATH = "/product/search"


def _read_token() -> str:
    try:
        raw = Path(MEMOS_TOKEN_PATH).read_text(encoding="utf-8").strip()
        return raw or ""
    except OSError:
        return ""


def format_block(hits: list[tuple[float, str, str]]) -> str:
    """命中列表 → 「记忆速览·memos」文本块（与 hook emitSearchContext 同构）。

    hits: [(score, memory_type, memory), ...]，已按 score 降序。
    """
    lines = [f"[{sc:.3f}] ({mtype}) {text}" for sc, mtype, text in hits[:TOP_K]]
    cubes = ",".join(MEMOS_READ_CUBES)
    return (f"\n{_HEADER} 以下为与本任务相关的历史记忆（来自 memos：{cubes}）：\n"
            + "\n".join(lines)
            + f"\n{_HEADER} 结束。请优先参考以上记忆再继续。")


def parse_hits(doc: dict) -> list[tuple[float, str, str]]:
    """遍历 /product/search 响应，抽取带正 relativity 分数的命中。

    与 hook searchMemories 同口径：递归 walk data，凡含 memory+id 且
    metadata.relativity>0 即入列，按 score 降序返回。
    """
    hits: list[tuple[float, str, str]] = []
    seen: set[str] = set()

    def walk(obj) -> None:
        if isinstance(obj, list):
            for it in obj:
                walk(it)
        elif isinstance(obj, dict):
            mem = obj.get("memory")
            mid = obj.get("id")
            if isinstance(mem, str) and mid and mid not in seen:
                seen.add(mid)
                md = obj.get("metadata") or {}
                sc = md.get("relativity")
                if isinstance(sc, (int, float)) and sc > 0:
                    hits.append((float(sc),
                                 str(md.get("memory_type") or "text"), mem))
            for v in obj.values():
                walk(v)

    walk(doc.get("data") or {})
    hits.sort(key=lambda t: t[0], reverse=True)
    return hits


def _search(query: str) -> str:
    """同步检索 memos 并把命中拼成「记忆速览·memos」文本；fail-open 返回 ""。"""
    if not query or len(query.strip()) < 5:
        return ""
    token = _read_token()
    payload = json.dumps({
        "user_id": MEMOS_USER,
        "query": query,
        "mode": "fast",
        "top_k": TOP_K,
        "readable_cube_ids": MEMOS_READ_CUBES,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        MEMOS_URL + _SEARCH_PATH, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=SEARCH_TIMEOUT_S) as resp:
            body = resp.read()
        doc = json.loads(body.decode("utf-8"))
    except Exception:
        return ""
    hits = parse_hits(doc)
    if not hits:
        return ""
    return format_block(hits)


def recall_block(query: str) -> str:
    """给首条 prompt 拼注入文本；失败/无命中返回 ""（fail-open）。"""
    return _search(query)
