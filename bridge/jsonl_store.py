"""Claude Code jsonl 会话存储解析（只读）。

目录：~/.claude/projects/<cwd净化>/<session_id>.jsonl
行类型（实测 v2.x）：queue-operation / user / assistant / attachment /
file-history-snapshot / ai-title / last-prompt。
  - user/assistant 行：{uuid, parentUuid, type, message:{role, content[]},
    timestamp, cwd, sessionId, isSidechain}
  - ai-title 行：{aiTitle}；last-prompt 行：{lastPrompt}
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import CLAUDE_PROJECTS


def workspace_id_of(cwd: str) -> str:
    return hashlib.sha1(cwd.encode()).hexdigest()[:12]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _iter_lines(path: Path) -> Iterator[dict]:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def find_session_file(session_id: str) -> Path | None:
    """按文件名全局匹配 <session_id>.jsonl。"""
    if not CLAUDE_PROJECTS.exists():
        return None
    target = f"{session_id}.jsonl"
    for proj in CLAUDE_PROJECTS.iterdir():
        if not proj.is_dir():
            continue
        p = proj / target
        if p.is_file():
            return p
    return None


def session_cwd(session_id: str) -> str:
    """从会话 jsonl 记录里读真实 cwd（meta 缺失时兜底）。

    不能用目录 slug 反解（路径里的 - 会解错，如 kaili-imggen-jobs）；
    jsonl 的 user/assistant 记录自带 cwd 字段，直接读最可靠。
    """
    p = find_session_file(session_id)
    if not p:
        return ""
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for _ in range(30):  # 头 30 行内必有带 cwd 的记录
                line = f.readline()
                if not line:
                    break
                if '"cwd"' not in line:
                    continue
                try:
                    cwd = json.loads(line).get("cwd") or ""
                except json.JSONDecodeError:
                    continue
                if cwd:
                    return cwd
    except OSError:
        pass
    return ""


# 列表扫描缓存：path -> (mtime, size, result)。jsonl 只在有新消息时追加（mtime/size 必变），
# 未变的文件直接复用上次扫描结果——全量扫 1GB 转录要 ~16-31s，app 侧 30s 超时直接报错。
# 持久化到磁盘：bridge 重启后首请求不再冷扫（KeepAlive 重启/崩溃恢复都受益）。
_SCAN_CACHE: dict[str, tuple[float, int, dict]] = {}
_SCAN_CACHE_PATH = Path.home() / ".claude-bridge" / "scan_cache.json"

# 标题首锁（FIX-TITLE-LOCK）：Claude Code 每次 --resume 都会重估并追加 ai-title，
# 桥取"最后一条"导致标题随 resume 漂移且白白跟随 LLM 重估。首锁=第一次拿到的标题锁定，
# 后续 ai-title 变化不再覆盖；用户手动 rename 时更新锁。锁与扫描缓存同目录持久化。
_TITLE_LOCKS: dict[str, str] = {}
_TITLE_LOCKS_PATH = Path.home() / ".claude-bridge" / "title_locks.json"


def _load_title_locks() -> None:
    try:
        raw = json.loads(_TITLE_LOCKS_PATH.read_text(encoding="utf-8"))
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, str):
                _TITLE_LOCKS[k] = v
    except Exception:
        pass


def _save_title_locks() -> None:
    try:
        _TITLE_LOCKS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _TITLE_LOCKS_PATH.with_name(_TITLE_LOCKS_PATH.name + ".tmp")
        tmp.write_text(json.dumps(_TITLE_LOCKS, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_TITLE_LOCKS_PATH)
    except Exception:
        pass


def title_lock_get(session_id: str) -> str:
    return _TITLE_LOCKS.get(session_id, "")


def title_lock_set(session_id: str, title: str) -> None:
    """手动改名/管理入口：写锁、使该会话扫描缓存失效并落盘（下次扫描立即返回新锁值）。"""
    if session_id and title:
        _TITLE_LOCKS[session_id] = title
        for k in list(_SCAN_CACHE.keys()):
            if Path(k).stem == session_id:
                del _SCAN_CACHE[k]
        _save_scan_cache()
        _save_title_locks()


_load_title_locks()


def _load_scan_cache() -> None:
    """启动时从磁盘恢复扫描缓存（损坏/缺失则空缓存起步）。"""
    try:
        raw = json.loads(_SCAN_CACHE_PATH.read_text(encoding="utf-8"))
        for k, v in raw.items():
            if isinstance(v, list) and len(v) == 3 and isinstance(v[2], dict):
                _SCAN_CACHE[k] = (float(v[0]), int(v[1]), v[2])
    except Exception:
        pass


def _save_scan_cache() -> None:
    """list_sessions 完成后落盘（原子写）；文件仅百余条，开销可忽略。"""
    try:
        _SCAN_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        raw = {k: [v[0], v[1], v[2]] for k, v in _SCAN_CACHE.items()}
        tmp = _SCAN_CACHE_PATH.with_name(_SCAN_CACHE_PATH.name + ".tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_SCAN_CACHE_PATH)
    except Exception:
        pass


_load_scan_cache()


def scan_session(path: Path) -> dict | None:
    """扫单个 jsonl 提取列表页字段：title/last_prompt/cwd/updated_at（mtime/size 未变时走缓存）。"""
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    hit = _SCAN_CACHE.get(key)
    if hit is not None and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    result = _scan_session_uncached(path, st)
    if result is not None:
        locked = title_lock_get(path.stem)
        if locked:
            result = dict(result)
            result["title"] = locked  # 首锁生效：忽略 resume 带来的后续 ai-title 漂移
        elif result.get("title"):
            title_lock_set(path.stem, result["title"])  # 首次见到标题即锁定
        _SCAN_CACHE[key] = (st.st_mtime, st.st_size, result)
    return result


def _scan_session_uncached(path: Path, st) -> dict | None:
    session_id = path.stem
    title = ""
    last_prompt = ""
    cwd = ""
    for d in _iter_lines(path):
        t = d.get("type")
        if t == "ai-title" and d.get("aiTitle"):
            title = d["aiTitle"]  # 取最后一条（标题可改）
        elif t == "last-prompt" and d.get("lastPrompt"):
            last_prompt = d["lastPrompt"]
        elif not cwd and d.get("cwd"):
            cwd = d["cwd"]
    if not title and last_prompt:
        title = last_prompt[:50]
    return {
        "id": session_id,
        "title": title,
        "last_prompt": last_prompt,
        "updated_at": _iso(st.st_mtime),
        "mtime": st.st_mtime,
        "cwd": cwd,
        "workspace_id": workspace_id_of(cwd) if cwd else "",
        "size": st.st_size,
    }


def list_sessions() -> list[dict]:
    """全部会话（不含 archived 过滤——由调用方结合 SessionMeta 处理）。
    顺带清理已删除文件的缓存项，完成后落盘持久化。"""
    out = []
    seen = set()
    if not CLAUDE_PROJECTS.exists():
        return out
    for proj in CLAUDE_PROJECTS.iterdir():
        if not proj.is_dir():
            continue
        for f in proj.iterdir():
            if f.suffix != ".jsonl" or not f.is_file():
                continue
            seen.add(str(f))
            s = scan_session(f)
            if s:
                out.append(s)
    # 清理已删除/改名文件的缓存
    for stale in [k for k in _SCAN_CACHE if k not in seen]:
        _SCAN_CACHE.pop(stale, None)
    _save_scan_cache()
    out.sort(key=lambda s: s["mtime"], reverse=True)
    return out


def _normalize_content(content: Any) -> list[dict] | None:
    """user 行 content 可能是纯字符串；统一成块数组。"""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return None


def read_messages(
    session_id: str, page_size: int = 100, before_id: str | None = None
) -> tuple[list[dict], int]:
    """分页读历史。返回 (items 最新在前, 原始条数)。

    原始流含所有 user/assistant 行（含 tool_result-only 的 user 行）——
    与 kimi 服务端语义一致：分页按原始条数，可见性过滤在 app 端。
    """
    path = find_session_file(session_id)
    if not path:
        return [], 0
    records: list[dict] = []
    for d in _iter_lines(path):
        t = d.get("type")
        if t not in ("user", "assistant"):
            continue
        if d.get("isSidechain"):
            continue  # 子 agent 侧链不进主会话历史
        msg = d.get("message") or {}
        content = _normalize_content(msg.get("content"))
        if content is None:
            continue
        # claude 的 base64 image 块 → kimi 的 file 引用块（落 FileCache）
        from . import filecache
        for b in content:
            if b.get("type") == "image":
                src = b.get("source") or {}
                if src.get("type") == "base64":
                    b["source"] = {"kind": "file",
                                   "file_id": filecache.load_or_store_base64(src)}
        records.append(
            {
                "id": d.get("uuid", ""),
                "role": msg.get("role", t),
                "content": content,
                "created_at": d.get("timestamp", ""),
            }
        )
    # before_id 锚点：取它之前（更旧）的一页；缺省取最新一页
    end = len(records)
    if before_id:
        for i, r in enumerate(records):
            if r["id"] == before_id:
                end = i
                break
    page = records[max(0, end - page_size) : end]
    page.reverse()  # API 约定：最新在前
    return page, len(page)


def session_usage(session_id: str) -> tuple[int, int]:
    """(context_tokens, context_limit)。取最后一条 assistant 的 usage 输入侧合计。"""
    path = find_session_file(session_id)
    if not path:
        return 0, 0
    last_usage: dict | None = None
    for d in _iter_lines(path):
        if d.get("type") == "assistant" and not d.get("isSidechain"):
            u = (d.get("message") or {}).get("usage")
            if u:
                last_usage = u
    if not last_usage:
        return 0, 0
    tokens = (
        last_usage.get("input_tokens", 0)
        + last_usage.get("cache_read_input_tokens", 0)
        + last_usage.get("cache_creation_input_tokens", 0)
    )
    return tokens, context_limit()


def context_limit() -> int:
    """CLAUDE_CODE_MAX_CONTEXT_TOKENS（settings.json env），兜底 0（app 自有兜底链）。"""
    try:
        cfg = json.loads(Path(os.path.expanduser("~/.claude/settings.json")).read_text())
        v = (cfg.get("env") or {}).get("CLAUDE_CODE_MAX_CONTEXT_TOKENS", "")
        return int(v) if v else 0
    except (OSError, json.JSONDecodeError, ValueError):
        return 0


def _is_user_prompt(d: dict) -> bool:
    """真实用户 prompt 行（排除 tool_result-only 的 user 行和队列操作）。"""
    if d.get("type") != "user" or d.get("isSidechain"):
        return False
    content = (d.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") in ("text", "image") for b in content)
    return False


def truncate_undo(session_id: str, count: int) -> tuple[bool, str]:
    """`:undo {count}`：截掉末尾 N 条 user prompt 及其后内容。返回 (ok, msg)。

    先备份再截断；调用方必须已停掉该会话进程。
    """
    import shutil
    import time as _time
    path = find_session_file(session_id)
    if not path:
        return False, "session jsonl 不存在"
    raw = path.read_bytes().splitlines(keepends=True)
    # 定位倒数第 N 条 user prompt 的字节行号
    cut_at = -1
    seen = 0
    for i in range(len(raw) - 1, -1, -1):
        try:
            d = json.loads(raw[i])
        except json.JSONDecodeError:
            continue
        if _is_user_prompt(d):
            seen += 1
            if seen == count:
                cut_at = i
                break
    if cut_at < 0:
        return False, "无可 undo（user 消息不足）"  # 对齐 kimi 40911
    shutil.copy2(path, path.with_suffix(f".jsonl.bak-{int(_time.time())}"))
    path.write_bytes(b"".join(raw[:cut_at]))
    return True, f"截断到第 {cut_at} 行（原 {len(raw)} 行）"


def fork_session(session_id: str) -> str | None:
    """`:fork`：克隆 jsonl 到新 uuid（同目录，行内 sessionId 由 claude resume 时自愈），
    返回新 session_id。"""
    import shutil
    import uuid as _uuid
    path = find_session_file(session_id)
    if not path:
        return None
    new_id = str(_uuid.uuid4())
    shutil.copy2(path, path.parent / f"{new_id}.jsonl")
    return new_id
