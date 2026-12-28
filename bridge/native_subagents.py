"""原生 Kimi（:58627）子代理实时事件监听（FEAT-UNIFIED-SUBAGENTS）。

原生 CLI 的子代理落盘在 `<session_dir>/agents/<aid>/wire.jsonl`（元数据在
`<session_dir>/state.json` 的 `agents[aid]` 或子目录 `meta.json`）。本模块按
字节偏移增量 tail 各子代理 wire（含未写完的半行缓冲），把新增事件翻译为
与 Kimi SDK 完全同构的 `subagent.started` / `subagent.event` /
`subagent.finished`，经 `hub.broadcast_ops(session_id, ops)` 广播。

设计要点：
- 兼容两种 wire 方言：SDK/kimi-cli v1.1 `{"timestamp", "message": {type, payload}}`
  与原生 v1.5 扁平 `{"type": "context.append_loop_event", "event": ...}`。
- 首轮基线：服务启动前已存在的子代理只记录偏移与元数据（若尚未 finished 且
  wire 已有内容，补发 started 让桌面端可见；已完成的历史子代理不刷历史事件）。
- 轮次隔离：只扫 `agents/` 下非 `main` 的合法 agent_id 目录；防符号链接逃逸；
  无运行中事件循环时静默跳过广播（同步单测可直调 `scan_once()`）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import backend, wire_canonical
from .claude_subagents import SubagentOpsTracker, valid_agent_id

log = logging.getLogger("uvicorn")

_DEFAULT_INTERVAL_S = 5.0
_TZ8 = timezone(timedelta(hours=8))


def _interval() -> float:
    try:
        return max(0.5, float(os.environ.get("BRIDGE_NATIVE_SUBAGENT_INTERVAL_S", "")))
    except ValueError:
        return _DEFAULT_INTERVAL_S


def _iso(ts) -> str:
    if ts is None:
        return ""
    try:
        v = float(ts)
        if v > 1e12:
            v /= 1000.0
        return datetime.fromtimestamp(v, _TZ8).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _safe_child(base: Path, name: str) -> Path | None:
    if not name or name in (".", "..") or os.path.isabs(name):
        return None
    root = _resolved_root(base)
    lexical = Path(os.path.normpath(os.path.abspath(os.fspath(root / name))))
    if lexical.parent != root:
        return None
    try:
        if not (root / name).is_symlink():
            return lexical
        target = lexical.resolve()
    except (OSError, RuntimeError):
        return None
    return target if target.parent == root else None


@lru_cache(maxsize=256)
def _resolved_root(base: Path) -> Path:
    return base.resolve()


def _read_state_agents(session_dir: Path) -> dict:
    """读会话 state.json 的 agents 表（native v1.5 无子目录 meta.json）。"""
    try:
        data = json.loads((session_dir / "state.json").read_text(encoding="utf-8"))
        agents = data.get("agents") if isinstance(data, dict) else None
        return agents if isinstance(agents, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_agent_meta(session_dir: Path, aid: str, state_agents: dict) -> dict:
    meta: dict = {}
    adir = _safe_child(session_dir / "agents", aid)
    if adir is not None:
        mp = adir / "meta.json"
        if mp.is_file():
            try:
                loaded = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
    st = state_agents.get(aid)
    if isinstance(st, dict):
        labels = st.get("labels") if isinstance(st.get("labels"), dict) else {}
        meta.setdefault("subagent_type", st.get("agentType") or st.get("type")
                        or labels.get("agentType") or labels.get("subagent_type") or "")
        model = st.get("model") or labels.get("model")
        if isinstance(model, str) and model.strip():
            meta.setdefault("model", model.strip())
        if st.get("parentAgentId") or labels.get("parentAgentId"):
            meta.setdefault("parent_agent_id", st.get("parentAgentId") or labels.get("parentAgentId"))
        if labels.get("swarmItem"):
            meta.setdefault("description", labels["swarmItem"])
    if not meta.get("subagent_type"):
        meta["subagent_type"] = "subagent"
    return meta


def _extract_turn_prompt(line: dict) -> str:
    """从首行 turn.prompt / TurnBegin 提取任务描述。"""
    t = line.get("type")
    if t == "turn.prompt":
        inp = line.get("input") or line.get("prompt") or ""
        if isinstance(inp, list):
            return "".join(str(b.get("text", "")) for b in inp if isinstance(b, dict))
        return str(inp)
    msg = line.get("message")
    if isinstance(msg, dict) and msg.get("type") in ("TurnBegin", "SteerInput"):
        p = msg.get("payload") or {}
        inp = p.get("user_input") or ""
        if isinstance(inp, list):
            return "".join(str(b.get("text", "")) for b in inp if isinstance(b, dict))
        return str(inp)
    return ""


def parse_wire_line(line: dict) -> tuple[str, dict, str] | None:
    """把一行 wire 归一为 (kind, event, event_type)。

    kind ∈ {"started", "event", "finished", "ignore"}。
    """
    if not isinstance(line, dict):
        return None
    t = line.get("type")
    if t == "metadata":
        return None
    # v1.1 包装帧：{"timestamp", "message": {"type", "payload"}}
    msg = line.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("type"), str):
        mt = msg["type"]
        payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
        ev = {**payload, "type": payload.get("type") or mt}
        if mt in ("TurnBegin", "SteerInput"):
            return "started", ev, mt
        if mt == "TurnEnd":
            return "finished", ev, mt
        return "event", ev, mt

    # 原生 v1.5 扁平帧
    if t in ("turn.prompt", "task.started"):
        return "started", dict(line), t or "started"
    if t in ("turn.ended", "task.terminated"):
        return "finished", dict(line), t or "finished"
    if t == "context.append_message":
        m = line.get("message") or {}
        if m.get("role") == "user":
            return "started", m, "user_message"
        return "event", m, "message"
    if t == "context.append_loop_event":
        ev = line.get("event") or {}
        if not isinstance(ev, dict):
            return None
        et = str(ev.get("type") or "loop_event")
        if et == "step.begin":
            return "started", ev, et
        return "event", ev, et
    if t == "usage.record":
        return "event", dict(line), t
    if isinstance(t, str) and t:
        return "event", dict(line), t
    return None


def _is_finished(line: dict) -> bool:
    if line.get("type") in ("turn.ended", "task.terminated"):
        return True
    msg = line.get("message")
    return isinstance(msg, dict) and msg.get("type") == "TurnEnd"


class _AgentTail:
    """单个子代理 wire.jsonl 的字节偏移 tail 状态。"""

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self.offset = 0
        self.buf = b""
        self.inode: int | None = None
        self.subagent_type = ""
        self.parent_tool_call_id = ""
        self.model = ""
        self.last_usage: dict = {}
        self.seen_lines = 0


def _extract_model(lines: list[dict]) -> str:
    """从 wire 早期行提取顶层 model（原生 wire 记录的是完整模型标识字符串，
    原样透传，不剥前缀不写死映射）。"""
    for line in lines:
        if not isinstance(line, dict):
            continue
        for key in ("model",):
            m = line.get(key)
            if isinstance(m, str) and m.strip():
                return m.strip()
        msg = line.get("message")
        if isinstance(msg, dict):
            m = msg.get("model")
            if isinstance(m, str) and m.strip():
                return m.strip()
            pl = msg.get("payload")
            if isinstance(pl, dict):
                m = pl.get("model")
                if isinstance(m, str) and m.strip():
                    return m.strip()
        ev = line.get("event")
        if isinstance(ev, dict):
            m = ev.get("model")
            if isinstance(m, str) and m.strip():
                return m.strip()
    return ""


class NativeSubagentWatcher:
    """后台周期扫描原生会话子代理目录并广播增量 ops。

    可测试性：`roots_fn` / `broadcast_fn` / `sleep_fn` 均可注入；`scan_once()`
    同步完成磁盘增量读取并返回本轮 ops 列表。
    """

    def __init__(self, roots_fn=None, broadcast_fn=None,
                 interval_fn=None, sleep_fn=None) -> None:
        self._roots_fn = roots_fn or self._default_roots
        self._broadcast = broadcast_fn or self._default_broadcast
        self._interval_fn = interval_fn or _interval
        self._sleep = sleep_fn or asyncio.sleep
        self._task: asyncio.Task | None = None
        self._tails: dict[tuple[str, str, str], _AgentTail] = {}
        self._trackers: dict[str, SubagentOpsTracker] = {}
        self._baseline_done: set[str] = set()
        self._pending: set[asyncio.Task] = set()

    # ---------- 默认接线 ----------
    @staticmethod
    def _default_roots() -> list[tuple[str, Path]]:
        root = wire_canonical.SESSIONS_ROOT
        out: list[tuple[str, Path]] = []
        try:
            wd_dirs = [d for d in root.iterdir() if d.is_dir()]
        except OSError:
            return out
        for wd in wd_dirs:
            try:
                for sd in wd.iterdir():
                    if sd.is_dir() and (sd / "agents").is_dir():
                        sid = sd.name
                        out.append((sid, sd))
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
            # 无运行中事件循环（同步单测/脚本直调 start）：不创建悬挂协程
            return None
        self._task = asyncio.create_task(self._run(), name="native-subagent-watcher")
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
                log.exception("native subagent watcher 停止异常")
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
                # 磁盘扫描放到线程池，避免大量会话目录 iterdir 阻塞事件循环；
                # 广播必须回到事件循环上 await——to_thread 工作线程没有运行中
                # loop，原先在 scan_once 里 create_task 会抛 RuntimeError 被吞，
                # 协程 never awaited、事件实际丢失（2026-12-25 重启日志实证
                # `coroutine 'NativeSubagentWatcher._default_broadcast' was
                # never awaited`，与 native_turn_events v1.7.20 同源缺陷）。
                batches = await asyncio.to_thread(self.scan_once)
                if batches:
                    await self.dispatch(batches)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("native subagent watcher 扫描异常")
            await self._sleep(self._interval_fn())

    async def dispatch(self, batches: list[tuple[str, list[dict]]]) -> None:
        """在事件循环上广播扫描结果（同步 broadcast 也可直调，供测试）。"""
        for sid, ops in batches:
            try:
                res = self._broadcast(sid, ops)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                log.exception("native subagent 广播失败 %s", sid)

    # ---------- 增量扫描 ----------
    def _read_new_lines(self, tail: _AgentTail, wire: Path) -> list[dict]:
        try:
            st = wire.stat()
        except OSError:
            return []
        if tail.inode is not None and (tail.inode != st.st_ino or st.st_size < tail.offset):
            # 文件被截断/重建：从头重读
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
        """扫一轮所有原生会话的子代理 wire，返回 [(sid, ops), ...]。

        默认只读盘不广播（生产由 _run 在事件循环上 await dispatch 发出）；
        dispatch=True 时同步尝试派发（仅旧式同步调用/测试用）。
        """
        batches: list[tuple[str, list[dict]]] = []
        seen_tails: set[tuple[str, str, str]] = set()
        for sid, sdir in self._roots_fn():
            if not sid or not isinstance(sdir, Path):
                continue
            agents_dir = sdir / "agents"
            try:
                sub_dirs = sorted(
                    p for p in agents_dir.iterdir()
                    if p.is_dir() and p.name != "main" and valid_agent_id(p.name)
                    and _safe_child(agents_dir, p.name) is not None
                )
            except OSError:
                continue
            state_agents = _read_state_agents(sdir)
            tracker = self._trackers.setdefault(sid, SubagentOpsTracker())
            is_first_scan = sid not in self._baseline_done
            sid_ops: list[dict] = []
            for adir in sub_dirs:
                aid = adir.name
                wire = adir / "wire.jsonl"
                if not wire.is_file():
                    continue
                key = (sid, aid, str(wire))
                seen_tails.add(key)
                tail = self._tails.get(key)
                is_new_tail = tail is None
                if tail is None:
                    tail = _AgentTail(aid)
                    self._tails[key] = tail
                meta = _read_agent_meta(sdir, aid, state_agents)
                tail.subagent_type = str(meta.get("subagent_type") or tail.subagent_type or "subagent")
                tail.model = str(meta.get("model") or "")
                if meta.get("parent_tool_call_id"):
                    tail.parent_tool_call_id = str(meta["parent_tool_call_id"])

                lines = self._read_new_lines(tail, wire)
                if not tail.model:
                    tail.model = _extract_model(lines)
                if not lines:
                    # meta 可能后写 finished:true（如异常退出无 turn.ended）
                    if meta.get("finished") or meta.get("status") in ("idle", "completed", "finished"):
                        if tracker.states.get(aid, {}).get("started"):
                            sid_ops.extend(tracker.finish(aid, tail.subagent_type,
                                                          tail.parent_tool_call_id, tail.last_usage,
                                                          model=tail.model))
                    continue

                if is_new_tail and is_first_scan:
                    # 启动基线：已结束的历史子代理不补发事件；仍活跃的子代理
                    # 只从当前位置往后跟，但补一条 started 让 UI 立即可见。
                    if any(_is_finished(l) for l in lines) or meta.get("finished"):
                        tracker.states[aid] = {"started": True, "finished": True,
                                               "type": tail.subagent_type}
                        continue
                    if any(self._is_meaningful(l) for l in lines):
                        sid_ops.extend(tracker.ensure_started(
                            aid, tail.subagent_type, tail.parent_tool_call_id,
                            model=tail.model))

                for line in lines:
                    tail.seen_lines += 1
                    if not tail.parent_tool_call_id and line.get("parentToolCallId"):
                        tail.parent_tool_call_id = str(line["parentToolCallId"])
                    parsed = parse_wire_line(line)
                    if parsed is None:
                        continue
                    kind, ev, et = parsed
                    if kind == "ignore":
                        continue
                    if et == "step.end" and isinstance(ev.get("usage"), dict):
                        tail.last_usage = self._merge_usage(tail.last_usage, ev["usage"])
                    elif et == "usage.record" and isinstance(ev.get("usage"), dict):
                        tail.last_usage = self._merge_usage(tail.last_usage, ev["usage"])
                    if kind in ("started", "event"):
                        if tail.last_usage:
                            # step.end / usage.record 的用量先并入状态，使该帧
                            # subagent.event 自身即携带最新窗口快照
                            tracker.states.setdefault(aid, {}).update(tail.last_usage)
                        sid_ops.extend(tracker.event(
                            aid, et, ev, tail.subagent_type, tail.parent_tool_call_id,
                            model=tail.model))
                    if kind == "finished":
                        sid_ops.extend(tracker.finish(
                            aid, tail.subagent_type, tail.parent_tool_call_id,
                            tail.last_usage, model=tail.model))
            self._baseline_done.add(sid)
            if sid_ops:
                batches.append((sid, sid_ops))
                if dispatch:
                    self._dispatch(sid, sid_ops)
        for key in list(self._tails):
            if key not in seen_tails:
                del self._tails[key]
        return batches

    @staticmethod
    def _is_meaningful(line: dict) -> bool:
        t = line.get("type")
        if t == "metadata" or t in ("runtime.set_binding", "mcp.tools_discovered", "profile.bind"):
            return False
        return True

    @staticmethod
    def _merge_usage(prev: dict, u: dict) -> dict:
        out = dict(prev)
        inp = u.get("inputOther", u.get("input_other", u.get("input", 0))) or 0
        outp = u.get("output", 0) or 0
        cached = (u.get("inputCacheRead", u.get("input_cache_read", 0)) or 0) + \
                 (u.get("inputCacheCreation", u.get("input_cache_creation", 0)) or 0)
        out["token_usage"] = {"input": inp, "output": outp}
        if inp or cached:
            out["context_tokens"] = inp + cached
        return out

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
            log.exception("native subagent 广播失败 %s", sid)


watcher = NativeSubagentWatcher()


def start() -> asyncio.Task | None:
    if not backend.is_kimi():
        return None
    return watcher.start()


async def stop() -> None:
    await watcher.stop()
