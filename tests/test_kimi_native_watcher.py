"""kimi-native-watcher-01 单测：native 忙闲 watcher 合成 work_changed。

覆盖（任务验收四条）：
1. 假原生快照序列 [idle, turn, turn, idle] → 恰好 2 个 work_changed 事件
   （idle→turn、turn→idle 各一），payload 与 claude 款逐字段一致
   （session.event / turn_id=current / op=work.changed）；
2. 快照不变 → 零事件；
3. 原生连续不可达 → 指数退避生效（3→6→12→24→48→60 封顶）、零事件、
   异常不上抛；
4. 非 kimi backend → watcher 不启动（start() 返回 None）。

纯 stdlib + pytest asyncio 风格（对齐 tests/contract WS 测试的 _run 惯例）：
python3 -m pytest tests/test_kimi_native_watcher.py
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import kimi_native_watcher as w  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _mk_watcher(states_seq, broadcasts, interval=3.0):
    """构造注入假快照/假广播/受控 sleep 的 watcher。

    states_seq：每次 _poll_once 弹一个快照；元素为 Exception 实例时抛出
    （模拟原生不可达）；弹尽后停住主循环（抛 CancelledError 收尾）。
    broadcasts：list，假广播协程把 (sid, busy) 追加进来。
    返回 (watcher, sleep_calls, done_event_factory)。
    """
    seq = list(states_seq)
    sleep_calls: list[float] = []
    done_holder: list = []

    def done_event():
        if not done_holder:
            done_holder.append(asyncio.Event())
        return done_holder[0]

    def snapshot():
        if not seq:
            raise asyncio.CancelledError
        item = seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def broadcast(sid, busy):
        broadcasts.append((sid, busy))

    async def fake_sleep(delay):
        sleep_calls.append(delay)
        if not seq:
            done_event().set()
            raise asyncio.CancelledError

    watcher = w.NativeWatcher(snapshot_fn=snapshot, broadcast_fn=broadcast,
                              interval_fn=lambda: interval,
                              sleep_fn=fake_sleep)
    return watcher, sleep_calls, done_event


class FlipBroadcastTest(unittest.TestCase):
    """验收 1+2：翻面恰好一次/向，快照不变零事件。"""

    def test_flip_sequence_two_events(self):
        sid = "session_s1"
        snapshots = [
            {sid: {"activity": "idle", "pending_interaction": "none"}},
            {sid: {"activity": "turn", "pending_interaction": "none"}},
            {sid: {"activity": "turn", "pending_interaction": "none"}},
            {sid: {"activity": "idle", "pending_interaction": "none"}},
        ]
        broadcasts: list = []
        watcher, _, done_event = _mk_watcher(snapshots, broadcasts)

        async def go():
            watcher.start()
            await asyncio.wait_for(done_event().wait(), 5)
            await watcher.stop()

        _run(go())
        # 恰好 2 个事件：idle→turn（busy=True）、turn→idle（busy=False）
        assert broadcasts == [(sid, True), (sid, False)], broadcasts

    def test_unchanged_snapshot_zero_events(self):
        sid = "session_s2"
        snap = {sid: {"activity": "turn", "pending_interaction": "none"}}
        broadcasts: list = []
        watcher, _, done_event = _mk_watcher([snap, dict(snap), dict(snap)],
                                       broadcasts)

        async def go():
            watcher.start()
            await asyncio.wait_for(done_event().wait(), 5)
            await watcher.stop()

        _run(go())
        assert broadcasts == [], broadcasts

    def test_first_snapshot_only_baseline(self):
        """首轮快照只建基线：即便 activity=turn 也不广播（启动≠翻面）。"""
        sid = "session_s3"
        broadcasts: list = []
        watcher, _, done_event = _mk_watcher(
            [{sid: {"activity": "turn", "pending_interaction": "none"}}],
            broadcasts)

        async def go():
            watcher.start()
            await asyncio.wait_for(done_event().wait(), 5)
            await watcher.stop()

        _run(go())
        assert broadcasts == [], broadcasts


class BackoffTest(unittest.TestCase):
    """验收 3：原生连续不可达 → 指数退避、零事件、异常不上抛。"""

    def test_backoff_progression_and_no_raise(self):
        err = w._knp.NativeProxyError(None, detail="原生服务不可达: refused")
        broadcasts: list = []
        watcher, sleep_calls, done_event = _mk_watcher([err] * 8, broadcasts)

        async def go():
            watcher.start()
            await asyncio.wait_for(done_event().wait(), 5)
            await watcher.stop()

        _run(go())  # 不抛即通过一半
        assert broadcasts == [], broadcasts
        # 退避序列：3 → 6 → 12 → 24 → 48 → 60（封顶）→ 60 → 60
        assert sleep_calls == [3.0, 6.0, 12.0, 24.0, 48.0, 60.0, 60.0, 60.0], \
            sleep_calls

    def test_recovery_resets_backoff(self):
        """恢复后自动回到正常节奏：失败 2 次 → 成功 → 间隔回 3s。"""
        sid = "session_s4"
        err = w._knp.NativeProxyError(None, detail="原生服务不可达: refused")
        snap = {sid: {"activity": "idle", "pending_interaction": "none"}}
        broadcasts: list = []
        watcher, sleep_calls, done_event = _mk_watcher([err, err, snap, snap],
                                                 broadcasts)

        async def go():
            watcher.start()
            await asyncio.wait_for(done_event().wait(), 5)
            await watcher.stop()

        _run(go())
        assert sleep_calls == [3.0, 6.0, 3.0, 3.0], sleep_calls
        assert broadcasts == [], broadcasts  # 首轮快照只建基线

    def test_empty_snapshot_keeps_baseline(self):
        """空快照（原生故障回空表）不清基线：恢复后不抖出假翻面。"""
        sid = "session_s5"
        busy_snap = {sid: {"activity": "turn", "pending_interaction": "none"}}
        broadcasts: list = []
        # turn（基线）→ 空表（跳过）→ turn（仍同态，无事件）
        watcher, sleep_calls, done_event = _mk_watcher(
            [busy_snap, {}, busy_snap], broadcasts)

        async def go():
            watcher.start()
            await asyncio.wait_for(done_event().wait(), 5)
            await watcher.stop()

        _run(go())
        assert broadcasts == [], broadcasts
        # 空快照计为失败周期（首次失败不退避仍为 3s，与 BackoffTest 主
        # 序列 [3,6,12,...] 同规律），正常周期也 3s
        assert sleep_calls == [3.0, 3.0, 3.0], sleep_calls


class BackendGateTest(unittest.TestCase):
    """验收 4：非 kimi backend → watcher 不启动。"""

    def test_non_kimi_backend_no_start(self):
        with patch.object(w.backend, "is_kimi", return_value=False):
            assert w.start() is None
        assert w.watcher._task is None

    def test_kimi_backend_starts(self):
        with patch.object(w.backend, "is_kimi", return_value=True):
            with patch.object(w.watcher, "start", return_value="T") as m:
                assert w.start() == "T"
                m.assert_called_once_with()


class PayloadShapeTest(unittest.TestCase):
    """验收 1 的 payload 同构断言：合成事件与 claude 款逐字段一致。

    claude 路径（bridge/ws.py hub.work_changed）产出：
    {"session_id", "type": "session.event", "turn_id": "current",
     "op": {"op": "work.changed", "busy": bool}, "seq", "event_id"}
    本测试用真 WsHub（隔离实例）跑 watcher 广播，断言事件结构与
    v2 旧帧 {"type": "event.session.work_changed", "payload": {"busy": b}}。
    """

    def test_synthesized_event_matches_claude_shape(self):
        from collections import defaultdict
        from bridge.ws import SessionEventLog, WsHub

        hub = WsHub()
        hub.subs, hub.logs = defaultdict(list), defaultdict(SessionEventLog)
        sid = "session_shape"
        broadcasts: list = []

        async def broadcast(s, busy):
            broadcasts.append((s, busy))
            await hub.work_changed(s, busy)

        snapshots = [
            {sid: {"activity": "idle", "pending_interaction": "none"}},
            {sid: {"activity": "turn", "pending_interaction": "none"}},
        ]
        watcher, _, done_event = _mk_watcher(snapshots, broadcasts)
        watcher._broadcast = broadcast

        async def go():
            watcher.start()
            await asyncio.wait_for(done_event().wait(), 5)
            await watcher.stop()
            await watcher.flush()  # 排水在途广播任务，确保落日志

        _run(go())
        assert broadcasts == [(sid, True)], broadcasts
        envs = list(hub.logs[sid].events)
        assert len(envs) == 1
        env = envs[0]
        # 与 claude 款（ws.hub.work_changed 产出）逐字段一致
        assert env["session_id"] == sid
        assert env["type"] == "session.event"
        assert env["turn_id"] == "current"
        assert env["op"] == {"op": "work.changed", "busy": True}
        assert env["seq"] == 1
        assert env["event_id"] == f"{sid}:1"


if __name__ == "__main__":
    unittest.main()
