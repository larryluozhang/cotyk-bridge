"""native 会话主 wire 的 turn 终态广播（native-turn-events-01）。

背景（2026-12-24 `session_8c960a94` 实证）：native 会话（Kimi 原生 CLI）的
事件不经桥——桥只做 HTTP 透传，没有任何 WS 广播，客户端只能靠 15-30s 一次
的 `/prompts` 轮询看 active/queued。而原生 CLI 在 429/5xx 时会内部重试（实测
两次尝试间隔 600s、整轮 ~11 分半），期间 prompt 一直报 `running`：客户端
干转圈、无任何错误提示。SDK 路径不同：`kimi_sdk_backend._turn` 失败会直接
`broadcast_ops(llm.failed + turn.upsert failed)`。

本模块按字节偏移增量 tail 各 native 会话的 `agents/main/wire.jsonl`，把
turn 级事件翻成桥的 WS op（帧形与 SDK 路径一致，客户端 `WsClient.kt` 已支持）：
- `step.end` finishReason=error → `llm.failed`（提前结束转圈，不等重试耗尽）
- `turn.ended` reason=failed → `llm.failed` + `turn.upsert{state:failed}`
- `turn.ended` completed/cancelled → `turn.upsert{state:...}`

排除 SDK（bridge_owned）会话：SDK 路径自己会广播，避免重复。
启动首轮只建偏移基线（历史 turn 不补发）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

from . import backend, session_meta

log = logging.getLogger("uvicorn")

_DEFAULT_INTERVAL_S = 5.0

_EARLY_FAIL_MESSAGE = (
    "模型调用失败（上游返回错误）；原生 CLI 可能继续重试，"
    "如长时间无响应请切换模型后重试")


def _interval() -> float:
    try:
        return max(0.5, float(
            os.environ.get("BRIDGE_NATIVE_TURN_EVENTS_INTERVAL_S", "")))
    except ValueError:
        return _DEFAULT_INTERVAL_S


def _wires_root() -> Path:
    from . import wire_canonical
    return wire_canonical.SESSIONS_ROOT


def _is_sdk_owned(session_id: str) -> bool:
    """SDK（bridge_owned）会话由 kimi_sdk_backend 自己广播，本模块跳过。"""
    try:
        m = session_meta.get(session_id)
    except Exception:
        m = {}
    origin = m.get("origin") or ""
    if origin == "bridge_native":
        return False
    if origin == "bridge_owned":
        return True
    if (m.get("kimi_adapter") or "").startswith("kimi-agent-sdk"):
        return True
    try:
        if session_id in getattr(backend.registry(), "sessions", {}):
            return True
    except Exception:
        pass
    return False


def _err_of(ev: dict) -> tuple[str, str]:
    """从 turn.ended.error 提取 (code, message)，兼容 dict/str/缺省。"""
    e = ev.get("error")
    if isinstance(e, dict):
        code = str(e.get("code") or e.get("name") or e.get("type") or "")
        msg = str(e.get("message") or e.get("msg") or "")
        return code, msg
    if isinstance(e, str):
        return "", e
    return "", ""


class _MainTail:
    """单个会话 agents/main/wire.jsonl 的字节偏移 tail 状态。"""

    def __init__(self) -> None:
        self.offset = 0
        self.buf = b""
        self.inode: int | None = None
        self.emitted: set = set()


class NativeTurnEventWatcher:
    """后台周期扫描 native 会话主 wire 并广播 turn 级 op。

    可测试性：`wires_fn` / `broadcast_fn` / `interval_fn` / `sleep_fn` /
    `sdk_owned_fn` 均可注入；`scan_once()` 同步完成磁盘增量读取。
    """

    def __init__(self, wires_fn=None, broadcast_fn=None,
                 interval_fn=None, sleep_fn=None, sdk_owned_fn=None) -> None:
        self._wires_fn = wires_fn or self._default_wires
        self._broadcast = broadcast_fn or self._default_broadcast
        self._interval_fn = interval_fn or _interval
        self._sleep = sleep_fn or asyncio.sleep
        self._sdk_owned = sdk_owned_fn or _is_sdk_owned
        self._task: asyncio.Task | None = None
        self._tails: dict[tuple[str, str], _MainTail] = {}
        self._baseline_done = False
        self._pending: set[asyncio.Task] = set()

    # ---------- 默认接线 ----------
    @staticmethod
    def _default_wires() -> list[tuple[str, Path]]:
        root = _wires_root()
        out: list[tuple[str, Path]] = []
        try:
            wd_dirs = [d for d in root.iterdir() if d.is_dir()]
        except OSError:
            return out
        for wd in wd_dirs:
            try:
                for sd in wd.iterdir():
                    wire = sd / "agents" / "main" / "wire.jsonl"
                    if sd.is_dir() and wire.is_file():
                        out.append((sd.name, wire))
            except OSError:
                continue
        return out

    @staticmethod
    async def _default_broadcast(session_id: str, ops: list[dict]) -> None:
        from .ws import hub
        await hub.broadcast_ops(session_id, ops)

    # ---------- 生命周期 ----------
    def start(self) -> asyncio.Task | None:
        if self._task is not None and not self._task.done():
            return self._task
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._task = asyncio.create_task(
            self._run(), name="native-turn-event-watcher")
        return self._task

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("native turn event watcher 停止异常")
        await self.flush()

    async def flush(self) -> None:
        while self._pending:
            done = [t for t in self._pending if t.done()]
            if done:
                self._pending.difference_update(done)
                if not self._pending:
                    break
            await asyncio.gather(*list(self._pending), return_exceptions=True)

    async def _run(self) -> None:
        while True:
            try:
                # 磁盘扫描放到线程池；广播必须回到事件循环上 await——
                # to_thread 工作线程没有运行中 loop，原先在 scan_once 里
                # create_task 会抛 RuntimeError 被吞掉，协程 never awaited
                # （2026-12-24 重启后日志实证，广播实际未发出）。
                batches = await asyncio.to_thread(self.scan_once)
                if batches:
                    await self.dispatch(batches)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("native turn event watcher 扫描异常")
            await self._sleep(self._interval_fn())

    async def dispatch(self, batches: list[tuple[str, list[dict]]]) -> None:
        """在事件循环上广播扫描结果（sync broadcast 也兼容，供测试直调）。"""
        for sid, ops in batches:
            try:
                res = self._broadcast(sid, ops)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                log.exception("native turn event 广播失败 %s", sid)

    # ---------- 增量扫描 ----------
    def _read_new_lines(self, tail: _MainTail, wire: Path) -> list[dict]:
        try:
            st = wire.stat()
        except OSError:
            return []
        if tail.inode is not None and (tail.inode != st.st_ino
                                       or st.st_size < tail.offset):
            # 文件被截断/重建：从头重读（emitted 去重防止历史事件重播）
            tail.offset = 0
            tail.buf = b""
        tail.inode = st.st_ino
        if st.st_size == tail.offset and not tail.buf:
            return []
        try:
            with wire.open("rb") as f:
                f.seek(tail.offset)
                chunk = f.read()
        except OSError:
            return []
        tail.offset += len(chunk)
        data = tail.buf + chunk
        lines = data.split(b"\n")
        tail.buf = lines.pop()  # 最后一段无换行 = 半行，留待下轮
        out: list[dict] = []
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out

    def scan_once(self, *, dispatch: bool = False) -> list[tuple[str, list[dict]]]:
        """扫一轮全部 native 会话主 wire，返回 [(sid, ops), ...]。

        默认只读盘不广播（生产由 _run 在事件循环上 await dispatch 发出）；
        dispatch=True 时同步尝试派发（仅旧式同步调用/测试用）。
        """
        batches: list[tuple[str, list[dict]]] = []
        first_scan = not self._baseline_done
        seen_tails: set[tuple[str, str]] = set()
        for sid, wire in self._wires_fn():
            if not sid or not isinstance(wire, Path):
                continue
            try:
                if self._sdk_owned(sid):
                    continue
            except Exception:
                continue
            key = (sid, str(wire))
            seen_tails.add(key)
            tail = self._tails.get(key)
            if tail is None:
                tail = _MainTail()
                self._tails[key] = tail
                if first_scan:
                    # 启动基线：已存在内容不补发（历史 turn 不重播）
                    try:
                        st = wire.stat()
                        tail.offset, tail.inode = st.st_size, st.st_ino
                    except OSError:
                        pass
                    continue
            lines = self._read_new_lines(tail, wire)
            if not lines:
                continue
            ops: list[dict] = []
            for line in lines:
                ops.extend(self._ops_for_line(tail, line))
            if ops:
                batches.append((sid, ops))
                if dispatch:
                    self._dispatch(sid, ops)
        for key in list(self._tails):
            if key not in seen_tails:
                del self._tails[key]
        self._baseline_done = True
        return batches

    def _ops_for_line(self, tail: _MainTail, line: dict) -> list[dict]:
        t = line.get("type")
        if t == "context.append_loop_event":
            ev = line.get("event") or {}
            if ev.get("type") != "step.end" or ev.get("finishReason") != "error":
                return []
            key = ("step.end", ev.get("turnId"), ev.get("step"), ev.get("uuid"))
            if key in tail.emitted:
                return []
            tail.emitted.add(key)
            return [{"op": "llm.failed", "agent_id": "main",
                     "reason": "upstream_error",
                     "error": _EARLY_FAIL_MESSAGE}]
        if t == "turn.ended":
            key = ("turn.ended", line.get("turnId"))
            if key in tail.emitted:
                return []
            tail.emitted.add(key)
            reason = line.get("reason") or ""
            if reason == "failed":
                code, msg = _err_of(line)
                err = msg or code or "模型调用失败"
                return [
                    {"op": "llm.failed", "agent_id": "main",
                     "reason": code or "failed", "error": err},
                    {"op": "turn.upsert", "turn": {"state": "failed",
                                                   "error": err}},
                ]
            state = "cancelled" if reason == "cancelled" else "completed"
            return [{"op": "turn.upsert", "turn": {"state": state}}]
        return []

    def _dispatch(self, sid: str, ops: list[dict]) -> None:
        try:
            res = self._broadcast(sid, ops)
            if asyncio.iscoroutine(res):
                t = asyncio.get_running_loop().create_task(res)
                self._pending.add(t)
                t.add_done_callback(self._pending.discard)
        except RuntimeError:
            # 同步测试无运行中循环：ops 已由 scan_once 返回值带回
            pass
        except Exception:
            log.exception("native turn event 广播失败 %s", sid)


watcher = NativeTurnEventWatcher()


def start() -> asyncio.Task | None:
    if not backend.is_kimi():
        return None
    return watcher.start()


async def stop() -> None:
    await watcher.stop()


def _compaction_cancel_parts(ev: dict) -> tuple[str, str | None]:
    """从 full_compaction.cancel 提取 (message, providerCode)。"""
    err = ev.get("error")
    message = ""
    provider_code = None
    if isinstance(err, dict):
        message = str(err.get("message") or err.get("msg") or "").strip()
        cause = err.get("cause")
        cause_code = cause.get("code") if isinstance(cause, dict) else None
        provider_code = (cause_code or err.get("providerCode")
                         or err.get("code") or err.get("name") or None)
    elif isinstance(err, str):
        message = err.strip()
    elif err is not None and not isinstance(err, (bool, int, float)):
        message = str(err).strip()
    return message, provider_code


def _compaction_token_stats(ev: dict) -> dict:
    """从 complete 或 context.apply_compaction 提取 camelCase token 统计。"""
    merged = ev.get("result") if isinstance(ev.get("result"), dict) else ev
    return {
        "tokensBefore": merged.get("tokensBefore",
                                   merged.get("tokens_before")),
        "tokensAfter": merged.get("tokensAfter",
                                  merged.get("tokens_after")),
        "compactedCount": merged.get("compactedCount",
                                     merged.get("compacted_count")),
    }


def read_compaction_window(wire_path, start_offset: int = 0,
                           start_inode: int | None = None) -> dict:
    """读取 wire.jsonl 从 start_offset 起的完整行（以换行结尾）。

    返回 {"records": list[dict], "inconsistent": bool, "next_offset": int,
    "inode": int | None, "file_size": int}。inode 不同或 file_size <
    start_offset 时 inconsistent=True，且不返回不可信区间记录。
    """
    result = {
        "records": [],
        "inconsistent": False,
        "next_offset": int(start_offset or 0),
        "inode": None,
        "file_size": 0,
    }
    if not wire_path:
        result["inconsistent"] = True
        return result
    path = Path(wire_path)
    try:
        st = path.stat()
    except OSError:
        result["inconsistent"] = True
        return result
    offset = int(start_offset or 0)
    result["inode"] = st.st_ino
    result["file_size"] = st.st_size
    if (start_inode is not None and st.st_ino != int(start_inode)) or st.st_size < offset:
        result["inconsistent"] = True
        return result
    try:
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        result["inconsistent"] = True
        return result
    last_nl = data.rfind(b"\n")
    if last_nl < 0:
        result["next_offset"] = offset
        return result
    chunk = data[: last_nl + 1]
    result["next_offset"] = offset + len(chunk)
    records: list[dict] = []
    for raw in chunk.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(obj, dict):
            records.append(obj)
    result["records"] = records
    return result


def evaluate_compact_records(records: list[dict]) -> dict:
    """配对 wire 区间的 full_compaction.begin → complete / cancel。

    返回 {"state": ..., "error": dict|None, "result": dict|None,
    "code": str|None, "message": str|None, "providerCode": str|None}：
    - state: "succeeded" / "failed" / "cancelled" / "pairing_ambiguous" / None(未完)
    - code: 失败/取消的 error.code（兼容调用方直接读顶层 code）
    """
    begin_count = 0
    in_open = False
    completed = 0
    last_result: dict | None = None
    apply_stats: dict | None = None
    outcome_state: str | None = None
    outcome_error: dict | None = None

    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        if rtype == "full_compaction.begin":
            if in_open:
                return {
                    "state": "pairing_ambiguous",
                    "code": "compact.pairing_ambiguous",
                    "error": {
                        "code": "compact.pairing_ambiguous",
                        "message": "wire 区间未完结再次出现 full_compaction.begin",
                        "providerCode": None,
                    },
                    "result": None,
                    "message": "wire 区间未完结再次出现 full_compaction.begin",
                    "providerCode": None,
                }
            begin_count += 1
            in_open = True
        elif rtype == "context.apply_compaction":
            if in_open or outcome_state == "succeeded":
                apply_stats = _compaction_token_stats(rec)
        elif rtype == "full_compaction.complete":
            if in_open:
                in_open = False
                completed += 1
                res = _compaction_token_stats(rec)
                if apply_stats is not None:
                    for k, v in apply_stats.items():
                        if res.get(k) is None and v is not None:
                            res[k] = v
                last_result = res
                outcome_state = "succeeded"
                outcome_error = None
            else:
                # 未配对 begin 的 complete（如外部压缩收尾）：仍记录供兜底
                last_result = _compaction_token_stats(rec)
        elif rtype == "full_compaction.cancel":
            if in_open or outcome_state is None:
                in_open = False
                msg, provider_code = _compaction_cancel_parts(rec)
                if msg:
                    outcome_state = "failed"
                    outcome_error = {
                        "code": "provider.compaction_failed",
                        "message": msg,
                        "providerCode": provider_code,
                    }
                else:
                    outcome_state = "cancelled"
                    outcome_error = {
                        "code": "operation.cancelled",
                        "message": "Compaction cancelled",
                        "providerCode": None,
                    }

    if outcome_state == "succeeded":
        res = last_result or {
            "tokensBefore": None, "tokensAfter": None, "compactedCount": None}
        if apply_stats is not None:
            for k, v in apply_stats.items():
                if res.get(k) is None and v is not None:
                    res[k] = v
        return {
            "state": "succeeded",
            "code": None,
            "error": None,
            "result": res,
            "message": None,
            "providerCode": None,
        }
    if outcome_state in ("failed", "cancelled"):
        return {
            "state": outcome_state,
            "code": (outcome_error or {}).get("code"),
            "error": outcome_error,
            "result": None,
            "message": (outcome_error or {}).get("message"),
            "providerCode": (outcome_error or {}).get("providerCode"),
        }
    return {
        "state": None,
        "code": None,
        "error": None,
        "result": None,
        "message": None,
        "providerCode": None,
        "begin_count": begin_count,
        "completed_count": completed,
        "in_open": in_open,
    }
