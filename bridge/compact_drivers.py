"""统一 Compact 驱动分发（P0 Wave 1）。

本阶段只提供分派骨架 + 过渡实现：
- Kimi native：记录 wire.jsonl 起点（inode/offset0）→ 调原生 :compact →
  轮询 wire 增量，凭 full_compaction.begin 后的 complete/cancel 判终态。
  240s 无终态证据 → unknown（绝不假成功）。
- Kimi SDK（bridge_owned）：P0 不执行，返回 driver.capability_unsupported。
- Claude：延续既有一次性 `claude -p /compact`，但 wait_for 完整收集并检查
  returncode（Wave 2 换成原长驻进程栅栏）。
- Codex：延续 backend.compact，wait_for 包裹（Wave 2 换成 item 终态）。

三个 run_* 入口独立可替换（测试 monkeypatch 用）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("uvicorn")

# 测试可 monkeypatch 的节奏参数
_NATIVE_COMPACT_OBSERVE_S = 240.0
_NATIVE_COMPACT_POLL_S = 0.5
_CLAUDE_COMPACT_TIMEOUT_S = 180.0
_CODEX_COMPACT_TIMEOUT_S = 180.0


@dataclass
class CompactOutcome:
    state: str
    error: dict | None = None
    result: dict | None = None


async def _emit_meta(emit, patch: dict) -> None:
    try:
        res = emit("meta", patch)
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        log.debug("compact emit meta failed", exc_info=True)


def _error(code: str, message: str, provider_code: str | None = None) -> dict:
    return {"code": code, "message": message, "providerCode": provider_code}


# ---------- 类型判定 ----------
def describe_driver(session_id: str) -> str:
    """返回 session.status.driver 取值（kimi-native / kimi-sdk-legacy / ...）。"""
    try:
        from . import backend
        if backend.is_kimi():
            from .api_sessions import is_native_session
            return "kimi-native" if is_native_session(session_id) else "kimi-sdk-legacy"
        if backend.is_codex():
            return "codex-app-server"
        return "claude-stream-json"
    except Exception:
        return "unknown"


# ---------- Kimi native 过渡观察器 ----------
def _wire_path_for(session_id: str) -> Path | None:
    try:
        from . import wire_canonical
        return wire_canonical.locate_main_wire(session_id)
    except Exception:
        return None


def _wire_stat(wire: Path) -> tuple[int, int] | None:
    try:
        st = wire.stat()
        return st.st_ino, st.st_size
    except OSError:
        return None


def _read_new_lines(wire: Path, offset: int) -> tuple[list[dict], int]:
    """读 offset 之后的完整行；返回 (events, new_offset)。"""
    try:
        with wire.open("rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    if not data:
        return [], offset
    last_nl = data.rfind(b"\n")
    if last_nl < 0:
        return [], offset  # 行未写完，等下一轮
    chunk = data[: last_nl + 1]
    new_offset = offset + len(chunk)
    events: list[dict] = []
    for raw in chunk.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events, new_offset


def _compaction_result(ev: dict) -> dict:
    """complete 事件 result 归一；未知字段一律 None（绝不猜数）。"""
    merged = ev.get("result")
    merged = merged if isinstance(merged, dict) else ev
    return {
        "tokensBefore": merged.get("tokensBefore"),
        "tokensAfter": merged.get("tokensAfter"),
        "compactedCount": merged.get("compactedCount"),
    }



def _cancel_outcome(ev: dict) -> CompactOutcome:
    err = ev.get("error")
    message = ""
    provider_code = None
    if isinstance(err, dict):
        message = str(err.get("message") or "")
        cause = err.get("cause")
        if isinstance(cause, dict):
            provider_code = cause.get("code")
        provider_code = provider_code or err.get("code")
    elif isinstance(err, str):
        message = err
    if not message:
        return CompactOutcome(state="cancelled")
    return CompactOutcome(
        state="failed",
        error=_error("provider.compaction_failed", message, provider_code))


def _native_error_outcome(exc: Exception) -> CompactOutcome:
    from . import kimi_native_proxy
    parsed = (getattr(exc, "parsed", None) or {}) if isinstance(
        exc, kimi_native_proxy.NativeProxyError) else {}
    msg = str(parsed.get("msg") or getattr(exc, "detail", "") or exc)
    low = msg.lower()
    if "already running" in low or "compaction is already" in low:
        return CompactOutcome("failed", _error("compact.conflict", msg))
    if "no messages" in low or "not enough" in low:
        return CompactOutcome("failed", _error("compact.no_work", msg))
    if "session.occupied" in low or "in use by another client" in low:
        return CompactOutcome("failed", _error("session.occupied", msg))
    if isinstance(exc, kimi_native_proxy.NativeProxyError) and exc.status is None:
        return CompactOutcome("failed", _error(
            "provider.compaction_failed", f"原生服务不可达：{msg}"))
    return CompactOutcome("failed", _error("provider.compaction_failed", msg))


async def run_kimi_native_compact(session_id: str, op: dict, emit) -> CompactOutcome:
    """Wave 1 过渡终态：wire.jsonl offset 增量观察 full_compaction.*。"""
    from . import kimi_native_proxy
    wire = _wire_path_for(session_id)
    stat = _wire_stat(wire) if wire else None
    inode, offset0 = stat if stat else (None, 0)
    await _emit_meta(emit, {
        "driver": "kimi-native",
        "wire_path": str(wire) if wire else None,
        "wire_inode": inode,
        "offset0": offset0,
        "startedAt": time.time(),
    })
    try:
        await asyncio.to_thread(
            kimi_native_proxy.run_session_action, session_id, "compact")
    except Exception as exc:  # NativeProxyError / 网络 / 超时
        return _native_error_outcome(exc)

    if wire is None:
        return CompactOutcome(
            "unknown",
            _error("driver.compact_unconfirmed",
                   "未找到会话 wire.jsonl，无法确认压缩终态"))

    offset = offset0
    deadline = asyncio.get_running_loop().time() + _NATIVE_COMPACT_OBSERVE_S
    seen_begin = False
    while True:
        _evs, offset = _read_new_lines(wire, offset)
        for ev in _evs:
            etype = ev.get("type")
            if etype == "full_compaction.begin":
                if seen_begin:
                    return CompactOutcome(
                        "unknown",
                        _error("driver.compact_unconfirmed",
                               "wire 区间出现第二个 full_compaction.begin，无法配对"))
                seen_begin = True
            elif etype == "full_compaction.complete":
                if not seen_begin:
                    continue
                return CompactOutcome("succeeded", result=_compaction_result(ev))
            elif etype == "full_compaction.cancel":
                if not seen_begin:
                    continue
                return _cancel_outcome(ev)
        # inode 变化或文件被截断 → 无法续读，诚实 unknown
        cur = _wire_stat(wire)
        if cur is not None:
            cur_inode, cur_size = cur
            if inode is not None and cur_inode != inode:
                return CompactOutcome(
                    "unknown",
                    _error("driver.compact_unconfirmed",
                           "wire.jsonl inode 变化，无法续读压缩区间"))
            if cur_size < offset:
                return CompactOutcome(
                    "unknown",
                    _error("driver.compact_unconfirmed",
                           "wire.jsonl 被截断，无法续读压缩区间"))
        now = asyncio.get_running_loop().time()
        if now >= deadline:
            return CompactOutcome(
                "unknown",
                _error("driver.compact_unconfirmed",
                       "压缩终态在观察窗口内未出现"))
        await asyncio.sleep(_NATIVE_COMPACT_POLL_S)


# ---------- Kimi SDK（bridge_owned） ----------
def _sdk_unsupported() -> CompactOutcome:
    return CompactOutcome(
        "failed",
        _error("driver.capability_unsupported",
               "旧版桥内嵌 Kimi 会话不支持可靠压缩，请新建会话或迁移到原生会话"))


# ---------- Claude ----------
async def run_claude_compact(session_id: str, op: dict, emit) -> CompactOutcome:
    from . import jsonl_store
    try:
        has_history = bool(await asyncio.to_thread(
            jsonl_store.find_session_file, session_id))
    except Exception:
        has_history = False
    if not has_history:
        return CompactOutcome(
            "failed", _error("compact.empty_history", "空历史无法 compact"))

    from .claude_proc import CLAUDE_BIN
    from .cred_sync import spawn_cli_env
    try:
        proc = await asyncio.create_subprocess_exec(
            CLAUDE_BIN, "-p", "/compact", "--resume", session_id,
            env=spawn_cli_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
    except Exception as exc:
        return CompactOutcome(
            "failed",
            _error("provider.compaction_failed", f"claude 启动失败：{exc}"))
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=_CLAUDE_COMPACT_TIMEOUT_S)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        return CompactOutcome(
            "unknown",
            _error("driver.compact_unconfirmed",
                   "claude /compact 超时，终态未确认"))
    if proc.returncode != 0:
        detail = (stderr or b"").decode("utf-8", errors="replace").strip()
        if not detail:
            detail = (stdout or b"").decode("utf-8", errors="replace").strip()
        msg = f"claude /compact 退出码 {proc.returncode}"
        if detail:
            msg = f"{msg}: {detail[-500:]}"
        if "Not enough messages" in msg or "No messages to compact" in msg:
            return CompactOutcome("failed", _error("compact.no_work", msg))
        return CompactOutcome(
            "failed", _error("provider.compaction_failed", msg))
    return CompactOutcome("succeeded")


# ---------- Codex ----------
async def run_codex_compact(session_id: str, op: dict, emit) -> CompactOutcome:
    from . import backend
    try:
        await asyncio.wait_for(backend.compact(session_id),
                               timeout=_CODEX_COMPACT_TIMEOUT_S)
    except asyncio.TimeoutError:
        return CompactOutcome(
            "unknown",
            _error("driver.compact_unconfirmed",
                   "codex thread/compact/start 超时，终态未确认"))
    except Exception as exc:
        return CompactOutcome(
            "failed", _error("provider.compaction_failed", str(exc) or repr(exc)))
    return CompactOutcome("succeeded")


# ---------- 统一分派 ----------
async def run_compact_for_session(session_id: str, op: dict, emit) -> CompactOutcome:
    from . import backend
    if backend.is_kimi():
        from .api_sessions import is_native_session
        if not is_native_session(session_id):
            return _sdk_unsupported()
        return await run_kimi_native_compact(session_id, op, emit)
    if backend.is_codex():
        return await run_codex_compact(session_id, op, emit)
    return await run_claude_compact(session_id, op, emit)


def recover_native_compact(record: dict) -> CompactOutcome | None:
    """桥重启后的 Wire-1 过渡恢复：从持久化 offset0/inode 续读本次区间。

    只在能确定配对终态时给出结论；无法确证 → None（OperationManager 会
    将 queued/running 标为 unknown），绝不盲选最近一次 complete。
    """
    meta = record.get("meta") or {}
    wire_path = meta.get("wire_path")
    if not wire_path:
        return None
    wire = Path(wire_path)
    if not wire.is_file():
        return None
    stat = _wire_stat(wire)
    if stat is None:
        return None
    inode, _size = stat
    if meta.get("wire_inode") is not None and inode != meta["wire_inode"]:
        return None
    try:
        offset = int(meta.get("offset0") or 0)
    except (TypeError, ValueError):
        return None
    events, _ = _read_new_lines(wire, offset)
    seen_begin = False
    for ev in events:
        etype = ev.get("type")
        if etype == "full_compaction.begin":
            if seen_begin:
                return None
            seen_begin = True
        elif etype == "full_compaction.complete" and seen_begin:
            return CompactOutcome("succeeded", result=_compaction_result(ev))
        elif etype == "full_compaction.cancel" and seen_begin:
            return _cancel_outcome(ev)
    return None
