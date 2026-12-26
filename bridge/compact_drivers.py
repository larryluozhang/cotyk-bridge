"""统一 Compact 驱动分发（P0 Wave 1）。

本阶段只提供分派骨架 + 过渡实现：
- Kimi native：记录 wire.jsonl 起点（inode/offset0）→ 调原生 :compact →
  轮询 wire 增量，凭 full_compaction.begin 后的 complete/cancel 判终态。
  240s 无终态证据 → unknown（绝不假成功）。
- Kimi SDK（bridge_owned）：P0 不执行，返回 driver.capability_unsupported。
- Claude：在原长驻 `ClaudeSession` 进程内按 FIFO 发 `/compact`，单 reader 分发到
  ClaudeCompactCollector，凭 compact_result/compact_boundary + result 栅栏判终态。
- Codex：调 `thread/compact/start`（不吞异常）并等待 `contextCompaction` item 真实终态。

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
_KIMI_COMPACT_TIMEOUT_S = 240.0
_KIMI_SUBMIT_UNCERTAIN_WINDOW_S = 60.0
_COMPACT_CONVERGE_WINDOW_S = 2.0
_CANCEL_WINDOW_S = 2.0
_UNCERTAIN_SUBMIT_WINDOW_S = 60.0
_CLAUDE_COMPACT_TIMEOUT_S = 180.0
_CODEX_COMPACT_TIMEOUT_S = 240.0


@dataclass
class CompactOutcome:
    state: str
    error: dict | None = None
    result: dict | None = None

    def __getitem__(self, key: str):
        if key == "state":
            return self.state
        if key == "error":
            return self.error
        if key == "result":
            return self.result
        raise KeyError(key)

    def get(self, key: str, default=None):
        try:
            return self[key]
        except KeyError:
            return default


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
        from . import driver_router, session_meta
        bound = str(session_meta.get(session_id).get("driver") or "")
        if bound:
            return bound
        inferred = driver_router.resolve_driver_id(session_id)
        if inferred:
            return inferred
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
    if not isinstance(parsed, dict):
        parsed = {}
    msg = str(parsed.get("msg") or parsed.get("message")
              or getattr(exc, "detail", "") or exc or "")
    code = parsed.get("code")
    return _native_reject_outcome(code, msg, exc)


def _native_reject_outcome(code, msg: str, exc: Exception | None = None) -> CompactOutcome:
    msg = str(msg or "")
    low = msg.lower()
    if "no messages to compact" in low or "not enough messages to compact" in low:
        return CompactOutcome("failed", _error("compact.no_work", msg))
    if "already running" in low or "compaction is already" in low:
        return CompactOutcome("failed", _error("compact.conflict", msg))
    if (code in (40931, 40932) or "session.occupied" in low
            or "occupied" in low or "in use by another client" in low):
        return CompactOutcome("failed", _error("session.occupied", msg))
    if code == 40901:
        return CompactOutcome("failed", _error("session.busy", msg))
    if code == 40910 and "no messages" in low:
        return CompactOutcome("failed", _error("compact.no_work", msg))
    return CompactOutcome(
        "failed",
        _error("provider.compaction_failed", msg or "compact rejected"))


def _item_from_event(ev: dict) -> dict | None:
    if not isinstance(ev, dict):
        return None
    it = ev.get("item")
    if isinstance(it, dict):
        return it
    if ev.get("kind") == "compaction" or (ev.get("type") == "system" and ev.get("kind")):
        return ev
    return None


def _item_error_parts(it: dict) -> tuple[str, str | None]:
    err = it.get("error")
    msg = ""
    pcode = None
    if isinstance(err, dict):
        msg = str(err.get("message") or err.get("msg") or "").strip()
        pcode = err.get("code") or err.get("providerCode") or None
        if not pcode and isinstance(err.get("cause"), dict):
            pcode = err["cause"].get("code")
    elif isinstance(err, str):
        msg = err.strip()
    if not msg:
        msg = str(it.get("outcome") or "compaction failed")
    return msg, (str(pcode) if pcode else None)


def _parse_ts(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        v = float(value)
        return v / 1000.0 if v > 1e11 else v
    if isinstance(value, str) and value.strip():
        from datetime import datetime, timezone
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _collect_turn_item_ids(turns) -> set[str]:
    ids: set[str] = set()
    if isinstance(turns, dict):
        turns = turns.get("turns") or []
    if not isinstance(turns, list):
        return ids
    for t in turns:
        if not isinstance(t, dict):
            continue
        items = t.get("items")
        if items is None and t.get("kind") == "compaction":
            items = [t]
        for it in items or []:
            if isinstance(it, dict) and it.get("kind") == "compaction":
                iid = it.get("item_id") or it.get("id")
                if iid:
                    ids.add(str(iid))
    return ids


async def _set_compact_progress(op: dict, state: str, emit, meta: dict) -> None:
    op_id = op.get("operation_id") if isinstance(op, dict) else None
    cur_state = op.get("state") if isinstance(op, dict) else None
    updated = False
    if op_id:
        try:
            from . import operation_manager
            mgr = operation_manager.op_manager
            cur = mgr.get_operation(op_id) or {}
            cur_state = cur.get("state", cur_state)
            await mgr.update_state(op_id, state, meta_patch=dict(meta))
            updated = True
        except Exception:
            updated = False
    if isinstance(op, dict) and not updated:
        op["meta"] = {**(op.get("meta") or {}), **meta}
    if not updated and op_id:
        try:
            from . import operation_manager
            mgr = operation_manager.op_manager
            if mgr.get_operation(op_id) is not None:
                await mgr.patch_meta(op_id, {**meta, "nativeState": state})
                updated = True
        except Exception:
            pass
    if emit is not None and (not updated or state == "queued"):
        await _emit_meta(emit, dict(meta) if updated else {**meta, "nativeState": state})


async def run_kimi_native_compact(session_id: str, op: dict,
                                  emit=None) -> CompactOutcome:
    """Kimi native 压缩终态 Driver：WS 结构化事件为主 + wire.jsonl 增量兜底。

    保持 W1 三参数签名 ``(session_id, op, emit)``（emit 可空）。
    """
    from . import kimi_native_proxy, kimi_native_ws
    from . import native_turn_events as nte

    op = op if isinstance(op, dict) else {}
    op_meta = op.get("meta") if isinstance(op.get("meta"), dict) else {}

    try:
        kimi_native_ws.ensure_subscribed(session_id)
    except Exception:
        log.debug("ensure_subscribed failed for %s", session_id, exc_info=True)

    # 1) 基线：WS 缓存 + list_turns + wire (inode, offset0)
    baseline_ids: set[str] = set()
    try:
        for it in kimi_native_ws.get_cached_compaction_items(session_id) or []:
            iid = it.get("item_id") or it.get("id") if isinstance(it, dict) else None
            if iid:
                baseline_ids.add(str(iid))
    except Exception:
        pass
    try:
        turns = await asyncio.wait_for(
            asyncio.to_thread(kimi_native_proxy.list_turns, session_id),
            timeout=3.0)
        baseline_ids.update(_collect_turn_item_ids(turns))
    except Exception:
        log.debug("list_turns baseline unavailable for %s", session_id)

    wire = _wire_path_for(session_id)
    stat = _wire_stat(wire) if wire else None
    inode, offset0 = stat if stat else (None, 0)
    started_at = time.time()
    wire_offset = offset0

    base_meta = {
        "driver": "kimi-native",
        "wire_path": str(wire) if wire else None,
        "wire_inode": inode,
        "offset0": offset0,
        "startedAt": started_at,
        "baseline_item_ids": sorted(baseline_ids),
    }
    await _emit_meta(emit, base_meta)

    # 先订阅事件队列再发起压缩，避免提交与订阅之间漏帧
    q = None
    try:
        q = kimi_native_ws.subscribe_compact_events(session_id)
    except Exception:
        q = None

    async def _cleanup_queue() -> None:
        if q is not None:
            try:
                kimi_native_ws.unsubscribe_compact_events(session_id, q)
            except Exception:
                pass

    # 2) 发起压缩
    prompt_id = op.get("operation_id") or op_meta.get("operation_id")
    payload: dict = {}
    if prompt_id:
        payload["prompt_id"] = str(prompt_id)
    instruction = op_meta.get("instruction") or op.get("instruction")
    if isinstance(instruction, str) and instruction.strip():
        payload["instruction"] = instruction

    submit_uncertain = False
    in_queue = False
    native_prompt_id = None
    try:
        if payload:
            try:
                res = await asyncio.to_thread(
                    kimi_native_proxy.run_session_action,
                    session_id, "compact", payload)
            except TypeError:
                res = await asyncio.to_thread(
                    kimi_native_proxy.run_session_action,
                    session_id, "compact")
        else:
            res = await asyncio.to_thread(
                kimi_native_proxy.run_session_action, session_id, "compact")
        parsed = res[1] if isinstance(res, tuple) and len(res) > 1 else (
            res if isinstance(res, dict) else {})
        if not isinstance(parsed, dict):
            parsed = {}
        code = parsed.get("code", 0)
        if code not in (0, None):
            msg = str(parsed.get("msg") or parsed.get("message") or "")
            return _native_reject_outcome(code, msg)
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        native_prompt_id = data.get("prompt_id")
        if data.get("accepted_as") == "queue":
            in_queue = True
            target_state = "queued"
            meta_patch = {
                "in_queue": True,
                "native_prompt_id": native_prompt_id,
                "accepted_as": "queue",
            }
        else:
            target_state = "running"
            meta_patch = {
                "in_queue": False,
                "native_prompt_id": native_prompt_id,
                "accepted_as": data.get("accepted_as") or "compact",
            }
        await _set_compact_progress(op, target_state, emit, meta_patch)
    except Exception as exc:  # noqa: BLE001
        from . import kimi_native_proxy as knp
        parsed = getattr(exc, "parsed", None) if isinstance(
            exc, knp.NativeProxyError) else None
        if isinstance(exc, knp.NativeProxyError) and exc.status is None and not (
                isinstance(parsed, dict) and parsed.get("code") not in (0, None)):
            submit_uncertain = True
            await _emit_meta(emit, {"submit_uncertain": True, "in_queue": False})
        elif isinstance(parsed, dict) and parsed:
            msg = str(parsed.get("msg") or getattr(exc, "detail", "") or exc)
            return _native_reject_outcome(parsed.get("code"), msg, exc)
        elif isinstance(exc, knp.NativeProxyError):
            return _native_error_outcome(exc)
        else:
            msg = str(exc or "compact submit failed")
            return CompactOutcome("failed", _error("provider.compaction_failed", msg))

    # 3) 并发观察 WS 事件 + wire 增量
    loop = asyncio.get_running_loop()
    timeout_s = min(float(_KIMI_COMPACT_TIMEOUT_S),
                    float(_NATIVE_COMPACT_OBSERVE_S))
    deadline = loop.time() + timeout_s
    uncertain_deadline = started_at + min(
        float(_KIMI_SUBMIT_UNCERTAIN_WINDOW_S),
        float(_UNCERTAIN_SUBMIT_WINDOW_S))
    window_s = min(float(_COMPACT_CONVERGE_WINDOW_S), float(_CANCEL_WINDOW_S))

    begin_seen = False
    begin_seen_at: float | None = None
    saw_pending_nonempty = False
    seen_agent_frame = False
    saw_compacting_true = False
    prev_agent_compacting: bool | None = None
    cancel_notice_at: float | None = None
    cancel_source: str | None = None
    pending_cleared_at: float | None = None
    wire_inconsistent = False
    ended_items: dict[str, tuple[dict, float]] = {}
    new_running_ids: set[str] = set()
    error_notices: list[tuple[float, dict]] = []

    def _item_is_new(it: dict, from_snapshot: bool, ev_recv: float) -> bool:
        iid = it.get("item_id") or it.get("id")
        if iid is not None and str(iid) in baseline_ids:
            return False
        if from_snapshot:
            cts = _parse_ts(it.get("created_at"))
            if cts is not None and cts < started_at - 5.0:
                return False
        return True

    def _ingest_ws_event(ev: dict) -> None:
        nonlocal begin_seen, begin_seen_at, saw_pending_nonempty
        nonlocal cancel_notice_at, cancel_source, pending_cleared_at, seen_agent_frame
        nonlocal saw_compacting_true, prev_agent_compacting
        if not isinstance(ev, dict):
            return
        recv = float(ev.get("received_at") or time.time())
        if recv < started_at - 0.2:
            return
        ev_type = ev.get("event_type")
        if ev_type == "agent" or ev.get("type") == "agent":
            seen_agent_frame = True
            data = ev.get("data") if isinstance(ev.get("data"), dict) else ev
            compacting = bool(data.get("compacting", ev.get("compacting", False)))
            pending = data.get("pending_compaction",
                               ev.get("pending_compaction"))
            if isinstance(pending, dict) and pending:
                saw_pending_nonempty = True
                pending_cleared_at = None
            if compacting:
                if not begin_seen:
                    begin_seen_at = recv
                begin_seen = True
                saw_compacting_true = True
                prev_agent_compacting = True
                pending_cleared_at = None
            else:
                if (prev_agent_compacting is True and saw_compacting_true
                        and cancel_notice_at is None and not ended_items):
                    cancel_notice_at = recv
                    cancel_source = "agent_idle"
                prev_agent_compacting = False
                if in_queue and not begin_seen and not pending:
                    if pending_cleared_at is None:
                        pending_cleared_at = recv
            return

        if ev_type == "item" or "item" in ev or ev.get("kind") == "compaction":
            it = _item_from_event(ev)
            if not it or it.get("kind") != "compaction":
                return
            from_snap = bool(ev.get("from_snapshot"))
            if not _item_is_new(it, from_snap, recv):
                return
            iid = str(it.get("item_id") or it.get("id") or f"_anon_{id(it)}")
            status = it.get("status")
            outcome = it.get("outcome")
            if status == "running" or (not outcome and status != "ended"):
                new_running_ids.add(iid)
                if not begin_seen:
                    begin_seen_at = recv
                begin_seen = True
                return
            if status == "ended" or outcome:
                ended_items[iid] = (it, recv)
            return

        if ev_type == "notice" or "notice" in ev:
            notice = ev.get("notice") if isinstance(ev.get("notice"), dict) else ev
            ncode = notice.get("code")
            level = notice.get("level")
            if ncode == "compaction.cancelled":
                if cancel_notice_at is None:
                    cancel_notice_at = recv
                    cancel_source = "notice"
            elif level == "error":
                title = str(notice.get("title") or notice.get("detail") or "").strip()
                if title:
                    error_notices.append((recv, notice))
            return

    def _drain_queue() -> None:
        if q is None:
            return
        while True:
            try:
                ev = q.get_nowait()
            except asyncio.QueueEmpty:
                break
            except Exception:
                break
            _ingest_ws_event(ev)

    # 若订阅前已有基线后立刻到达的缓存事件（极少见），只补 WS 缓存的 agent 状态
    try:
        _ingest_ws_event_now = kimi_native_ws.get_agent_state(session_id)
        # 不直接用缓存 compacting=False 推断排队取消，只缓存 pending/compacting True 证据
        if isinstance(_ingest_ws_event_now, dict) and _ingest_ws_event_now.get("compacting"):
            begin_seen = True
            begin_seen_at = started_at
    except Exception:
        pass

    wire_records: list[dict] = []
    last_wire_poll = 0.0

    def _poll_wire() -> None:
        nonlocal wire_offset, wire_inconsistent, begin_seen, begin_seen_at
        nonlocal cancel_notice_at, cancel_source
        nonlocal last_wire_poll
        if wire is None:
            last_wire_poll = loop.time()
            return
        win = nte.read_compaction_window(wire, wire_offset, inode)
        wire_offset = int(win.get("next_offset") or wire_offset)
        if win.get("inconsistent"):
            wire_inconsistent = True
            return
        recs = win.get("records") or []
        if recs:
            wire_records.extend(recs)
            for r in recs:
                rt = r.get("type")
                if rt == "full_compaction.begin":
                    if not begin_seen:
                        begin_seen_at = time.time()
                    begin_seen = True
            # 增量 wire 直接评估「本次新增片段」配对
            ev = nte.evaluate_compact_records(wire_records)
            if ev.get("state") == "failed":
                # wire 带 error 的 cancel 是明确失败证据（立即存为 error_notices 供统一裁决）
                err = ev.get("error") or {}
                error_notices.append((
                    time.time(),
                    {"level": "error", "title": err.get("message") or "",
                     "code": err.get("providerCode") or "compaction.failed",
                     "_from_wire": True}))
            elif ev.get("state") == "cancelled":
                if cancel_notice_at is None:
                    cancel_notice_at = time.time()
                    cancel_source = "wire"

    def _find_failed_evidence() -> CompactOutcome | None:
        # 优先取 failed/interrupted item 的 error.message（最干净）
        for iid, (it, rtime) in list(ended_items.items()):
            outcome = it.get("outcome")
            if outcome in ("failed", "interrupted") or (it.get("error") and outcome != "completed"):
                msg, pcode = _item_error_parts(it)
                if not pcode:
                    for rtime2, n in error_notices:
                        if abs(rtime2 - rtime) <= window_s and n.get("code"):
                            pcode = str(n.get("code"))
                            break
                return CompactOutcome("failed", _error("provider.compaction_failed", msg, pcode))
        if error_notices:
            # 优先非 compaction.cancelled 的真实 error notice
            cand = [n for _, n in error_notices if n.get("code") != "compaction.cancelled"]
            use = cand[-1] if cand else error_notices[-1][1]
            title = str(use.get("title") or use.get("detail") or "compaction failed")
            pcode = use.get("code")
            return CompactOutcome(
                "failed",
                _error("provider.compaction_failed", title,
                       str(pcode) if pcode else None))
        return None

    def _check_cancel_window(now: float) -> CompactOutcome | None:
        nonlocal pending_cleared_at
        if cancel_notice_at is not None and (now - cancel_notice_at) >= window_s:
            msg = ("压缩已取消" if cancel_source != "wire" else "Compaction cancelled")
            return CompactOutcome("cancelled", _error("operation.cancelled", msg))
        if (in_queue and not begin_seen and pending_cleared_at is not None
                and (now - pending_cleared_at) >= window_s):
            return CompactOutcome(
                "cancelled",
                _error("operation.cancelled", "排队中的压缩已取消或被自动压缩合并跳过"))
        return None

    try:
        # 先用基线后已到达但尚未消费的队列事件初始化
        _drain_queue()
        while True:
            _drain_queue()
            now_wall = time.time()
            now_loop = loop.time()

            # 1) 成功：基线外新 ended item outcome=completed（立即裁决）
            completed_items = [
                (it, t) for _, (it, t) in ended_items.items()
                if it.get("outcome") == "completed"
                and not (it.get("status") and it.get("status") != "ended")
            ]
            distinct_new_ids = set(ended_items.keys())
            if len(distinct_new_ids) >= 2 and len(completed_items) >= 1:
                outcomes = {(it.get("outcome") or "") for it, _ in
                            (ended_items[k] for k in distinct_new_ids)}
                if len(outcomes) > 1:
                    return CompactOutcome(
                        "unknown",
                        _error("compact.pairing_ambiguous",
                               "同一观察窗口出现多个不同新压缩结果，无法确认归属"))
            if completed_items:
                # 若也有同时到达的明确 error notice / failed item（前序残留过滤后），先检查
                completed_items.sort(key=lambda x: x[1])
                it = completed_items[-1][0]
                if it.get("tokens_after") is not None and isinstance(
                        it.get("tokens_after"), int) and it["tokens_after"] > 0:
                    await _emit_meta(emit, {"contextTokens": it["tokens_after"]})
                return CompactOutcome("succeeded", result={
                    "tokensBefore": it.get("tokens_before"),
                    "tokensAfter": it.get("tokens_after"),
                    "compactedCount": it.get("compacted_count"),
                })

            # 2) 失败：failed item / error notice / wire cancel error
            fail = _find_failed_evidence()
            if fail is not None:
                # 若是孤立的 error notice 且刚到达不足极短窗口，立即判 failed（error 证据已明确）
                return fail

            # 3) wire 评估（兜底成功 / 歧义）
            if wire_records:
                wev = nte.evaluate_compact_records(wire_records)
                wstate = wev.get("state")
                if wstate == "succeeded" and not error_notices:
                    return CompactOutcome("succeeded", result=wev.get("result"))
                if wstate == "pairing_ambiguous" and not kimi_native_ws.is_ws_connected():
                    return CompactOutcome(
                        "unknown",
                        wev.get("error") or _error(
                            "compact.pairing_ambiguous", "wire 压缩配对歧义"))

            # 4) 取消汇聚窗口（2.0s 无 error 才判 cancelled）
            c_out = _check_cancel_window(now_wall)
            if c_out is not None:
                return c_out

            # 5) wire 不一致且 WS 不可用 → unknown
            if wire_inconsistent and not kimi_native_ws.is_ws_connected():
                return CompactOutcome(
                    "unknown",
                    _error("compact.pairing_ambiguous",
                           "wire.jsonl inode 变化或被截断，且原生 WS 不可用，无法确认终态"))

            # 6) submit 网络不确定 60s 无任何 begin/compacting/item 证据 → unknown
            if submit_uncertain and not begin_seen and not ended_items and now_wall >= uncertain_deadline:
                return CompactOutcome(
                    "unknown",
                    _error("compact.unknown_timeout",
                           "原生压缩提交超时且 60s 内未观察到压缩开始证据"))

            # 7) 总超时
            if now_loop >= deadline:
                return CompactOutcome(
                    "unknown",
                    _error("compact.unknown_timeout",
                           "压缩终态在观察窗口内未出现（超时）"))

            # 定期读取 wire 增量
            poll_interval = min(_NATIVE_COMPACT_POLL_S, 0.5)
            if now_loop - last_wire_poll >= poll_interval:
                _poll_wire()
                last_wire_poll = now_loop

            # 睡眠至下次需要唤醒的时刻（事件到达可提前唤醒）
            sleep_s = max(0.01, min(poll_interval, deadline - loop.time()))
            if cancel_notice_at is not None:
                rem_w = window_s - (time.time() - cancel_notice_at)
                sleep_s = min(sleep_s, max(0.01, rem_w))
            if pending_cleared_at is not None and not begin_seen:
                rem_p = window_s - (time.time() - pending_cleared_at)
                sleep_s = min(sleep_s, max(0.01, rem_p))
            if submit_uncertain and not begin_seen:
                rem_u = uncertain_deadline - time.time()
                sleep_s = min(sleep_s, max(0.01, rem_u))

            if q is not None:
                getter = asyncio.create_task(q.get())
                try:
                    done, pending = await asyncio.wait(
                        {getter}, timeout=sleep_s,
                        return_when=asyncio.FIRST_COMPLETED)
                    if getter in done:
                        try:
                            ev = getter.result()
                            _ingest_ws_event(ev)
                            _drain_queue()
                        except Exception:
                            pass
                    else:
                        getter.cancel()
                        try:
                            await getter
                        except (asyncio.CancelledError, Exception):
                            pass
                finally:
                    if not getter.done():
                        getter.cancel()
            else:
                await asyncio.sleep(sleep_s)
    finally:
        await _cleanup_queue()


async def recover_kimi_native_compact_async(record: dict) -> CompactOutcome:
    return recover_kimi_native_compact(record)


def recover_kimi_native_compact(record: dict) -> CompactOutcome:
    """桥重启恢复 native compact：WS 缓存/snapshot item + wire offset0 增量取证。

    仅在可确证 completed/failed 时改判对应终态；其余保守 unknown
    （accepted 未起跑且无证据 → failed(operation.interrupted)），绝不假成功。
    """
    from . import native_turn_events as nte, kimi_native_ws
    record = record if isinstance(record, dict) else {}
    meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
    cur_state = record.get("state") or "running"

    baseline_ids = set(str(x) for x in (meta.get("baseline_item_ids") or []))
    started_at = float(meta.get("startedAt") or meta.get("started_at") or 0.0)
    sid = record.get("session_id") or record.get("sessionId") or ""

    # 1) WS 已缓存的 compaction item（turns 快照/增量 item）
    new_items: list[dict] = []
    if sid:
        try:
            for it in kimi_native_ws.get_cached_compaction_items(sid):
                iid = str(it.get("item_id") or it.get("id") or "")
                if not iid or iid in baseline_ids:
                    continue
                cts = _parse_ts(it.get("created_at"))
                if started_at and cts is not None and cts < started_at - 5.0:
                    continue
                new_items.append(it)
        except Exception:
            pass
        try:
            for ev in kimi_native_ws.get_recent_events(sid):
                if ev.get("event_type") == "item" and float(
                        ev.get("received_at") or 0) >= started_at - 5.0:
                    it = _item_from_event(ev)
                    if not it or it.get("kind") != "compaction":
                        continue
                    iid = str(it.get("item_id") or it.get("id") or "")
                    if iid and iid in baseline_ids:
                        continue
                    cts = _parse_ts(it.get("created_at"))
                    if started_at and cts is not None and cts < started_at - 5.0:
                        continue
                    new_items.append(it)
        except Exception:
            pass

    ended_new: dict[str, dict] = {}
    for idx, it in enumerate(new_items):
        if it.get("status") == "ended" or it.get("outcome"):
            key = str(it.get("item_id") or it.get("id") or f"idx_{idx}")
            ended_new[key] = it

    outcomes = {(it.get("outcome") or "") for it in ended_new.values()}
    if len(ended_new) >= 2 and len(outcomes) > 1:
        return CompactOutcome(
            "unknown",
            _error("compact.pairing_ambiguous",
                   "桥重启恢复：发现多个归属不明的新压缩结果，未盲选"))

    for it in ended_new.values():
        if it.get("outcome") == "completed":
            return CompactOutcome("succeeded", result={
                "tokensBefore": it.get("tokens_before"),
                "tokensAfter": it.get("tokens_after"),
                "compactedCount": it.get("compacted_count"),
            })
        if it.get("outcome") in ("failed", "interrupted") or it.get("error"):
            msg, pcode = _item_error_parts(it)
            return CompactOutcome(
                "failed", _error("provider.compaction_failed", msg, pcode))

    # 2) wire 增量配对恢复
    wire_path = meta.get("wire_path")
    if wire_path and Path(wire_path).is_file():
        try:
            offset0 = int(meta.get("offset0") or 0)
        except (TypeError, ValueError):
            offset0 = 0
        inode = meta.get("wire_inode")
        win = nte.read_compaction_window(wire_path, offset0, inode)
        if not win.get("inconsistent"):
            ev = nte.evaluate_compact_records(win.get("records") or [])
            if ev.get("state") == "succeeded":
                return CompactOutcome("succeeded", result=ev.get("result"))
            if ev.get("state") == "failed":
                return CompactOutcome("failed", ev.get("error"))
            if ev.get("state") == "cancelled":
                return CompactOutcome("cancelled", ev.get("error"))

    # 3) 无确证终态：诚实 unknown（running/queued），accepted 交回 interrupted 语义
    st = kimi_native_ws.get_agent_state(sid) if sid else None
    hint = "桥重启后未找到可靠终态证据"
    if isinstance(st, dict) and st.get("compacting") is False:
        hint += "（当前 compacting=false，可能已被外部取消或压缩在重启前结束）"
    if cur_state == "accepted":
        return CompactOutcome(
            "failed",
            _error("operation.interrupted", "桥重启，操作未能开始执行"))
    return CompactOutcome(
        "unknown",
        _error("compact.unknown_timeout", hint))


# ---------- Kimi SDK（bridge_owned） ----------
def _sdk_unsupported() -> CompactOutcome:
    return CompactOutcome(
        "failed",
        _error("driver.capability_unsupported",
               "旧版桥内嵌 Kimi 会话不支持可靠压缩，请新建会话或迁移到原生会话"))


def _exc_to_compact_error(exc: Exception) -> dict:
    """将 Driver 抛出的异常映射为结构化 error.code（保留占用/忙碌/不支持语义）。"""
    msg = str(exc) or repr(exc)
    low = msg.lower()
    if "driver.capability_unsupported" in low:
        return _error("driver.capability_unsupported", msg)
    if "session.occupied" in low or "40931" in low:
        return _error("session.occupied", msg)
    if ("compact.conflict" in low or "session.busy" in low
            or "a compaction is already running" in low
            or "already has an active turn" in low):
        return _error("compact.conflict", msg)
    if "not enough messages to compact" in low or "no messages to compact" in low:
        return _error("compact.no_work", msg)
    return _error("provider.compaction_failed", msg)


# ---------- Claude ----------
async def run_claude_compact(session_id: str, op: dict, emit=None) -> CompactOutcome:
    """在原长驻 `ClaudeSession` 进程内执行 `/compact`（严格单 reader + FIFO）。

    复用 `backend.registry()`（与 `api_sessions._registry()` 同一入口）拿到会话实例，
    确保 compact 后用户接着发 prompt 使用的也是同一个进程/实例。
    """
    from . import backend, jsonl_store

    reg = backend.registry()
    existing_sess = (getattr(reg, "sessions", {}) or {}).get(session_id)
    has_live_proc = (existing_sess is not None
                     and getattr(existing_sess, "proc", None) is not None)
    if not has_live_proc:
        try:
            has_history = bool(await asyncio.to_thread(
                jsonl_store.find_session_file, session_id))
        except Exception:
            has_history = False
        if not has_history:
            return CompactOutcome(
                "failed", _error("compact.empty_history", "空历史无法 compact"))

    sess = reg.get(session_id)
    if sess is None:
        return CompactOutcome(
            "failed", _error("compact.conflict", "会话不可用，无法执行 /compact"))

    from . import claude_proc as _cp
    timeout_s = _CLAUDE_COMPACT_TIMEOUT_S
    if (timeout_s == 180.0
            and getattr(_cp, "_CLAUDE_COMPACT_TIMEOUT_S", 180.0) != 180.0):
        timeout_s = _cp._CLAUDE_COMPACT_TIMEOUT_S

    try:
        out = await sess.run_compact(timeout=timeout_s)
    except asyncio.TimeoutError:
        return CompactOutcome(
            "unknown",
            _error("compact.unknown_timeout", "claude /compact 超时，终态未确认"))
    except Exception as exc:  # noqa: BLE001
        return CompactOutcome("failed", _exc_to_compact_error(exc))

    if isinstance(out, CompactOutcome):
        return out
    state = getattr(out, "state", None)
    if state not in ("succeeded", "failed", "cancelled", "unknown"):
        return CompactOutcome(
            "unknown",
            _error("compact.unknown_timeout", "claude /compact 未返回可识别的终态"))
    return CompactOutcome(
        state=state,
        error=getattr(out, "error", None),
        result=getattr(out, "result", None),
    )


# ---------- Codex ----------
async def run_codex_compact(session_id: str, op: dict, emit=None) -> CompactOutcome:
    """调 Codex `thread/compact/start` 并等待 `contextCompaction` 真实终态。

    - RPC RuntimeError / 连接错误 → `failed` / `provider.compaction_failed`（HTTP 40991）；
    - `contextCompaction` item 完成 → `succeeded`；
    - 超时无明确终态 → `unknown`（HTTP 40992），绝不默认成功。
    """
    from . import codex_backend

    timeout_s = _CODEX_COMPACT_TIMEOUT_S
    if (timeout_s == 240.0
            and getattr(codex_backend, "_CODEX_COMPACT_TIMEOUT_S", 240.0) != 240.0):
        timeout_s = codex_backend._CODEX_COMPACT_TIMEOUT_S

    async def _invoke():
        try:
            return await codex_backend.compact(session_id, timeout=timeout_s)
        except TypeError as exc:
            if "timeout" not in str(exc):
                raise
            return await codex_backend.compact(session_id)

    try:
        out = await asyncio.wait_for(_invoke(), timeout=timeout_s + 2.0)
    except asyncio.TimeoutError:
        return CompactOutcome(
            "unknown",
            _error("compact.unknown_timeout",
                   "codex compact 超时未收到 contextCompaction 终态"))
    except Exception as exc:  # noqa: BLE001
        return CompactOutcome("failed", _exc_to_compact_error(exc))

    if isinstance(out, CompactOutcome):
        return out
    if isinstance(out, dict):
        state = out.get("state")
        if state in ("succeeded", "failed", "cancelled", "unknown"):
            err = out.get("error")
            if state == "unknown":
                return CompactOutcome("unknown", err or _error(
                    "compact.unknown_timeout", "codex 压缩终态未确认"))
            return CompactOutcome(state=state, error=err, result=out.get("result"))
    if out is None:
        return CompactOutcome("succeeded")
    state = getattr(out, "state", None)
    if state in ("succeeded", "failed", "cancelled", "unknown"):
        return CompactOutcome(
            state=state,
            error=getattr(out, "error", None),
            result=getattr(out, "result", None))
    return CompactOutcome(
        "unknown", _error("compact.unknown_timeout", "codex compact 返回未知结果"))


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
    """兼容 W1 名称：桥重启恢复 native compact（WS 缓存 + wire 增量）。"""
    return recover_kimi_native_compact(record)
