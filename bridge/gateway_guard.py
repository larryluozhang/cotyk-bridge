"""网关冷却守门（2026-11-28 夜间战役第二道防线）。

背景：网关（freellmapi auto:codex 路由）周期性 503 短冷却（~1 分钟自愈），
codex app-server 重试预算耗尽后 turn 以 task_complete + 503 error 收场
（rollout 尾行实证），工人变僵尸、账本 attempt 挂 running 直到硬截止。
owner 已把 ~/.codex/config.toml 的 request/stream 重试拉到 12（第一道防线），
本模块是桥侧第二道：识别冷却死亡 → 退避后自动 resume 续跑原 prompt。

语义边界（均不误触发）：
- 只认「rollout 尾行 task_complete 且 error.message 命中冷却特征」；
  正常交付（尾行无 error）与代码失败（error.message 无冷却特征）不续跑。
- 识别依据是 rollout 文件而非 turn/completed 通知状态——实测网关 503 时
  app-server 可能以 completed 收场（error 字段带 503），以档为准。
- 单 session 连续冷却死亡 ≥ MAX_CONSECUTIVE_DEATHS（默认 5）放弃并上报，
  防无限循环；死亡退避 75±15s（抖动防齐射）；桥内同时处于「冷却等待
  重试」的 session > MAX_WAITING（默认 2）时后续重试排队错峰（间隔
  ≥ MIN_INTERVAL_S，默认 30s）——夜间实证 5 工人齐射必团灭、单工人独行能活。

可观测：每次冷却死亡+续跑打日志（session、第几次、退避秒数）并落
audit.jsonl（event=gateway_cooldown）；stats() 经 /healthz 暴露
counters（cooldown_deaths/cooldown_revives）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections import deque
from pathlib import Path

log = logging.getLogger("gateway-guard")

# ---- 可调参数（环境变量覆盖，测试可直接 mock 模块常量）----
BACKOFF_BASE_S = float(os.environ.get("GATEWAY_GUARD_BACKOFF_S", "75"))
BACKOFF_JITTER_S = float(os.environ.get("GATEWAY_GUARD_JITTER_S", "15"))
MAX_CONSECUTIVE_DEATHS = int(os.environ.get("GATEWAY_GUARD_MAX_DEATHS", "5"))
MAX_WAITING = int(os.environ.get("GATEWAY_GUARD_MAX_WAITING", "2"))
MIN_INTERVAL_S = float(os.environ.get("GATEWAY_GUARD_MIN_INTERVAL_S", "30"))

# 冷却特征（大小写不敏感子串）：503 网关冷却 / 模型全冷却 / 限流冷却
_COOLDOWN_MARKERS = (
    "503",
    "all models exhausted",
    "rate-limited or on cooldown",
    # 2026-12-04 实证补全：网关实际报错文本（429 单路由冷却 / 无可用 key /
    # 模型上游下架）。缺这些时 turn 卡在 inProgress 不产出，守卫永远等不到
    # "task_complete + error" 尾行 → cooldown_deaths 恒 0（实证）。
    "too many requests",
    "rate_limited",
    "rate limited",
    "soonest cooldown reset",
    "no candidate model has a configured",
    "not found or removed upstream",
)

# 连续死亡计数（session 级；成功 turn 复位）
_consecutive: dict[str, int] = {}
# 冷却死亡 → 自动续跑的任务（session → task），用于去重与测试等待
_revive_tasks: dict[str, asyncio.Task] = {}
# 并发闸：正在退避等待的 session 数；超出后排队错峰
_waiting = 0
_wait_lock: asyncio.Lock | None = None
# 错峰：上一次放行重试的时刻（monotonic）
_last_launch = 0.0

_counters = {
    "cooldown_deaths": 0,      # 识别到的冷却死亡次数
    "cooldown_revives": 0,     # 实际发起 resume 续跑次数
    "cooldown_giveups": 0,     # 连续死亡达上限放弃次数
    "cooldown_throttled": 0,   # 因并发闸排队错峰的次数
}


def _get_wait_lock() -> asyncio.Lock:
    global _wait_lock
    if _wait_lock is None:
        _wait_lock = asyncio.Lock()
    return _wait_lock


def _rollout_path(thread_id: str) -> Path | None:
    """codex rollout 档路径（与 codex_backend._find_rollout_path 同源）。"""
    try:
        base = Path(os.environ.get("CODEX_SESSIONS_DIR",
                                   str(Path.home() / ".codex" / "sessions")))
        if not base.is_dir():
            return None
        hits = sorted(base.glob(f"**/rollout-*{thread_id}*.jsonl"),
                      key=lambda p: p.stat().st_mtime if p.exists() else 0,
                      reverse=True)
        return hits[0] if hits else None
    except Exception:
        return None


def _tail_lines(path: Path, max_lines: int = 40) -> list[str]:
    """读 rollout 末尾若干行（倒序返回，新的在前）；文件大也只读尾部。"""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            data = f.read().decode("utf-8", errors="replace")
        lines = [ln for ln in data.splitlines() if ln.strip()]
        return list(reversed(lines[-max_lines:]))
    except OSError:
        return []


def _message_of(payload: dict) -> str:
    """从 rollout payload 提取 error.message（兼容多种包装）。"""
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or "")
    if isinstance(err, str):
        return err
    return ""


def is_cooldown_message(message: str) -> bool:
    """error.message 是否命中网关冷却特征。"""
    msg = (message or "").lower()
    return any(m in msg for m in _COOLDOWN_MARKERS)


# zcode shim 授权/套餐错误（2026-12-06 实证）：shim 把"套餐不含该模型"
# 包装成 assistant 文本回复（error=None），codex 与桥都当成正常完成，账本
# 只看到"完成但零提交"→ 判 empty_delivery，白烧 attempt（1831755f 508 次+
# 8686a5f4/09e2a576 24 次实证）。这些不是可自动重试的冷却：模型名与账号
# 当前 grant 不匹配，重试同一模型必然再失败，必须暴露为 turn 失败交人工。
_SHIM_AUTH_MARKERS = (
    "start plan package does not include",
    "active grant covers",
    "start plan balance is insufficient",
    "no active model quota",
    "providerbusinesserror",
)


def is_shim_auth_error(message: str) -> bool:
    """assistant 文本是否为 zcode shim 的套餐/授权拒绝（非 429/503 冷却）。"""
    m = (message or "").lower()
    return any(k in m for k in _SHIM_AUTH_MARKERS)


def check_rollout_tail(thread_id: str) -> dict:
    """检查 rollout 尾行：task_complete 且 error.message 命中冷却特征 → 冷却死亡。

    返回 {"cooldown": bool, "message": str, "reason": str}；读档失败/无尾行
    一律 cooldown=False（绝不因守门误判阻断正常收尾）。
    """
    path = _rollout_path(thread_id)
    if path is None:
        return {"cooldown": False, "message": "", "reason": "no_rollout"}
    for line in _tail_lines(path):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        payload = rec.get("payload") or rec
        ptype = payload.get("type") or ""
        if ptype != "task_complete":
            continue
        msg = _message_of(payload)
        if is_cooldown_message(msg):
            return {"cooldown": True, "message": msg, "reason": "cooldown"}
        # 无 error 字段但末条 assistant 文本是 shim 套餐拒绝：按失败上报，
        # 不能当正常完成（否则账本判 empty_delivery，工人白跑）。
        last_agent = str(payload.get("last_agent_message") or "")
        if is_shim_auth_error(msg) or is_shim_auth_error(last_agent):
            return {"cooldown": False,
                    "message": msg or last_agent,
                    "reason": "shim_auth_error"}
        return {"cooldown": False, "message": msg,
                "reason": "task_complete_no_cooldown"}
    return {"cooldown": False, "message": "", "reason": "no_task_complete"}


def pick_backoff() -> float:
    """75±15s 均匀抖动（防多工人齐射同时 resume 再次打爆网关）。"""
    return BACKOFF_BASE_S + random.uniform(-BACKOFF_JITTER_S, BACKOFF_JITTER_S)


async def _gate_acquire(session_id: str) -> None:
    """并发闸：等待重试的 session ≤ MAX_WAITING 直接放行；超出排队错峰，
    且任意两次放行间隔 ≥ MIN_INTERVAL_S（错峰防齐射）。"""
    global _waiting, _last_launch
    async with _get_wait_lock():
        _waiting += 1
        over = _waiting > MAX_WAITING
    if over:
        _counters["cooldown_throttled"] += 1
        log.info("gateway-guard: %s 并发闸排队（等待中 %d > %d），错峰 ≥%ds",
                 session_id, _waiting, MAX_WAITING, MIN_INTERVAL_S)
        await asyncio.sleep(MIN_INTERVAL_S)
    gap = time.monotonic() - _last_launch
    if gap < MIN_INTERVAL_S:
        await asyncio.sleep(MIN_INTERVAL_S - gap)
    _last_launch = time.monotonic()


async def _gate_release() -> None:
    global _waiting
    async with _get_wait_lock():
        _waiting = max(0, _waiting - 1)


def _save_event(session_id: str, verdict: dict) -> None:
    try:
        from . import audit
        audit.log_event(
            event="gateway_cooldown",
            endpoint="gateway_guard",
            summary=f"{verdict.get('action')} sid={session_id[:8]} "
                    f"deaths={verdict.get('deaths')} "
                    f"backoff={verdict.get('backoff_s', 0):.0f}s",
            **{k: v for k, v in verdict.items()
               if isinstance(v, (str, int, float, bool))})
    except Exception:
        pass


async def _revive(session_id: str, prompt: str, deaths: int) -> None:
    """退避 → 过闸 → resume 原 session 续跑原 prompt（上下文全保留）。"""
    backoff = pick_backoff()
    log.warning("gateway-guard: %s 冷却死亡（第 %d 次），%.0fs 后续跑",
                session_id, deaths, backoff)
    _save_event(session_id, {"action": "cooldown_death", "session_id": session_id,
                             "deaths": deaths, "backoff_s": round(backoff, 1),
                             "ts": time.time()})
    try:
        await asyncio.sleep(backoff)
        await _gate_acquire(session_id)
        try:
            from . import backend
            sess = backend.registry().get(session_id)
            content = [{"type": "text", "text": prompt}]
            status = await sess.send(content=content, model="",
                                     plan_mode=False,
                                     permission_mode="manual")
            _counters["cooldown_revives"] += 1
            log.warning("gateway-guard: %s 自动续跑已发起（第 %d 次，status=%s）",
                        session_id, deaths, status)
            _save_event(session_id, {"action": "cooldown_revive",
                                     "session_id": session_id,
                                     "deaths": deaths, "status": status,
                                     "ts": time.time()})
        finally:
            await _gate_release()
    except Exception:
        log.exception("gateway-guard: %s 续跑失败", session_id)
    finally:
        _revive_tasks.pop(session_id, None)


async def _report_giveup(session_id: str, deaths: int) -> None:
    """连续冷却死亡达上限：放弃续跑，如实上报（账本/巡逻据此收尸）。"""
    _counters["cooldown_giveups"] += 1
    log.error("gateway-guard: %s 连续冷却死亡 %d 次，放弃自动续跑，上报",
              session_id, deaths)
    _save_event(session_id, {"action": "cooldown_giveup",
                             "session_id": session_id, "deaths": deaths,
                             "ts": time.time()})
    try:
        from . import execution_registry
        await execution_registry.registry._emit(
            {"session_id": session_id}, "gateway_cooldown_giveup",
            {"session_id": session_id, "deaths": deaths,
             "note": f"连续 {deaths} 次网关冷却死亡，桥侧放弃自动续跑，"
                     "请调度器收尸或人工介入"})
    except Exception:
        pass


async def on_turn_end(session_id: str, last_prompt: str = "") -> dict:
    """turn 收尾守门入口（codex _turn_done 调用，审计之后、发队列之前）。

    冷却死亡 → 调度退避续跑；正常交付/代码失败/有排队消息 → 不动作。
    返回判定 dict（所有异常吞掉，守门不得阻断 turn 收尾）。
    """
    verdict: dict = {"cooldown": False, "action": "none"}
    try:
        tail = await asyncio.get_event_loop().run_in_executor(
            None, check_rollout_tail, session_id)
        verdict.update(tail)
        if tail.get("reason") == "shim_auth_error":
            # zcode 套餐/授权拒绝：重试同一模型必然再失败，不续跑；显式告警
            # 交人工（改 CLI 模型或修账号 grant）。此前被当正常完成 → 账本
            # 判 empty_delivery，白烧 attempt（2026-12-06 实证）。
            verdict["action"] = "shim_auth_error_no_retry"
            _counters["shim_auth_errors"] = _counters.get("shim_auth_errors", 0) + 1
            log.error("gateway-guard: %s 模型套餐/授权拒绝，不自动续跑：%s",
                      session_id, str(tail.get("message"))[:200])
            try:
                from . import execution_registry
                await execution_registry.registry._emit(
                    {"session_id": session_id}, "model_auth_rejected",
                    {"session_id": session_id,
                     "message": str(tail.get("message"))[:300],
                     "note": "zcode 套餐不含所选模型；需人工改 CLI 模型或修 grant"})
            except Exception:
                pass
            return verdict
        if not tail.get("cooldown"):
            # 非冷却死亡：若是正常完成（有真实 assistant 交付），复位连续计数
            if tail.get("reason") == "task_complete_no_cooldown":
                _consecutive.pop(session_id, None)
            return verdict
        _counters["cooldown_deaths"] += 1
        deaths = _consecutive.get(session_id, 0) + 1
        _consecutive[session_id] = deaths
        verdict.update({"deaths": deaths, "action": "cooldown_death"})
        if not last_prompt.strip():
            verdict["action"] = "no_prompt_skip"
            log.warning("gateway-guard: %s 冷却死亡但无原 prompt 可续跑，跳过",
                        session_id)
            return verdict
        if deaths >= MAX_CONSECUTIVE_DEATHS:
            verdict["action"] = "cooldown_giveup"
            await _report_giveup(session_id, deaths)
            return verdict
        if session_id in _revive_tasks:
            verdict["action"] = "revive_already_scheduled"
            return verdict
        verdict["action"] = "revive_scheduled"
        _revive_tasks[session_id] = asyncio.create_task(
            _revive(session_id, last_prompt, deaths))
        return verdict
    except Exception:
        log.exception("gateway-guard: on_turn_end error %s", session_id)
        return verdict


def stats() -> dict:
    """healthz 暴露的 counters（cooldown_deaths/cooldown_revives 等）。"""
    return {**_counters,
            "consecutive": dict(_consecutive),
            "waiting": _waiting,
            "revive_scheduled": len(_revive_tasks)}


def _reset_for_tests() -> None:
    global _waiting, _last_launch, _wait_lock
    _consecutive.clear()
    for t in _revive_tasks.values():
        t.cancel()
    _revive_tasks.clear()
    _waiting = 0
    _last_launch = 0.0
    _wait_lock = None
    for k in _counters:
        _counters[k] = 0
