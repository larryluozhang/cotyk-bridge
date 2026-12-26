"""Compact Operation 基础设施（P0 Wave 1）。

职责（见《COTYK /compact 与上下文用量修复规格书》§4.1/§5）：
- SQLite 持久化 operation（跨桥重启保留；operations.db 位于桥数据目录）
- 状态机校验：accepted/queued/running/succeeded/failed/cancelled/unknown
- 同 session 的 compact 幂等/单飞（Idempotency-Key 严格幂等；
  无 key 时复用活跃 operation；unknown 未解决时复用且不启动新任务）
- 内存 terminal_future：HTTP 同步窗口等待用（asyncio.shield 由 API 层施加）
- 后台协程包装 Driver：状态推进、广播 operation.updated / session.status、
  未捕获异常兜底为 failed(operation.internal_error)
- 每 session 单调递增 sequence（session_seq 表持久化）
- WS reset 快照：未终结 operation + 最近 session.status/context.usage

本模块不直接 import ws/compact_drivers（避免循环导入），全部按需延迟导入。
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from . import config

log = logging.getLogger("uvicorn")

STATES = ("accepted", "queued", "running", "succeeded", "failed",
          "cancelled", "unknown")
ACTIVE_STATES = frozenset({"accepted", "queued", "running"})
# unknown 虽非“终态成功/失败”，但不再有后台任务；同步等待应立刻返回 40992。
RESOLVED_STATES = frozenset({"succeeded", "failed", "cancelled", "unknown"})
UNFINISHED_STATES = frozenset({"accepted", "queued", "running", "unknown"})

# 规格 §3.2：终态不得跳回 running；unknown 只能凭可靠取证改判为终态。
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "accepted": frozenset({"queued", "running", "failed"}),
    "queued": frozenset({"running", "failed", "cancelled", "unknown"}),
    "running": frozenset({"succeeded", "failed", "cancelled", "unknown"}),
    "unknown": frozenset({"succeeded", "failed", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS operations (
    operation_id    TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    kind            TEXT NOT NULL,
    state           TEXT NOT NULL,
    idempotency_key TEXT,
    meta_json       TEXT NOT NULL DEFAULT '{}',
    error_json      TEXT,
    result_json     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_operations_session
    ON operations(session_id, kind, state);
CREATE INDEX IF NOT EXISTS idx_operations_idem
    ON operations(kind, idempotency_key);
CREATE TABLE IF NOT EXISTS session_seq (
    session_id TEXT PRIMARY KEY,
    seq        INTEGER NOT NULL
);
"""


def now_iso() -> str:
    return (datetime.now(timezone.utc).isoformat(timespec="seconds")
            .replace("+00:00", "Z"))


def _dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _load(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _row_to_op(row: sqlite3.Row) -> dict:
    return {
        "operation_id": row["operation_id"],
        "session_id": row["session_id"],
        "kind": row["kind"],
        "state": row["state"],
        "idempotency_key": row["idempotency_key"],
        "meta": _load(row["meta_json"]) or {},
        "error": _load(row["error_json"]),
        "result": _load(row["result_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def to_ws_op(op: dict) -> dict:
    """内部 operation → WS operation.updated op（camelCase，规格 §3.2）。"""
    return {
        "op": "operation.updated",
        "operationId": op["operation_id"],
        "sessionId": op["session_id"],
        "kind": op["kind"],
        "state": op["state"],
        "createdAt": op["created_at"],
        "updatedAt": op["updated_at"],
        "error": op.get("error"),
        "result": op.get("result"),
    }


def _status_op(session_id: str, busy: bool, driver: str) -> dict:
    capabilities = {
        "compact": "unknown",
        "steer": "unknown",
        "cancel": "unknown",
        "fork": "unknown",
        "undo": "unknown",
        "contextUsage": "unknown",
    }
    if driver == "kimi-native":
        capabilities.update({"compact": "supported", "steer": "supported",
                             "cancel": "supported", "fork": "supported",
                             "contextUsage": "degraded"})
    elif driver == "kimi-sdk-legacy":
        capabilities.update({"compact": "unsupported", "steer": "supported",
                             "cancel": "supported", "fork": "unsupported",
                             "undo": "unsupported"})
    elif driver in ("claude-stream-json", "codex-app-server"):
        capabilities.update({"compact": "degraded"})
    return {
        "op": "session.status",
        "sessionId": session_id,
        "status": "running" if busy else "idle",
        "busy": bool(busy),
        "externalActive": False,
        "driver": driver,
        "capabilities": capabilities,
    }


class OperationManager:
    """SQLite 持久化 + 内存 Future/Task 的 Compact Operation 管理器。"""

    def __init__(
        self,
        db_path: str | Path | None = None,
        broadcast_fn: Optional[Callable[[str, list[dict]], Awaitable[None] | None]] = None,
        runner: Optional[Callable[[str, dict, Callable], Awaitable[Any]]] = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else (config.BRIDGE_DIR / "operations.db")
        self._broadcast_fn = broadcast_fn
        self._runner = runner
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._futures: dict[str, asyncio.Future] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._status_cache: dict[str, dict] = {}
        self._usage_cache: dict[str, dict] = {}
        self._driver_cache: dict[str, str] = {}

    # ---------- SQLite ----------
    def _db(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(str(self.db_path),
                                       check_same_thread=False,
                                       timeout=30.0)
                conn.row_factory = sqlite3.Row
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                except sqlite3.DatabaseError:
                    pass
                conn.execute("PRAGMA busy_timeout=30000")
                conn.executescript(SCHEMA)
                conn.commit()
                self._conn = conn
            return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    # ---------- 查询 ----------
    def get_operation(self, operation_id: str) -> dict | None:
        with self._lock:
            row = self._db().execute(
                "SELECT * FROM operations WHERE operation_id=?",
                (operation_id,)).fetchone()
            return _row_to_op(row) if row else None

    def get_session_operations(self, session_id: str) -> list[dict]:
        with self._lock:
            rows = self._db().execute(
                "SELECT * FROM operations WHERE session_id=? ORDER BY rowid ASC",
                (session_id,)).fetchall()
            return [_row_to_op(r) for r in rows]

    def _find_by_idempotency(self, kind: str, key: str) -> dict | None:
        with self._lock:
            row = self._db().execute(
                "SELECT * FROM operations WHERE kind=? AND idempotency_key=? "
                "ORDER BY rowid DESC LIMIT 1", (kind, key)).fetchone()
            return _row_to_op(row) if row else None

    def _find_session_state(self, session_id: str, kind: str,
                            states: frozenset[str] | set[str]) -> dict | None:
        marks = ",".join("?" for _ in states)
        params = [session_id, kind, *sorted(states)]
        with self._lock:
            row = self._db().execute(
                f"SELECT * FROM operations WHERE session_id=? AND kind=? "
                f"AND state IN ({marks}) ORDER BY rowid DESC LIMIT 1",
                params).fetchone()
            return _row_to_op(row) if row else None

    def _ensure_ws_sequence(self, op: dict) -> int:
        """operation.updated 的 sequence 只分配一次（持久化进 meta.wsSequence），
        重连快照复用同一序号，避免同名 op 序号漂移。"""
        seq = (op.get("meta") or {}).get("wsSequence")
        if isinstance(seq, int) and seq > 0:
            return seq
        seq = self.next_sequence(op["session_id"])
        with self._lock:
            conn = self._db()
            meta = dict(op.get("meta") or {})
            meta["wsSequence"] = seq
            conn.execute(
                "UPDATE operations SET meta_json=? WHERE operation_id=?",
                (_dump(meta), op["operation_id"]))
            conn.commit()
        op["meta"] = meta
        return seq

    def next_sequence(self, session_id: str) -> int:
        """持久化分配每 session 单调递增 sequence（桥重启后不重复）。"""
        with self._lock:
            conn = self._db()
            row = conn.execute(
                "SELECT seq FROM session_seq WHERE session_id=?",
                (session_id,)).fetchone()
            seq = (int(row["seq"]) if row else 0) + 1
            conn.execute(
                "INSERT INTO session_seq(session_id, seq) VALUES(?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET seq=excluded.seq",
                (session_id, seq))
            conn.commit()
            return seq

    def bump_sequence(self, session_id: str, at_least: int) -> int:
        """把 session_seq 推到至少 at_least（重连补发历史序号后防回退）。"""
        with self._lock:
            conn = self._db()
            row = conn.execute(
                "SELECT seq FROM session_seq WHERE session_id=?",
                (session_id,)).fetchone()
            cur = int(row["seq"]) if row else 0
            if at_least <= cur:
                return cur
            conn.execute(
                "INSERT INTO session_seq(session_id, seq) VALUES(?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET seq=excluded.seq",
                (session_id, int(at_least)))
            conn.commit()
            return int(at_least)

    # ---------- 创建 / 幂等 ----------
    def create_operation(self, session_id: str, kind: str = "compact",
                         idempotency_key: str | None = None,
                         meta: dict | None = None) -> dict:
        """仅创建记录，不启动后台任务（供测试/恢复路径显式使用）。"""
        op_id = "op_" + secrets.token_hex(8)
        ts = now_iso()
        with self._lock:
            conn = self._db()
            conn.execute(
                "INSERT INTO operations(operation_id, session_id, kind, state, "
                "idempotency_key, meta_json, error_json, result_json, "
                "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (op_id, session_id, kind, "accepted", idempotency_key,
                 _dump(meta or {}), None, None, ts, ts))
            conn.commit()
            row = conn.execute(
                "SELECT * FROM operations WHERE operation_id=?",
                (op_id,)).fetchone()
            return _row_to_op(row)

    async def get_or_create_compact(self, session_id: str, kind: str = "compact",
                                    idempotency_key: str | None = None) -> dict:
        """规格 §4.1 幂等/单飞入口。

        返回值始终为内部 operation dict（可能 state=unknown）。
        - 同非空 idempotency_key → 严格复用（即使已终态）。
        - 无 key 且存在活跃 compact → 复用且绝不重复启动底层任务。
        - 无 key 但存在未解决 unknown → 复用 unknown，不启动新任务。
        - 其他 → 新建 accepted 并启动后台任务。
        """
        if idempotency_key:
            existing = self._find_by_idempotency(kind, idempotency_key)
            if existing is not None:
                self._sync_future(existing)
                if existing["state"] in ACTIVE_STATES:
                    self._ensure_task(existing)
                return existing

        active = self._find_session_state(session_id, kind, ACTIVE_STATES)
        if active is not None:
            self._sync_future(active)
            self._ensure_task(active)
            return active

        unknown = self._find_session_state(session_id, kind, frozenset({"unknown"}))
        if unknown is not None:
            self._sync_future(unknown)
            return unknown

        op = self.create_operation(session_id, kind=kind,
                                   idempotency_key=idempotency_key)
        self._sync_future(op)
        self._ensure_task(op)
        return op

    # ---------- Future ----------
    def _sync_future(self, op: dict) -> asyncio.Future:
        op_id = op["operation_id"]
        loop = asyncio.get_running_loop()
        fut = self._futures.get(op_id)
        if fut is not None and fut.get_loop() is not loop:
            # 旧 event loop（uvicorn 重启 / 测试 portal 关闭）遗留的 Future
            # 不可跨 loop await：以当前 loop 重建。
            fut = None
            self._futures.pop(op_id, None)
        if fut is not None and fut.done():
            try:
                current = fut.result()
            except Exception:
                current = None
            if isinstance(current, dict) and current.get("state") == op["state"]:
                return fut
            # unknown → 终态改判等场景：以数据库当前状态替换旧结果。
            fut = None
        if fut is not None:
            if op["state"] in RESOLVED_STATES and not fut.done():
                fut.set_result(op)
            return fut
        fut = loop.create_future()
        if op["state"] in RESOLVED_STATES:
            fut.set_result(op)
        self._futures[op_id] = fut
        return fut

    def get_terminal_future(self, operation_id: str) -> asyncio.Future | None:
        op = self.get_operation(operation_id)
        if op is None:
            return None
        return self._sync_future(op)

    # ---------- 状态推进 ----------
    async def update_state(self, operation_id: str, state: str,
                           error: dict | None = None,
                           result: dict | None = None,
                           meta_patch: dict | None = None) -> dict:
        if state not in STATES:
            raise ValueError(f"unknown operation state: {state}")
        with self._lock:
            conn = self._db()
            row = conn.execute(
                "SELECT * FROM operations WHERE operation_id=?",
                (operation_id,)).fetchone()
            if row is None:
                raise KeyError(f"operation not found: {operation_id}")
            cur = _row_to_op(row)
            if state != cur["state"] and state not in ALLOWED_TRANSITIONS.get(cur["state"], frozenset()):
                raise ValueError(
                    f"illegal operation transition: {cur['state']} -> {state}")
            meta = dict(cur.get("meta") or {})
            if meta_patch:
                meta.update(meta_patch)
            err = error if error is not None else (cur["error"] if state == cur["state"] else None)
            res = result if result is not None else (cur["result"] if state == cur["state"] else None)
            ts = now_iso()
            conn.execute(
                "UPDATE operations SET state=?, error_json=?, result_json=?, "
                "meta_json=?, updated_at=? WHERE operation_id=?",
                (state, _dump(err), _dump(res), _dump(meta), ts, operation_id))
            conn.commit()
            row = conn.execute(
                "SELECT * FROM operations WHERE operation_id=?",
                (operation_id,)).fetchone()
            op = _row_to_op(row)
        fut = self._sync_future(op)
        if state in RESOLVED_STATES and not fut.done():
            fut.set_result(op)
        await self._broadcast_operation(op)
        return op

    async def patch_meta(self, operation_id: str, meta_patch: dict) -> dict | None:
        op = self.get_operation(operation_id)
        if op is None:
            return None
        return await self.update_state(operation_id, op["state"], meta_patch=meta_patch)

    # ---------- 后台任务 ----------
    def _ensure_task(self, op: dict) -> None:
        op_id = op["operation_id"]
        if op["state"] not in ACTIVE_STATES:
            return
        existing = self._tasks.get(op_id)
        if existing is not None and not existing.done():
            return
        if existing is not None:
            self._tasks.pop(op_id, None)
        task = asyncio.create_task(self._run_operation(op_id, op["session_id"]),
                                   name=f"compact-operation-{op_id}")
        self._tasks[op_id] = task

    async def _run_operation(self, operation_id: str, session_id: str) -> None:
        try:
            op = self.get_operation(operation_id)
            if op is not None and op["state"] == "accepted":
                await self.update_state(operation_id, "queued")
                op = self.get_operation(operation_id)
            if op is not None and op["state"] == "queued":
                await self.update_state(operation_id, "running")
            op = self.get_operation(operation_id)
            if op is None or op["state"] not in ACTIVE_STATES:
                return
            emit = self._make_emit(session_id, operation_id)
            runner = self._runner
            if runner is None:
                from . import compact_drivers
                runner = compact_drivers.run_compact_for_session
            res = runner(session_id, op, emit)
            outcome = await res if asyncio.iscoroutine(res) else res
            state = getattr(outcome, "state", None)
            if state not in ("succeeded", "failed", "cancelled", "unknown"):
                raise ValueError(f"invalid compact outcome state: {state!r}")
            await self.update_state(
                operation_id, state,
                error=getattr(outcome, "error", None),
                result=getattr(outcome, "result", None))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 规格要求绝不静默丢 Future
            log.exception("compact operation %s crashed", operation_id)
            try:
                await self.update_state(
                    operation_id, "failed",
                    error={"code": "operation.internal_error",
                           "message": str(exc) or exc.__class__.__name__,
                           "providerCode": None})
            except Exception:
                log.exception("mark operation %s failed errored", operation_id)
        finally:
            self._tasks.pop(operation_id, None)

    def _make_emit(self, session_id: str, operation_id: str):
        async def emit(kind: str, payload: dict | None = None) -> None:
            payload = payload or {}
            if kind == "meta":
                await self.patch_meta(operation_id, payload)
                return
            if kind == "usage":
                op = {
                    "op": "context.usage",
                    "sessionId": session_id,
                    "usedTokens": payload.get("usedTokens"),
                    "maxTokens": payload.get("maxTokens"),
                    "isEstimate": bool(payload.get("isEstimate", False)),
                    "source": payload.get("source") or "unknown",
                    "observedAt": payload.get("observedAt") or now_iso(),
                }
                self._usage_cache[session_id] = op
                await self._emit(session_id, [op])
                return
            if kind in ("status", "progress"):
                driver = self._driver_for(session_id)
                op = _status_op(session_id, bool(payload.get("busy", True)), driver)
                self._status_cache[session_id] = op
                await self._emit(session_id, [op])
                return
            log.debug("ignoring compact emit kind=%s", kind)
        return emit

    # ---------- 广播 ----------
    def _driver_for(self, session_id: str) -> str:
        driver = self._driver_cache.get(session_id)
        try:
            from . import session_meta
            bound = str(session_meta.get(session_id).get("driver") or "")
            if bound and bound != driver:
                self._driver_cache[session_id] = bound
                return bound
            if driver:
                return driver
            from . import compact_drivers
            driver = compact_drivers.describe_driver(session_id)
        except Exception:
            driver = "unknown"
        self._driver_cache[session_id] = driver
        return driver

    async def _broadcast_operation(self, op: dict) -> None:
        session_id = op["session_id"]
        busy = op["state"] in ACTIVE_STATES
        status = _status_op(session_id, busy, self._driver_for(session_id))
        self._status_cache[session_id] = status
        ws_op = to_ws_op(op)
        ws_op["sequence"] = self._ensure_ws_sequence(op)
        await self._emit(session_id, [ws_op, status])
        await self._emit_work_changed(session_id, busy)

    async def _emit_ops(self, session_id: str, ops: list[dict]) -> None:
        """规格 §5 命名的广播回调入口（委托 _emit）。"""
        await self._emit(session_id, ops)

    async def _emit(self, session_id: str, ops: list[dict]) -> None:
        if not ops:
            return
        for op in ops:
            if "sequence" not in op:
                op["sequence"] = self.next_sequence(session_id)
        try:
            fn = self._broadcast_fn
            if fn is None:
                from . import ws
                fn = ws.hub.broadcast_session_ops
            res = fn(session_id, ops)
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            log.exception("broadcast operation.updated failed for %s", session_id)

    async def _emit_work_changed(self, session_id: str, busy: bool) -> None:
        try:
            from . import ws
            await ws.hub.work_changed(session_id, busy)
        except Exception:
            log.debug("work_changed broadcast skipped for %s", session_id,
                      exc_info=True)

    # ---------- 快照 / 恢复 / 关闭 ----------
    def get_latest_session_snapshot(self, session_id: str) -> dict:
        ops = [op for op in self.get_session_operations(session_id)
               if op["state"] in UNFINISHED_STATES]
        busy = any(op["state"] in ACTIVE_STATES for op in ops)
        status = self._status_cache.get(session_id)
        if ops and (status is None or bool(status.get("busy")) != busy):
            status = _status_op(session_id, busy, self._driver_for(session_id))
        ws_ops = []
        for op in ops:
            item = to_ws_op(op)
            item["sequence"] = self._ensure_ws_sequence(op)
            ws_ops.append(item)
        return {
            "operations": ws_ops,
            "status": status,
            "usage": self._usage_cache.get(session_id),
        }

    async def recover_on_startup(self, recover_fn) -> list[dict]:
        """桥启动恢复：按持久化 meta（wire_path/inode/offset0 等）重建终态。

        recover_fn(record) 可为同步/异步，返回 CompactOutcome 或 None。
        无可靠证据时：queued/running → unknown（诚实标记，绝不假成功）；
        accepted（从未起跑）→ failed(operation.interrupted)。
        """
        marks = ",".join("?" for _ in UNFINISHED_STATES)
        with self._lock:
            rows = self._db().execute(
                f"SELECT * FROM operations WHERE state IN ({marks}) "
                "ORDER BY rowid ASC", sorted(UNFINISHED_STATES)).fetchall()
        recovered: list[dict] = []
        for row in rows:
            op = _row_to_op(row)
            outcome = None
            if recover_fn is not None:
                try:
                    outcome = recover_fn(op)
                    if asyncio.iscoroutine(outcome):
                        outcome = await outcome
                except Exception:
                    log.exception("recover compact %s failed", op["operation_id"])
                    outcome = None
            try:
                if outcome is not None:
                    state = getattr(outcome, "state", None)
                    if state in RESOLVED_STATES:
                        recovered.append(await self.update_state(
                            op["operation_id"], state,
                            error=getattr(outcome, "error", None),
                            result=getattr(outcome, "result", None)))
                        continue
                if op["state"] == "accepted":
                    recovered.append(await self.update_state(
                        op["operation_id"], "failed",
                        error={"code": "operation.interrupted",
                               "message": "桥重启，操作未能开始执行",
                               "providerCode": None}))
                elif op["state"] in ("queued", "running"):
                    recovered.append(await self.update_state(
                        op["operation_id"], "unknown"))
            except Exception:
                log.exception("recover state update failed for %s",
                              op["operation_id"])
        return recovered

    async def shutdown(self) -> None:
        tasks = [t for t in self._tasks.values() if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


# 进程级单例（延迟连接；测试可 monkeypatch 成临时 DB 实例）
op_manager = OperationManager()
