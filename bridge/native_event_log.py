"""Bounded SQLite archive for native events not mapped to standard bridge ops."""
from __future__ import annotations

import json
import logging
import os
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("uvicorn")

_QUEUE_MAXSIZE = 2000
_BATCH_SIZE = 50
_BATCH_INTERVAL_S = 0.2
_SNAPSHOT_MAX_CHARS = 32768
_SNAPSHOT_PREVIEW_CHARS = 30000
_PER_SESSION_LIMIT = 500
_THROTTLE_PER_SECOND = 10


def default_db_path() -> Path:
    base = os.environ.get("CLAUDE_BRIDGE_DIR",
                          str(Path.home() / ".claude-bridge"))
    return Path(base) / "native_events.db"


def _json_safe(payload: Any) -> str:
    try:
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
    except Exception:
        encoded = json.dumps(repr(payload), ensure_ascii=False)
    if len(encoded) > _SNAPSHOT_MAX_CHARS:
        return json.dumps({
            "_truncated": True,
            "preview": encoded[:_SNAPSHOT_PREVIEW_CHARS],
        }, ensure_ascii=False)
    return encoded


class NativeEventLog:
    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else default_db_path()
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._queue: queue.Queue[dict] = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        self._worker: threading.Thread | None = None
        self._stopped = False
        self._overflow_dropped = 0
        self._throttle: dict[tuple[str, str], dict] = {}

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=30.0,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS native_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    driver TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_native_events_sid_id "
                "ON native_events(session_id, id)"
            )
            conn.commit()
            self._conn = conn
        return self._conn

    @staticmethod
    def _retention_sql() -> str:
        return (
            "DELETE FROM native_events WHERE session_id=? AND id NOT IN "
            "(SELECT id FROM native_events WHERE session_id=? "
            "ORDER BY id DESC LIMIT ?)"
        )

    def _write_records(self, records: list[dict]) -> None:
        if not records:
            return
        with self._lock:
            conn = self._db()
            try:
                with conn:
                    conn.executemany(
                        "INSERT INTO native_events "
                        "(session_id, driver, event_type, payload_json, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        [(r["session_id"], r["driver"], r["event_type"],
                          r["payload_json"], r["created_at"]) for r in records],
                    )
                    for session_id in {r["session_id"] for r in records}:
                        conn.execute(self._retention_sql(),
                                     (session_id, session_id, _PER_SESSION_LIMIT))
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                self._conn = None
                raise

    def _write_overflow_sync(self, state: dict, summary: str) -> None:
        with self._lock:
            conn = self._db()
            try:
                with conn:
                    if state.get("summary_id"):
                        conn.execute(
                            "UPDATE native_events SET payload_json=?, created_at=? "
                            "WHERE id=?",
                            (summary, time.time(), state["summary_id"]),
                        )
                    else:
                        cursor = conn.execute(
                            "INSERT INTO native_events "
                            "(session_id, driver, event_type, payload_json, created_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (state["session_id"], state["driver"],
                             state["event_type"], summary, time.time()),
                        )
                        state["summary_id"] = cursor.lastrowid
                        conn.execute(self._retention_sql(),
                                     (state["session_id"], state["session_id"],
                                      _PER_SESSION_LIMIT))
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                self._conn = None
                raise

    def _throttle_action(
        self,
        session_id: str,
        driver: str,
        event_type: str,
        payload_json: str,
        created_at: float,
    ) -> tuple[dict | None, dict | None]:
        key = (session_id, event_type)
        bucket = self._clock()
        with self._lock:
            state = self._throttle.get(key)
            if state is not None and bucket >= state["window"] + 1.0:
                if state["dropped"] and not state["summary_written"]:
                    self._enqueue(self._summary_record(state))
                state = None
            if state is None:
                state = {
                    "session_id": session_id,
                    "driver": driver,
                    "event_type": event_type,
                    "window": bucket,
                    "count": 0,
                    "dropped": 0,
                    "sample": payload_json,
                    "summary_id": None,
                    "summary_written": False,
                }
                self._throttle[key] = state
            state["count"] += 1
            if state["count"] <= _THROTTLE_PER_SECOND:
                return ({
                    "session_id": session_id,
                    "driver": driver,
                    "event_type": event_type,
                    "payload_json": payload_json,
                    "created_at": created_at,
                }, state)
            state["dropped"] = state["count"] - _THROTTLE_PER_SECOND
            return None, state

    @staticmethod
    def _summary_record(state: dict) -> dict:
        return {
            "session_id": state["session_id"],
            "driver": state["driver"],
            "event_type": state["event_type"],
            "payload_json": json.dumps({
                "_dropped_repeats": state["dropped"],
                "sample": state["sample"],
            }, ensure_ascii=False),
            "created_at": time.time(),
        }

    def _flush_overflow_summaries(self, *, force: bool = False) -> None:
        now = self._clock()
        with self._lock:
            for state in self._throttle.values():
                if not state["dropped"] or state["summary_written"]:
                    continue
                if force or now >= state["window"] + 1.0:
                    self._enqueue(self._summary_record(state))
                    state["summary_written"] = True

    def record_sync(self, session_id: str, driver: str, event_type: str,
                    payload: Any) -> None:
        try:
            payload_json = _json_safe(payload)
            record, state = self._throttle_action(
                str(session_id), str(driver), str(event_type),
                payload_json, time.time())
            if record is not None:
                self._write_records([record])
            elif state is not None:
                self._write_overflow_sync(state, self._summary_record(state)["payload_json"])
        except Exception:
            log.warning("native event sync archive failed", exc_info=True)

    def record(self, session_id: str, driver: str, event_type: str,
               payload: Any) -> None:
        try:
            payload_json = _json_safe(payload)
            record, _ = self._throttle_action(
                str(session_id), str(driver), str(event_type),
                payload_json, time.time())
            if record is not None:
                self._enqueue(record)
            self._ensure_worker()
        except Exception:
            log.warning("native event archive enqueue failed", exc_info=True)

    def _enqueue(self, record: dict) -> None:
        with self._lock:
            try:
                self._queue.put_nowait(record)
            except queue.Full:
                self._overflow_dropped += 1
                return
            dropped = self._overflow_dropped
            if not dropped:
                return
            try:
                self._queue.put_nowait({
                    "session_id": str(record["session_id"]),
                    "driver": str(record["driver"]),
                    "event_type": "_overflow_summary",
                    "payload_json": json.dumps(
                        {"_dropped_event_count": dropped}, ensure_ascii=False),
                    "created_at": time.time(),
                })
            except queue.Full:
                return
            self._overflow_dropped = 0

    def _ensure_worker(self) -> None:
        worker = self._worker
        if worker is not None and worker.is_alive():
            return
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stopped = False
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="native-event-log",
                daemon=True,
            )
            self._worker.start()

    def _drain_pending(self, limit: int) -> list[dict]:
        records: list[dict] = []
        while len(records) < limit:
            try:
                records.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return records

    def _worker_loop(self) -> None:
        pending: list[dict] = []
        last_flush = time.monotonic()
        while not self._stopped:
            try:
                item = self._queue.get(timeout=_BATCH_INTERVAL_S)
            except queue.Empty:
                item = None
            if isinstance(item, dict) and "_flush_event" in item:
                if pending:
                    try:
                        self._write_records(pending)
                    except Exception:
                        log.warning("native event flush archive failed", exc_info=True)
                    pending.clear()
                item["_flush_event"].set()
                continue
            if item is not None:
                pending.append(item)
                pending.extend(self._drain_pending(_BATCH_SIZE - len(pending)))
            self._flush_overflow_summaries()
            now = time.monotonic()
            if pending and (len(pending) >= _BATCH_SIZE
                            or now - last_flush >= _BATCH_INTERVAL_S):
                try:
                    self._write_records(pending)
                except Exception:
                    log.warning("native event batch archive failed", exc_info=True)
                pending.clear()
                last_flush = now

        while True:
            try:
                pending.append(self._queue.get_nowait())
            except queue.Empty:
                break
        if pending:
            try:
                self._write_records(pending)
            except Exception:
                log.warning("native event final archive failed", exc_info=True)

    def flush(self, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        try:
            self._flush_overflow_summaries(force=True)
            self._ensure_worker()
            event = threading.Event()
            self._queue.put({"_flush_event": event}, timeout=max(0.01, timeout))
            return event.wait(max(0.01, deadline - time.monotonic()))
        except queue.Full:
            log.warning("native event flush queue full")
            return False
        except Exception:
            log.warning("native event flush failed", exc_info=True)
            return False

    def query(self, session_id: str, after_id: int = 0,
              limit: int = 100) -> list[dict]:
        bounded = max(1, min(int(limit), 500))
        cursor = max(0, int(after_id))
        with self._lock:
            rows = self._db().execute(
                "SELECT id, session_id, driver, event_type, payload_json, created_at "
                "FROM native_events WHERE session_id=? AND id>? "
                "ORDER BY id ASC LIMIT ?",
                (str(session_id), cursor, bounded),
            ).fetchall()
        items = []
        for row in rows:
            raw = row["payload_json"]
            try:
                payload = json.loads(raw)
            except Exception:
                payload = raw
            items.append({
                "id": row["id"],
                "sessionId": row["session_id"],
                "driver": row["driver"],
                "eventType": row["event_type"],
                "payload": payload,
                "createdAt": row["created_at"],
            })
        return items

    def close(self) -> None:
        self.flush(timeout=2.0)
        self._stopped = True
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None


_default_lock = threading.Lock()
_default: NativeEventLog | None = None


def _get_default() -> NativeEventLog:
    global _default
    with _default_lock:
        if _default is None:
            _default = NativeEventLog()
        return _default


def configure(db_path: str | Path) -> NativeEventLog:
    global _default
    new_log = NativeEventLog(db_path)
    with _default_lock:
        old = _default
        _default = new_log
    if old is not None:
        old.close()
    return new_log


def reset_for_tests(db_path: str | Path | None = None) -> NativeEventLog | None:
    global _default
    new_log = NativeEventLog(db_path) if db_path else None
    with _default_lock:
        old = _default
        _default = new_log
    if old is not None:
        old.close()
    return new_log


def record(session_id: str, driver: str, event_type: str, payload: Any) -> None:
    try:
        _get_default().record(session_id, driver, event_type, payload)
    except Exception:
        log.warning("native event archive unavailable", exc_info=True)


def record_event(session_id: str, driver: str, event_type: str,
                 payload: Any) -> None:
    record(session_id, driver, event_type, payload)


def record_for_session(session_id: str, event_type: str, payload: Any) -> None:
    try:
        from . import driver_router
        driver = driver_router.resolve_driver_id(str(session_id))
    except Exception:
        driver = "unknown"
    record(str(session_id), str(driver), str(event_type), payload)


def query(session_id: str, after_id: int = 0, limit: int = 100) -> list[dict]:
    try:
        return _get_default().query(session_id, after_id=after_id, limit=limit)
    except Exception:
        log.warning("native event query failed", exc_info=True)
        return []


def flush(timeout: float = 2.0) -> bool:
    try:
        return _get_default().flush(timeout=timeout)
    except Exception:
        return False
