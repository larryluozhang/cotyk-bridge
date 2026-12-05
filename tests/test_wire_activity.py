"""桥侧 wire 活性事件通道单测：写入触发 / 节流 / 断线降级三路径。

覆盖 contract：
1. notify → webhook 收到 {session_id, mtime, size, turn_hint}（payload 形状）
2. 同会话最小间隔 THROTTLE_S 节流（5s 内只推一次；worker 重试帧不受节流）
3. webhook 失败 → 不阻塞写路径（notify 不抛、调用线程无网络 IO）、记本地
   wire_activity.jsonl、并按 RETRY_INTERVAL_S 重试

conftest 已把 CLAUDE_BRIDGE_DIR 隔离到临时目录，本地降级 JSONL 不会污染真实桥。
"""
from __future__ import annotations

import json
import os
import sys
import time
import threading
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import wire_activity


def _purge_local_jsonl() -> None:
    """清掉本地降级 JSONL。

    wire_activity.reset() 只清节流状态/队列，不碰 data/wire_activity.jsonl；
    而 local_events() 读的正是这个持久文件——不移除则跨用例累积（实测：
    test_webhook_failure_degrades_locally 单跑 passed，与
    test_endpoint_unconfigured_logs_local 连跑就因读到前者的 sess-4 而挂）。"""
    path = wire_activity.DATA_DIR / "wire_activity.jsonl"
    path.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    # worker 循环以 endpoint_url() 决定走 webhook 还是本地降级；
    # 测试统一指到假端点，真正捕获靠 _post monkeypatch。
    monkeypatch.setattr(wire_activity, "endpoint_url",
                        lambda: "http://ledger.test/wire-activity")
    wire_activity.reset()
    _purge_local_jsonl()
    yield
    wire_activity.reset()
    _purge_local_jsonl()


def _wait_queue_empty(timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with wire_activity._queue_cv:
            if not wire_activity._queue:
                return
        time.sleep(0.01)
    raise AssertionError("wire_activity 发送队列未排空")


class _Capture:
    """替换 _post：记录 payload，可按脚本抛错（模拟 webhook 断线）。"""

    def __init__(self, fail: int = 0):
        self.events: list[dict] = []
        self.fail_remaining = fail
        self.lock = threading.Lock()

    def __call__(self, url: str, event: dict) -> None:
        with self.lock:
            if self.fail_remaining > 0:
                self.fail_remaining -= 1
                raise urllib.error.URLError("simulated webhook outage")
            self.events.append(json.loads(json.dumps(event)))


def _drain_events(cap: _Capture) -> list[dict]:
    _wait_queue_empty()
    with cap.lock:
        return list(cap.events)


# ---------- 1. 写入触发事件：payload 形状 + 桥端集成点 ----------

def test_notify_posts_payload_shape(monkeypatch):
    cap = _Capture()
    monkeypatch.setattr(wire_activity, "_post", cap)
    wire_path = Path(os.environ["CLAUDE_BRIDGE_DIR"]) / "wire.jsonl"
    wire_path.write_text('{"a":1}\n', encoding="utf-8")

    wire_activity.notify("sess-1", wire_path, turn_hint="running")
    events = _drain_events(cap)

    assert len(events) == 1
    e = events[0]
    assert e["session_id"] == "sess-1"
    assert e["turn_hint"] == "running"
    assert isinstance(e["size"], int) and e["size"] == wire_path.stat().st_size
    # mtime 为 ISO8601 UTC 串，能 round-trip
    from datetime import datetime
    datetime.fromisoformat(e["mtime"])


def test_kimi_acp_append_triggers_event(monkeypatch):
    """桥端集成：kimi ACP _append_msg 落档后触发活性事件。"""
    cap = _Capture()
    monkeypatch.setattr(wire_activity, "_post", cap)
    from bridge.kimi_backend import KimiSession

    sess = KimiSession("kimi-acp-1")
    sess._append_msg("user", "hello")
    events = _drain_events(cap)
    assert [e["session_id"] for e in events] == ["kimi-acp-1"]


def test_codex_turn_start_triggers_event(monkeypatch):
    """桥端集成：codex turn/start 成功后推送一次活性事件。"""
    cap = _Capture()
    monkeypatch.setattr(wire_activity, "_post", cap)
    from bridge import codex_backend

    monkeypatch.setattr(codex_backend, "_find_rollout_path", lambda tid: None)
    codex_backend._notify_activity("codex-thread-1", "running")
    events = _drain_events(cap)
    assert [e["session_id"] for e in events] == ["codex-thread-1"]
    assert events[0]["turn_hint"] == "running"


# ---------- 2. 节流：同会话最小间隔 THROTTLE_S ----------

def test_throttle_min_interval(monkeypatch):
    cap = _Capture()
    monkeypatch.setattr(wire_activity, "_post", cap)
    monkeypatch.setattr(wire_activity, "THROTTLE_S", 5.0)

    for _ in range(5):  # 连续写 5 次（验收"连续写入"场景）
        wire_activity.notify("sess-2", None, "running")
    events = _drain_events(cap)
    assert len(events) == 1, "5s 窗口内多次写入只应推送一次"


def test_throttle_per_session_independent(monkeypatch):
    cap = _Capture()
    monkeypatch.setattr(wire_activity, "_post", cap)
    monkeypatch.setattr(wire_activity, "THROTTLE_S", 5.0)

    wire_activity.notify("s-a", None)
    wire_activity.notify("s-b", None)
    wire_activity.notify("s-a", None)
    events = _drain_events(cap)
    assert sorted(e["session_id"] for e in events) == ["s-a", "s-b"]


def test_worker_retry_not_throttled(monkeypatch):
    """断线重试帧带 retry_after 立刻到期，不受 5s 节流（否则雪崩后活性信号饿死）。"""
    cap = _Capture()
    monkeypatch.setattr(wire_activity, "_post", cap)
    monkeypatch.setattr(wire_activity, "RETRY_INTERVAL_S", 0.05)

    wire_activity.notify("sess-3", None)          # 成功，记 _state
    events = _drain_events(cap)
    assert len(events) == 1
    # 立刻再来一次：正常路径被节流
    wire_activity.notify("sess-3", None)
    assert len(_drain_events(cap)) == 1
    # 直接入队 retry 帧（模拟 worker 断线后的重投）不受节流
    wire_activity._enqueue({"session_id": "sess-3", "mtime": "", "size": 0,
                            "turn_hint": "running", "retry_after": 0})
    events2 = _drain_events(cap)
    assert len(events2) == 1 and events2[0]["session_id"] == "sess-3"


# ---------- 3. 断线降级：不阻塞写路径 + 本地 JSONL + 重试 ----------

def test_webhook_failure_degrades_locally(monkeypatch):
    cap = _Capture(fail=1)  # 第一次抛 URLError
    monkeypatch.setattr(wire_activity, "_post", cap)
    monkeypatch.setattr(wire_activity, "RETRY_INTERVAL_S", 0.05)

    wire_activity.notify("sess-4", None)   # 第一次：webhook 失败
    _wait_queue_empty()
    # 失败 → 本地降级 JSONL 有记录
    local = wire_activity.local_events()
    assert len(local) == 1
    assert local[0]["session_id"] == "sess-4"
    assert local[0]["event"] == "wire_activity"
    assert "webhook" in local[0]["local_reason"]
    # 失败帧按 RETRY_INTERVAL_S 重投队列 → 重试成功 → webhook 收到
    events = _drain_events(cap)
    assert [e["session_id"] for e in events] == ["sess-4"]


def test_failure_does_not_block_writer_thread(monkeypatch):
    """notify 永不抛错、不在调用线程做网络 IO（webhook 挂起 2s 时 notify 仍瞬时返回）。"""
    def _hanging_post(url, event):
        time.sleep(2.0)

    monkeypatch.setattr(wire_activity, "_post", _hanging_post)
    monkeypatch.setattr(wire_activity, "POST_TIMEOUT_S", 5.0)

    t0 = time.time()
    wire_activity.notify("sess-5", None)  # 不得阻塞
    assert time.time() - t0 < 0.5
    _wait_queue_empty(timeout=4.0)


def test_endpoint_unconfigured_logs_local(monkeypatch):
    # 覆盖 autouse fixture 的端点注入，模拟未配置端点
    monkeypatch.setattr(wire_activity, "endpoint_url", lambda: "")
    wire_activity.notify("sess-6", None)
    _wait_queue_empty()
    local = wire_activity.local_events()
    assert [e["session_id"] for e in local] == ["sess-6"]
    assert local[0]["local_reason"] == "endpoint_not_configured"
