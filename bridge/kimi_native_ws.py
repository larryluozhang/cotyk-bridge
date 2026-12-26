"""Kimi 原生新协议 WS 常驻订阅与帧分发管理器（P0 Wave 2A Rev2）。

- 地址/token 复用 ``kimi_native_proxy.base_url()`` 与 ``_load_token()``，
  不硬编码端口/IP；http→ws、https→wss，路径 ``/api/v1/ws``。
- 新协议 ``subscribe``（单连接可订阅多 session，每条唯一 request_id），
  服务端 ``ping`` 立即回 ``pong``；断线指数退避重连（2s 起、30s 封顶、带抖动）。
- 按需订阅：``ensure_subscribed(session_id)`` 记录关注会话并在连接就绪后补发；
  ``start()``/``stop()`` 后台任务生命周期，缺 ``websockets`` 包优雅降级（仅 warning，
  调用方退回纯 wire 观察兜底）。
- 帧解析：``context`` → ``context.usage``（平铺）+ ``meta.merge``（meta.agent）；
  ``agent`` 更新缓存与 ``compacting`` 翻面 ``session.status``；``item*``/``turns``/``turn``
  里的 compaction item、``notice``（cancelled warning 与 error）进入每 session 事件总线。
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

from . import kimi_native_proxy

try:
    import websockets  # type: ignore
except ImportError:  # pragma: no cover - 由测试模拟缺包分支
    websockets = None  # type: ignore

log = logging.getLogger("uvicorn")

_HISTORY_LIMIT = 100
_ITEM_CACHE_LIMIT = 200
_RECONNECT_BASE_S = 2.0
_RECONNECT_MAX_S = 30.0
_RECONCILE_INTERVAL_S = 15.0
_RECV_TIMEOUT_S = 35.0

_warned_no_websockets = False


def _now_iso() -> str:
    return (datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"))


def ws_url_from_base(base: str) -> str:
    """http(s)://host:port → ws(s)://host:port/api/v1/ws。"""
    b = (base or "").strip().rstrip("/")
    if b.startswith("http://"):
        b = "ws://" + b[len("http://"):]
    elif b.startswith("https://"):
        b = "wss://" + b[len("https://"):]
    elif not b.startswith(("ws://", "wss://")):
        b = "ws://" + b
    if b.endswith("/api/v1/ws"):
        return b
    return b + "/api/v1/ws"


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value > 0:
        iv = int(value)
        if iv > 0:
            return iv
    return None


class FrameResult(list):
    """``handle_frame`` 的返回值：list[ops]，同时兼容 ``await handle_frame(...)``。"""

    def __await__(self):
        async def _wrap():
            await asyncio.sleep(0)
            return self
        return _wrap().__await__()


def _session_id_of(d: dict, fallback: Any = None) -> str:
    sid = (d.get("session_id") or d.get("sessionId") or fallback or "")
    if not sid and isinstance(d.get("payload"), dict):
        sid = d["payload"].get("session_id") or d["payload"].get("sessionId") or ""
    return str(sid) if sid else ""


def _is_compaction_item(it: Any) -> bool:
    if not isinstance(it, dict):
        return False
    if it.get("kind") == "compaction":
        return True
    return it.get("type") == "system" and it.get("kind") == "compaction"


class KimiNativeWsManager:
    """原生新协议 WS 常驻订阅与事件总线（单实例即可服务多 session）。"""

    def __init__(self, *, broadcast_fn: Callable | None = None,
                 connect_fn: Callable | None = None,
                 auto_connect: bool = True) -> None:
        self._broadcast_fn = broadcast_fn
        self._connect_fn = connect_fn
        self._auto_connect = auto_connect
        self._ws: Any = None
        self._conn_cm: Any = None
        self._connected = False
        self._stopped = False
        self._task: asyncio.Task | None = None
        self._reconcile_task: asyncio.Task | None = None
        self._desired_sessions: set[str] = set()
        self._subscribed_on_conn: set[str] = set()
        self._pending_io: set[asyncio.Task] = set()

        self._agent_state: dict[str, dict] = {}
        self._usage_cache: dict[str, dict] = {}
        self._items_cache: dict[str, dict[str, dict]] = {}
        self._history: dict[str, deque] = {}
        self._subscribers: dict[str, set[asyncio.Queue]] = {}

    # ---------- 生命周期 ----------
    def start(self) -> asyncio.Task | None:
        if self._task is not None and not self._task.done():
            return self._task
        if websockets is None and self._connect_fn is None:
            global _warned_no_websockets
            if not _warned_no_websockets:
                log.warning("websockets 包缺失：kimi native WS 订阅停用，compact 退回纯 wire 兜底")
                _warned_no_websockets = True
            return None
        self._stopped = False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._task = loop.create_task(self._run(), name="kimi-native-ws")
        self._reconcile_task = loop.create_task(
            self._reconcile_loop(), name="kimi-native-ws-reconcile")
        return self._task

    async def stop(self) -> None:
        self._stopped = True
        tasks = []
        for t in (self._task, self._reconcile_task):
            if t is not None:
                t.cancel()
                tasks.append(t)
        self._task = None
        self._reconcile_task = None
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._close_current_ws()
        self._connected = False
        self._subscribed_on_conn.clear()
        io = list(self._pending_io)
        for t in io:
            t.cancel()
        if io:
            await asyncio.gather(*io, return_exceptions=True)

    def _track_io(self, awaitable_or_task) -> None:
        try:
            if isinstance(awaitable_or_task, asyncio.Task):
                t = awaitable_or_task
            else:
                t = asyncio.ensure_future(awaitable_or_task)
        except RuntimeError:
            if asyncio.iscoroutine(awaitable_or_task):
                awaitable_or_task.close()
            return
        self._pending_io.add(t)
        t.add_done_callback(self._pending_io.discard)

    async def _run(self) -> None:
        backoff = _RECONNECT_BASE_S
        while not self._stopped:
            try:
                ws = await self._open_ws()
                self._ws = ws
                self._connected = True
                self._subscribed_on_conn.clear()
                backoff = _RECONNECT_BASE_S
                for sid in sorted(self._desired_sessions):
                    await self._send_subscribe_on(ws, sid)
                self._schedule_reconnect_recovery()
                while not self._stopped:
                    raw = await asyncio.wait_for(ws.recv(), timeout=_RECV_TIMEOUT_S)
                    try:
                        d = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                    except Exception:
                        continue
                    if isinstance(d, dict):
                        if d.get("type") == "ping":
                            await self._raw_send(ws, {"type": "pong"})
                        self.handle_frame(d)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if not self._stopped:
                    log.info("kimi native ws 断开，稍后重连：%s", exc)
            finally:
                self._connected = False
                self._ws = None
                self._subscribed_on_conn.clear()
                await self._close_current_ws()
            if self._stopped:
                break
            delay = min(_RECONNECT_MAX_S, backoff) * (1.0 + random.uniform(0.0, 0.3))
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            backoff = min(_RECONNECT_MAX_S, backoff * 2.0)

    async def _open_ws(self) -> Any:
        url = ws_url_from_base(kimi_native_proxy.base_url())
        token = ""
        try:
            token = kimi_native_proxy._load_token() or ""
        except Exception:
            token = ""
        connect = self._connect_fn
        if connect is None:
            if websockets is None:
                raise RuntimeError("websockets unavailable")
            connect = websockets.connect

        last_type_err: TypeError | None = None
        for kw in ("additional_headers", "extra_headers"):
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            try:
                cm = connect(url, **{kw: headers})
                if hasattr(cm, "__aenter__"):
                    try:
                        ws = await cm.__aenter__()
                    except TypeError as exc:
                        last_type_err = exc
                        continue
                    self._conn_cm = cm
                    return ws
                if asyncio.iscoroutine(cm) or hasattr(cm, "__await__"):
                    return await cm
                return cm
            except TypeError as exc:
                last_type_err = exc
                continue
        if last_type_err is not None:
            raise last_type_err
        raise RuntimeError("unable to open native websocket")

    async def _close_current_ws(self) -> None:
        cm, self._conn_cm = self._conn_cm, None
        ws, self._ws = self._ws, None
        if cm is not None:
            try:
                await cm.__aexit__(None, None, None)
                return
            except Exception:
                pass
        if ws is not None:
            try:
                res = ws.close()
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    await res
            except Exception:
                pass

    async def _raw_send(self, ws: Any, payload: dict) -> None:
        text = json.dumps(payload, ensure_ascii=False)
        if hasattr(ws, "send"):
            res = ws.send(text)
        else:
            res = ws.send_text(text)
        if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
            await res

    async def _send_subscribe_on(self, ws: Any, sid: str) -> None:
        payload = {
            "type": "subscribe",
            "request_id": str(uuid.uuid4()),
            "session_id": sid,
            "agent_ids": ["main"],
        }
        await self._raw_send(ws, payload)
        if self._ws is ws:
            self._subscribed_on_conn.add(sid)

    def ensure_subscribed(self, session_id: str) -> None:
        sid = str(session_id or "").strip()
        if not sid:
            return
        self._desired_sessions.add(sid)
        if websockets is None and self._connect_fn is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._connected and self._ws is not None and sid not in self._subscribed_on_conn:
            ws = self._ws
            self._track_io(loop.create_task(self._send_subscribe_on(ws, sid)))
        if not self._auto_connect:
            return
        if self._task is None or self._task.done():
            try:
                from . import backend
                if not backend.is_kimi() and self._connect_fn is None:
                    return
            except Exception:
                pass
            self.start()

    async def _reconcile_loop(self) -> None:
        while not self._stopped:
            try:
                await asyncio.sleep(_RECONCILE_INTERVAL_S)
                self._reconcile_watcher_sessions()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("kimi native ws reconcile failed", exc_info=True)

    def _reconcile_watcher_sessions(self) -> None:
        try:
            from . import kimi_native_watcher
            states = getattr(kimi_native_watcher.watcher, "_states", {}) or {}
            for sid, act in list(states.items()):
                if sid and act and act != "idle":
                    self.ensure_subscribed(sid)
        except Exception:
            log.debug("kimi native ws watcher reconcile skipped", exc_info=True)

    def _schedule_reconnect_recovery(self) -> None:
        """重连成功后对未终结且无在途 runner 的 native compact 做恢复检查。

        有在途 runner 的 operation 会通过重订阅后的 turns 快照 / agent / item 事件
        自动收到补发证据，不在此打断；无 runner 的（桥重启遗留）才调 recover。
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _job():
            try:
                from . import operation_manager
                mgr = operation_manager.op_manager
                with mgr._lock:
                    rows = mgr._db().execute(
                        "SELECT operation_id, meta_json FROM operations "
                        "WHERE kind='compact' AND state IN ('accepted','queued','running') "
                        "ORDER BY rowid ASC").fetchall()
                pending_meta = []
                for r in rows:
                    oid = r["operation_id"]
                    if oid in mgr._tasks:
                        continue
                    try:
                        meta = json.loads(r["meta_json"] or "{}")
                    except Exception:
                        meta = {}
                    if isinstance(meta, dict) and meta.get("driver") == "kimi-native":
                        pending_meta.append(meta)
                        for sid in self._desired_sessions:
                            pass
                if not pending_meta:
                    return
                from . import compact_drivers
                for row_op in await mgr.recover_on_startup(
                        lambda rec: (
                            compact_drivers.recover_kimi_native_compact(rec)
                            if (rec.get("meta") or {}).get("driver") == "kimi-native"
                            else None)):
                    log.info("kimi native compact recovered on WS reconnect: %s",
                             row_op.get("operation_id"))
            except Exception:
                log.debug("reconnect compact recovery check failed", exc_info=True)

        self._track_io(loop.create_task(_job()))

    # ---------- 广播 ----------
    def _broadcast(self, session_id: str, ops: list[dict]) -> None:
        if not ops or not session_id:
            return
        for op in ops:
            op.setdefault("sessionId", session_id)
        fn = self._broadcast_fn
        if fn is None:
            from . import ws
            fn = ws.hub.broadcast_session_ops
        try:
            res = fn(session_id, ops)
        except RuntimeError:
            return
        except Exception:
            log.exception("kimi native ws broadcast failed for %s", session_id)
            return
        if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                res.close() if asyncio.iscoroutine(res) else None
                return
            self._track_io(res)

    def _store_usage_snapshot(self, session_id: str, usage_op: dict) -> None:
        self._usage_cache[session_id] = usage_op
        try:
            from . import operation_manager
            operation_manager.op_manager._usage_cache[session_id] = dict(usage_op)
        except Exception:
            pass

    # ---------- 事件总线 ----------
    def subscribe_events(self, session_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(session_id, set()).add(q)
        return q

    def subscribe_compact_events(self, session_id: str) -> asyncio.Queue:
        return self.subscribe_events(session_id)

    def unsubscribe_compact_events(self, session_id: str, q: asyncio.Queue) -> None:
        self.unsubscribe_events(session_id, q)

    def unsubscribe_events(self, session_id: str, q: asyncio.Queue) -> None:
        subs = self._subscribers.get(session_id)
        if subs is not None:
            subs.discard(q)
            if not subs:
                self._subscribers.pop(session_id, None)

    def _publish_event(self, session_id: str, ev: dict) -> None:
        if not session_id:
            return
        now = time.time()
        try:
            mono = asyncio.get_running_loop().time()
        except RuntimeError:
            mono = time.monotonic()
        ev.setdefault("received_at", now)
        ev.setdefault("received_mono", mono)
        self._history.setdefault(
            session_id, deque(maxlen=_HISTORY_LIMIT)).append(ev)
        for q in list(self._subscribers.get(session_id, ())):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                log.warning("kimi native ws subscriber queue full for %s", session_id)

    async def wait_compact_event(self, session_id: str, predicate,
                                 timeout: float = 30.0) -> dict | None:
        for ev in list(self._history.get(session_id, ())):
            try:
                if predicate(ev):
                    return ev
            except Exception:
                continue
        q = self.subscribe_events(session_id)
        deadline = asyncio.get_running_loop().time() + float(timeout)
        try:
            while True:
                remain = deadline - asyncio.get_running_loop().time()
                if remain <= 0:
                    return None
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=remain)
                except asyncio.TimeoutError:
                    return None
                if predicate(ev):
                    return ev
        finally:
            self.unsubscribe_events(session_id, q)

    # ---------- 查询接口 ----------
    def is_ws_connected(self) -> bool:
        return bool(self._connected and self._ws is not None)

    def get_agent_state(self, session_id: str) -> dict | None:
        st = self._agent_state.get(session_id)
        return copy.deepcopy(st) if st is not None else None

    def get_cached_usage(self, session_id: str) -> dict | None:
        op = self._usage_cache.get(session_id)
        return dict(op) if op is not None else None

    def get_recent_events(self, session_id: str) -> list[dict]:
        return list(self._history.get(session_id, ()))

    def get_cached_compaction_items(self, session_id: str) -> list[dict]:
        items = self._items_cache.get(session_id) or {}
        return [copy.deepcopy(v) for v in items.values()]

    def get_known_compaction_item_ids(self, session_id: str) -> set[str]:
        return set((self._items_cache.get(session_id) or {}).keys())

    def _cache_item(self, session_id: str, item: dict) -> None:
        iid = item.get("item_id") or item.get("id")
        if not session_id or not iid:
            return
        bucket = self._items_cache.setdefault(session_id, {})
        if iid in bucket:
            bucket.pop(iid, None)
        bucket[iid] = copy.deepcopy(item)
        while len(bucket) > _ITEM_CACHE_LIMIT:
            bucket.pop(next(iter(bucket)))

    # ---------- 帧分发 ----------
    def handle_frame(self, d: Any) -> FrameResult:
        ops: FrameResult = FrameResult()
        if isinstance(d, (str, bytes)):
            try:
                d = json.loads(d)
            except Exception:
                return ops
        if not isinstance(d, dict):
            return ops
        ftype = d.get("type")

        if ftype == "ping":
            ws = self._ws
            if ws is not None:
                async def _pong():
                    try:
                        await self._raw_send(ws, {"type": "pong"})
                    except Exception:
                        pass
                try:
                    asyncio.get_running_loop().create_task(_pong())
                except RuntimeError:
                    pass
            return ops

        if ftype == "response":
            code = d.get("code")
            if code is None and isinstance(d.get("payload"), dict):
                code = d["payload"].get("code")
            if code not in (0, None):
                log.warning("kimi native ws subscribe response code=%s msg=%s",
                            code, d.get("msg") or d.get("message") or d)
            return ops

        if ftype == "context":
            self._handle_context(d, ops)
            return ops

        if ftype == "agent":
            self._handle_agent(d, ops)
            return ops

        if ftype in ("item", "item.started", "item.ended", "item_updated"):
            it = d.get("item") or {}
            if ftype == "item" and not it:
                return ops
            if not isinstance(it, dict) or not it:
                return ops
            if _is_compaction_item(it):
                sid = _session_id_of(d, it.get("session_id"))
                self._cache_item(sid, it)
                ev = {
                    "event_type": "item",
                    "type": ftype,
                    "ws_type": ftype,
                    "session_id": sid,
                    "item": copy.deepcopy(it),
                    "from_snapshot": False,
                }
                for k in ("item_id", "kind", "status", "outcome", "tokens_before",
                          "tokens_after", "compacted_count", "error", "created_at"):
                    ev[k] = it.get(k)
                self._publish_event(sid, ev)
            return ops

        if ftype in ("turns", "turn"):
            self._handle_turns_like(d, ops)
            return ops

        if ftype == "notice":
            level = d.get("level")
            code = d.get("code")
            if code == "compaction.cancelled" or level == "error":
                sid = _session_id_of(d)
                notice = {
                    "level": level,
                    "title": d.get("title"),
                    "code": code,
                    "detail": d.get("detail"),
                }
                ev = {
                    "event_type": "notice",
                    "session_id": sid,
                    "notice": notice,
                    "level": level,
                    "title": d.get("title"),
                    "code": code,
                    "detail": d.get("detail"),
                    "event_created_at": d.get("event_created_at") or d.get("created_at"),
                    "from_snapshot": False,
                }
                self._publish_event(sid, ev)
            return ops

        try:
            from . import native_event_log
            native_event_log.record_for_session(
                _session_id_of(d), f"kimi_ws:{ftype}", d)
        except Exception:
            log.debug("kimi native ws event archive failed", exc_info=True)
        return ops

    process_frame = handle_frame

    def _handle_context(self, d: dict, ops: FrameResult) -> None:
        sid = _session_id_of(d)
        src = d
        if "context_tokens" not in d and "max_context_tokens" not in d:
            if isinstance(d.get("context"), dict):
                src = d["context"]
            elif isinstance(d.get("payload"), dict):
                src = d["payload"]
        used = _positive_int(src.get("context_tokens"))
        max_t = _positive_int(src.get("max_context_tokens"))
        usage_op = {
            "op": "context.usage",
            "sessionId": sid,
            "usedTokens": used,
            "maxTokens": max_t,
            "isEstimate": False,
            "source": "kimi_native_ws",
            "observedAt": _now_iso(),
        }
        batch = [usage_op]
        ops.append(usage_op)
        agent_meta: dict[str, int] = {}
        if used is not None:
            agent_meta["contextTokens"] = used
        if max_t is not None:
            agent_meta["maxContextTokens"] = max_t
        if agent_meta:
            meta_op = {
                "op": "meta.merge",
                "sessionId": sid,
                "meta": {"agent": agent_meta},
            }
            batch.append(meta_op)
            ops.append(meta_op)
        if sid:
            self._store_usage_snapshot(sid, usage_op)
            self._broadcast(sid, batch)

    def _handle_agent(self, d: dict, ops: FrameResult) -> None:
        sid = _session_id_of(d)
        src = d
        if "compacting" not in d:
            if isinstance(d.get("agent"), dict):
                src = d["agent"]
            elif isinstance(d.get("payload"), dict):
                src = d["payload"]
        compacting = bool(src.get("compacting", False))
        pending = src.get("pending_compaction")
        if not isinstance(pending, dict):
            pending = None
        status_val = src.get("status")

        prev = self._agent_state.get(sid)
        prev_compacting = bool(prev.get("compacting")) if prev else False

        st = dict(src) if isinstance(src, dict) else {}
        st.update({
            "compacting": compacting,
            "pending_compaction": copy.deepcopy(pending),
            "status": status_val,
        })
        if "compacting_started_at" not in st:
            st["compacting_started_at"] = src.get("compacting_started_at")
        if sid:
            self._agent_state[sid] = copy.deepcopy(st)

            ev = {
                "event_type": "agent",
                "type": "agent",
                "session_id": sid,
                "data": copy.deepcopy(st),
                "compacting": compacting,
                "pending_compaction": copy.deepcopy(pending),
                "compacting_started_at": st.get("compacting_started_at"),
                "status": status_val,
                "from_snapshot": False,
            }
            self._publish_event(sid, ev)

            if prev_compacting != compacting:
                from . import operation_manager
                st_op = operation_manager._status_op(sid, compacting, "kimi-native")
                caps = st_op.get("capabilities")
                if isinstance(caps, dict):
                    caps["contextUsage"] = "supported"
                ops.append(st_op)
                self._broadcast(sid, [st_op])

    def _handle_turns_like(self, d: dict, ops: FrameResult) -> None:
        ftype = d.get("type")
        if ftype == "turns":
            raw_turns = d.get("turns")
            if raw_turns is None and isinstance(d.get("payload"), dict):
                raw_turns = d["payload"].get("turns")
            if isinstance(raw_turns, dict):
                raw_turns = raw_turns.get("turns") or []
            turns = raw_turns if isinstance(raw_turns, list) else []
            top_sid = _session_id_of(d)
            for turn in turns:
                if not isinstance(turn, dict):
                    continue
                items = turn.get("items") or []
                for it in items:
                    if _is_compaction_item(it):
                        sid = _session_id_of(it, _session_id_of(turn, top_sid))
                        self._push_snapshot_item(sid, it, True)
            return

        tobj = d.get("turn")
        if not isinstance(tobj, dict):
            tobj = d
        top_sid = _session_id_of(d, tobj.get("session_id"))
        items = tobj.get("items")
        if items is None and _is_compaction_item(tobj):
            items = [tobj]
        for it in items or []:
            if _is_compaction_item(it):
                sid = _session_id_of(it, top_sid)
                self._push_snapshot_item(sid, it, False)

    def _push_snapshot_item(self, sid: str, it: dict, from_snapshot: bool) -> None:
        self._cache_item(sid, it)
        ev = {
            "event_type": "item",
            "type": "item",
            "ws_type": "turns" if from_snapshot else "turn",
            "session_id": sid,
            "item": copy.deepcopy(it),
            "from_snapshot": from_snapshot,
        }
        for k in ("item_id", "kind", "status", "outcome", "tokens_before",
                  "tokens_after", "compacted_count", "error", "created_at"):
            ev[k] = it.get(k)
        self._publish_event(sid, ev)


# 模块级默认单例与便捷函数（供 main/compact_drivers/ws 与测试直接使用）
manager = KimiNativeWsManager()
default_manager = manager


def start() -> asyncio.Task | None:
    return manager.start()


async def stop() -> None:
    await manager.stop()


def ensure_subscribed(session_id: str) -> None:
    return manager.ensure_subscribed(session_id)


def handle_frame(d: Any) -> FrameResult:
    return manager.handle_frame(d)


def process_frame(d: Any) -> FrameResult:
    return manager.handle_frame(d)


def is_ws_connected() -> bool:
    return manager.is_ws_connected()


def get_agent_state(session_id: str) -> dict | None:
    return manager.get_agent_state(session_id)


def get_cached_usage(session_id: str) -> dict | None:
    return manager.get_cached_usage(session_id)


def get_usage(session_id: str) -> dict | None:
    return manager.get_cached_usage(session_id)


def get_recent_events(session_id: str) -> list[dict]:
    return manager.get_recent_events(session_id)


def get_cached_compaction_items(session_id: str) -> list[dict]:
    return manager.get_cached_compaction_items(session_id)


def get_known_compaction_item_ids(session_id: str) -> set[str]:
    return manager.get_known_compaction_item_ids(session_id)


def subscribe_events(session_id: str) -> asyncio.Queue:
    return manager.subscribe_events(session_id)


def unsubscribe_events(session_id: str, q: asyncio.Queue) -> None:
    return manager.unsubscribe_events(session_id, q)


def subscribe_compact_events(session_id: str) -> asyncio.Queue:
    return manager.subscribe_events(session_id)


def unsubscribe_compact_events(session_id: str, q: asyncio.Queue) -> None:
    return manager.unsubscribe_events(session_id, q)


def subscribe(session_id: str) -> asyncio.Queue:
    return manager.subscribe_events(session_id)


def unsubscribe(session_id: str, q: asyncio.Queue) -> None:
    return manager.unsubscribe_events(session_id, q)


async def wait_compact_event(session_id: str, predicate,
                             timeout: float = 30.0) -> dict | None:
    return await manager.wait_compact_event(session_id, predicate, timeout)
