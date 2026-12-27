"""桥侧 wire 活性事件通道（三桥统一接口：kimi 9102 / codex 9101 首批落地）。

背景：Recovery Controller 的 WAIT_MACHINE/YIELDED 分类需要"会话是否真在
干活"的桥侧证据。此前账本只能轮询 /messages 推断 wire 快照，慢且不准。
本模块提供轻量发布器：会话 wire/rollout 有追加写入时，向账本配置的
webhook/长轮询端点推送 {session_id, mtime, size, turn_hint}，活性信号实时
上送。

契约（与账本 session_activity 消费端对齐）：
- payload: {session_id, mtime, size, turn_hint}
    mtime     wire 档最近修改时间（ISO8601 UTC 字符串）
    size      wire 档当前字节数（int）
    turn_hint "running"/"completed"/"steered" 等桥侧 turn 状态提示
- 端点：优先环境变量 WIRE_ACTIVITY_WEBHOOK_URL；未配置则回落
  config.json 键 activity_webhook_url（runtime_config 热更新，不落白名单
  则 GET 只脱敏展示、不可 PATCH——含 "url" 非 secret 词，正常展示）。
- 节流：同会话最小间隔 THROTTLE_S（默认 5s）内只推一次；flush 阶段连续
  写合并成尾帧一次推送。
- 降级：webhook 失败一律不阻塞写路径——记录本地 JSONL（wire_activity.jsonl）
  并固定间隔重试，账本恢复消费。不熔断、不设终态。

线程模型：notify() 由事件循环（async）或后台写入线程（sync）调用，纯计算 +
排队；真正 POST 在守护线程执行，从不在调用方线程里做网络 I/O。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .config import DATA_DIR, ensure_dirs

log = logging.getLogger("wire-activity")

# 节流/重试常量（测试可 monkeypatch）
THROTTLE_S = 5.0          # 同会话最小推送间隔
RETRY_INTERVAL_S = 60.0   # webhook 失败后重试间隔（固定，不熔断）
FLUSH_DELAY_S = 1.0       # 尾帧合并窗口：节流过的事件 delay 后再试一次
POST_TIMEOUT_S = 5.0      # 单次 POST 超时
MAX_QUEUE = 200           # 积压上限，防 webhook 长挂时内存膨胀

ENV_WEBHOOK = "WIRE_ACTIVITY_WEBHOOK_URL"
CONFIG_WEBHOOK_KEY = "activity_webhook_url"   # config.json 回落键（不落 PATCH 白名单）
LOCAL_EVENT = "wire_activity"                  # 本地降级 JSONL 事件名

_state_lock = threading.Lock()
_state: dict[str, float] = {}      # session_id -> 上次成功/尝试推送 epoch
_pending: dict[str, dict] = {}     # 节流过的事件，delay 后尾帧重试
_queue: list[tuple[dict, float]] = []   # (event, not_before) 发送队列
_queue_cv = threading.Condition()
_stop = False
_worker: threading.Thread | None = None


def endpoint_url() -> str:
    """webhook 端点：环境变量优先，config.json 回落。空串=未配置（只记本地）。"""
    url = os.environ.get(ENV_WEBHOOK, "").strip()
    if url:
        return url
    try:
        from .runtime_config import get_masked
        url = str(get_masked().get(CONFIG_WEBHOOK_KEY) or "")
    except Exception:
        url = ""
    return url.strip()


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _local_log(event: dict, reason: str) -> None:
    """本地降级 JSONL：webhook 失败/未配置时的兜底，不阻塞写路径。"""
    entry = dict(event)
    entry["event"] = LOCAL_EVENT
    entry["local_reason"] = reason
    entry["local_ts"] = _now()
    try:
        ensure_dirs()
        path = DATA_DIR / "wire_activity.jsonl"
        with _state_lock:
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass  # 本地兜底再失败也只能放弃，绝不向上抛


def _post(url: str, event: dict) -> None:
    body = json.dumps(event, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=POST_TIMEOUT_S) as resp:
        if resp.status >= 400:
            raise urllib.error.HTTPError(url, resp.status, "webhook", {}, None)


def _enqueue(event: dict, delay: float = 0.0) -> None:
    """入发送队列并唤醒 worker。队列超限丢弃最旧（活性信号允许丢失最新）。"""
    global _queue
    with _queue_cv:
        _queue.append((event, _now() + delay))
        if len(_queue) > MAX_QUEUE:
            _queue = _queue[-MAX_QUEUE:]
        _queue_cv.notify()


def _is_superseded(event: dict) -> bool:
    """worker 重投帧（带 retry_after）在会话已有更新 pending 帧时作废。

    notify() 入队的首帧不受此约束——节流窗口内仍需推送首帧。
    """
    if "retry_after" not in event:
        return False
    with _state_lock:
        return event["session_id"] in _pending


def _stripped(event: dict) -> dict:
    """retry_after 是队列内部标记，不随 payload 上送账本。"""
    if "retry_after" not in event:
        return event
    return {k: v for k, v in event.items() if k != "retry_after"}


def _sweep_pending() -> None:
    """节流窗口到期后，把各会话压住的最后一条尾帧入队补发一次。"""
    now = _now()
    with _state_lock:
        ready = [sid for sid, _ev in _pending.items()
                 if now - _state.get(sid, 0.0) >= THROTTLE_S]
        events = [_pending.pop(sid) for sid in ready]
    for ev in events:
        _enqueue(ev)


def _worker_loop() -> None:
    """队首帧在投递完成/改投之前一直留在队列里——_wait_queue_empty 即发送屏障。"""
    while True:
        event = None
        with _queue_cv:
            while not _stop:
                now = _now()
                if _queue and _queue[0][1] <= now:
                    event = _queue[0][0]
                    break
                if _queue:
                    timeout = min(0.25, max(0.01, _queue[0][1] - now))
                else:
                    timeout = 0.25 if _pending else None
                _queue_cv.wait(timeout=timeout)
            if _stop:
                return
        if event is None:
            _sweep_pending()
            continue
        if _is_superseded(event):
            with _queue_cv:
                if _queue and _queue[0][0] is event:
                    _queue.pop(0)
            continue
        sid = event["session_id"]
        payload = _stripped(event)
        url = endpoint_url()
        if not url:
            _local_log(payload, "endpoint_not_configured")
            with _queue_cv:
                if _queue and _queue[0][0] is event:
                    _queue.pop(0)
            continue
        try:
            _post(url, payload)
        except Exception as e:
            log.warning("wire_activity webhook 失败 %s: %s；记本地并 %ds 后重试",
                        sid, e, RETRY_INTERVAL_S)
            _local_log(payload, "webhook_failed")
            # 保留队首位置只改到期时间：失败帧重投期间队列仍非空，
            # 排空屏障不会在重投入队前提前放行。
            with _queue_cv:
                if _queue and _queue[0][0] is event:
                    _queue[0] = (dict(event, retry_after=RETRY_INTERVAL_S),
                                 _now() + RETRY_INTERVAL_S)
            continue
        with _state_lock:
            _state[sid] = _now()
        with _queue_cv:
            if _queue and _queue[0][0] is event:
                _queue.pop(0)
            _queue_cv.notify_all()


def _ensure_worker() -> None:
    global _worker
    with _state_lock:
        if _worker and _worker.is_alive():
            return
        _worker = threading.Thread(target=_worker_loop, daemon=True,
                                   name="wire-activity")
        _worker.start()


def notify(session_id: str, wire_path: str | Path | None = None,
           turn_hint: str = "running") -> None:
    """会话 wire 有写入时的活性信号入口。同步、非阻塞、绝不抛错。

    - wire_path 缺省/不存在：mtime=通知时刻、size=0（wire 由 CLI 自管的
      codex/kimi 路径，桥不直写 wire，活性以桥观测到的事件为准）。
    - 节流：同会话 THROTTLE_S 窗口内只推首帧，连续写合并为窗口结束后补发
      的一条尾帧（_pending，worker 扫描）；窗口按 notify 记账，与会话无关
      的会话各计各的；worker 失败重试帧带 retry_after 豁免节流。
    """
    try:
        if not session_id:
            return
        st = None
        if wire_path:
            try:
                st = Path(wire_path).stat()
            except OSError:
                st = None
        now = _now()
        mtime = st.st_mtime if st else now
        size = st.st_size if st else 0
        event = {"session_id": session_id, "mtime": _iso(mtime),
                 "size": size, "turn_hint": turn_hint}
        with _state_lock:
            last = _state.get(session_id, 0.0)
            throttled = now - last < THROTTLE_S
            if throttled:
                _pending[session_id] = event
            else:
                # 首个（窗口外）帧即占用窗口：后续写在 THROTTLE_S 内只记尾帧，
                # 不依赖 worker 何时真正 POST 完（否则紧邻连写会整批漏节流）。
                _state[session_id] = now
        _ensure_worker()
        if not throttled:
            _enqueue(event)
        else:
            with _queue_cv:
                _queue_cv.notify_all()  # 唤醒 worker 扫描尾帧到期
    except Exception:
        pass  # 活性通道任何故障都不影响写路径


def reset() -> None:
    """测试用：清空节流状态/队列。"""
    global _queue, _stop, _worker
    with _state_lock:
        _state.clear()
        _pending.clear()
        _stop = True
    with _queue_cv:
        _queue.clear()
        _queue_cv.notify_all()
    if _worker:
        _worker.join(timeout=2)
    with _state_lock:
        _stop = False
        _worker = None


def local_events() -> list[dict]:
    """读取本地降级 JSONL（账本断线恢复消费/测试断言用）。"""
    path = DATA_DIR / "wire_activity.jsonl"
    if not path.exists():
        return []
    out = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out
