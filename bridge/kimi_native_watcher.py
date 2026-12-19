"""native 会话忙闲 watcher：把原生服务 activity 翻面合成为与 claude 同款的
WS work_changed 广播（kimi-native-watcher-01，2026-11-28 owner 实证立项）。

背景：kimi native 会话的忙闲状态由原生守护进程（:58627）持有，桥只是
旁观者——app 目录徽章只能靠列表轮询翻面（忙 15s/空闲按用户设置最长
5 分钟），而对话内"思考中"有快车道，两者错位（owner："对话显示思考中
了，目录还是空闲"）。claude 会话无此问题：桥拥有进程，忙闲翻面时经
hub.work_changed 主动推 WS（bridge/claude_proc.py send/_turn_done），
app onWorkChanged 实时翻面。

本模块把同一广播管道复用到 native：桥启动时起一个后台 asyncio 任务
（仅 backend.is_kimi() 时启用，见 bridge/main.py startup），每 3~5s 取
原生全量 activity 快照（GET /api/v1/sessions，复用
kimi_native_proxy.list_session_states 的 2s TTL 缓存——列表端点同周期
也在打，watcher 大多搭车零额外请求），与上一快照 diff：
- 某会话 activity 由 idle→非 idle 或反向翻面 → hub.work_changed(sid, busy)，
  事件与 claude 路径逐字段同构（session.event / op=work.changed），
  app 端 onWorkChanged(busy:Boolean) 零改动消费；
- 快照不变 → 零事件；首轮只建基线不广播（启动瞬间全量会话不算"翻面"）。

韧性：原生不可达/超时 → 跳过本周期，连续失败指数退避（3s 起步翻倍，
上限 60s），日志节流（每分钟至多 1 条 warn）；恢复后自动回到正常节奏。
桥关闭时 stop() 干净取消任务。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

from . import backend
from . import kimi_native_proxy as _knp
from .ws import hub

log = logging.getLogger("uvicorn")

# 轮询节奏：默认 3s（env BRIDGE_NATIVE_WATCHER_INTERVAL_S 可调，钳到 [3,5]）
_DEFAULT_INTERVAL_S = 3.0
# 连续失败指数退避上限
_BACKOFF_MAX_S = 60.0
# warn 日志节流窗口：每分钟至多 1 条
_WARN_THROTTLE_S = 60.0


def _interval() -> float:
    try:
        v = float(os.environ.get("BRIDGE_NATIVE_WATCHER_INTERVAL_S", ""))
    except ValueError:
        return _DEFAULT_INTERVAL_S
    return min(5.0, max(3.0, v))


class NativeWatcher:
    """原生 activity 快照轮询 + 翻面 diff → hub.work_changed 合成广播。

    可测试性：snapshot_fn / broadcast_fn / interval_fn / sleep_fn 全部可注入；
    默认值即生产接线（真原生快照、真 hub、真 sleep）。
    """

    def __init__(self, snapshot_fn=None, broadcast_fn=None,
                 interval_fn=None, sleep_fn=None):
        self._snapshot = snapshot_fn or _knp.list_session_states
        self._broadcast = broadcast_fn or hub.work_changed
        self._interval_fn = interval_fn or _interval
        self._sleep = sleep_fn or asyncio.sleep
        self._task: asyncio.Task | None = None
        self._states: dict[str, str] = {}   # sid → 上次 activity
        self._failures = 0
        self._last_warn = 0.0
        self._pending: set[asyncio.Task] = set()  # 在途广播任务（测试可排水）

    # ---------- 生命周期 ----------
    def start(self) -> asyncio.Task | None:
        """桥 startup 调用：幂等起后台任务；已在跑则复用。"""
        if self._task is not None and not self._task.done():
            return self._task
        self._task = asyncio.create_task(self._run(), name="kimi-native-watcher")
        return self._task

    async def stop(self) -> None:
        """桥 shutdown 调用：取消任务并等待收尾（不抛）。"""
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("native watcher 停止时任务异常")
        await self.flush()

    async def flush(self) -> None:
        """等待所有在途广播任务落地（测试/停机排水用）。

        排水前先剔掉已完成的广播任务：其 done_callback（_pending.discard）
        可能在主任务被取消收尾时随循环退出而丢失，导致 _pending 残留已完成
        任务、下方 gather 空等不返回，flush 死循环自旋（watcher 单测实证：
        stop 时广播与取消竞态 → FlipBroadcastTest 全套跑挂门禁 G0）。"""
        while self._pending:
            done = [t for t in self._pending if t.done()]
            if done:
                self._pending.difference_update(done)
                if not self._pending:
                    break
            await asyncio.gather(*list(self._pending), return_exceptions=True)

    # ---------- 主循环 ----------
    async def _run(self) -> None:
        interval = self._interval_fn()
        while True:
            ok = await self._poll_once()
            if ok:
                delay = interval
            else:
                # 指数退避：3s → 6 → 12 → 24 → 48 → 60（封顶）
                delay = min(_BACKOFF_MAX_S,
                            interval * (2 ** min(self._failures - 1, 5)))
            await self._sleep(delay)

    async def _poll_once(self) -> bool:
        """取一次快照并 diff；返回本周期是否成功（供退避判定）。"""
        try:
            states = await asyncio.to_thread(self._snapshot)
        except Exception as e:
            self._failures += 1
            self._warn_throttled("native watcher: 原生快照失败（连续 %d 次）：%s",
                                 self._failures, e)
            return False
        if not isinstance(states, dict) or not states:
            # 空快照（原生故障回旧缓存为空/会话全消失）：跳过 diff 保留
            # 基线——空表清基线会让恢复后首轮全量误判，抖动出假翻面。
            # 计为失败周期（触发退避），不清零连续失败计数。
            self._failures += 1
            return False
        self._failures = 0
        self._diff(states)
        return True

    # ---------- diff 与广播 ----------
    def _diff(self, states: dict) -> None:
        """与上一快照比对：activity 翻面（idle↔非 idle）即合成广播。

        首轮只建基线不广播；快照里消失的会话静默遗忘（不合成事件——
        消失≠翻面，列表端点自会处理）。广播失败不拖垮 watcher。
        """
        prev = self._states
        for sid, st in states.items():
            act = (st or {}).get("activity") or ""
            old = prev.get(sid)
            if old is None:
                continue  # 新会话：只记基线
            if (old != "idle") == (act != "idle"):
                continue  # 未翻面
            busy = act != "idle"
            try:
                self._dispatch_broadcast(sid, busy)
            except RuntimeError:
                # 无运行中循环（仅同步测试直调场景）：丢弃广播不致命
                pass
            except Exception:
                log.exception("native watcher: work_changed 广播失败 %s", sid)
        self._states = {
            sid: (st or {}).get("activity") or "" for sid, st in states.items()
        }

    def _dispatch_broadcast(self, sid: str, busy: bool) -> None:
        """派发一次合成广播：广播函数可为协程或返回 Future 的可调用。

        生产默认 hub.work_changed 是协程 → create_task；测试注入的同步
        桥接函数返回 concurrent Future → ensure_future 包装，flush 统一
        等落地。
        """
        result = self._broadcast(sid, busy)
        if asyncio.iscoroutine(result):
            t = asyncio.get_running_loop().create_task(result)
        else:
            t = asyncio.ensure_future(result)
        self._pending.add(t)
        t.add_done_callback(self._pending.discard)

    def _warn_throttled(self, msg: str, *args) -> None:
        now = time.monotonic()
        if now - self._last_warn >= _WARN_THROTTLE_S:
            self._last_warn = now
            log.warning(msg, *args)


watcher = NativeWatcher()


def start() -> asyncio.Task | None:
    """桥 startup 入口：仅 kimi backend 启用；其余后端零行为变化。"""
    if not backend.is_kimi():
        return None
    # FEAT-UNIFIED-SUBAGENTS：同步挂载原生子代理 wire 增量监听
    from . import native_subagents
    native_subagents.start()
    return watcher.start()


async def stop() -> None:
    """桥 shutdown 入口：非 kimi 后端未启动，调用为 no-op。"""
    from . import native_subagents
    await native_subagents.stop()
    await watcher.stop()
