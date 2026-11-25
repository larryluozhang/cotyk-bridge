"""Turn-end 审计钩子（"声称完成 vs 实际完成"第三类防线的桥侧部分）。

背景（2026-11-25 凌晨实证）：工人输出完整交付报告（DELIVERY_STATUS:
COMPLETE）但忘了 git commit——分支零提交，系统按"空转"处理等 30 分钟超时，
人工补提交才救回。前两类脱节（后台进程悬挂/轮次提前收工）已由 Managed Exec
（awaited）与 P0 看门狗覆盖，本模块补第三类：声称交付但分支无提交。

审计点在 Execution Registry 的 turn/completed 监听处（三后端 _turn_done 均
调用 registry.on_turn_done，其后串行调用本模块 audit_turn_end）：

    turn 结束且收尾消息含交付声明（DELIVERY_STATUS: COMPLETE / 已交付）
    → 三对照：
      a) 工作区分支相对 base 是否有新提交（worktree.diff commits_ahead>0）
      b) 是否有 awaited executions 未结（Registry 已有语义）
      c) delivery_reports 是否有落盘记录（审计已尽力提取）

判定规则：
- 声称交付 + 分支有新提交 → 正常完成（放行）
- 声称交付 + 分支零提交 + 无 awaited → 自动追投（steer，10 分钟窗口，
  复用现有会话不新建；超时后仍零提交 → 如实上报 delivery_claimed_no_commit）
- 声称交付 + 有 awaited 未结 → 转 WAITING_MACHINE（Registry 已有语义，
  审计只记录，不抢判定）
- 未声称交付即收工 → 走既有 P0 唤醒路径（审计只记录 NOT_CLAIMED）

幂等：同一 turn 只追投一次（per-session 内存集合）；审计事件落
audit.jsonl（event=turn_end_audit）。
"""
from __future__ import annotations

import asyncio
import json
import re
import time

# 追投窗口（秒）：从 turn 结束起 10 分钟内允许 worker 补提交救回；
# 窗口过后仍零提交 → 如实上报未交付（取代 30 分钟空转超时）
STEER_WINDOW_S = 600

# 交付声明模式：COTYK 协议的 DELIVERY_STATUS 行（COMPLETE/PARTIAL/BLOCKED），
# 或中文收尾词（已交付/已完成）。任一命中即算"声称交付"。
_CLAIM_PATTERNS = (
    re.compile(r"DELIVERY_STATUS\s*:\s*(COMPLETE|PARTIAL)", re.IGNORECASE),
    re.compile(r"已交付|已完成"),
)

_CLAIM_RE = re.compile(r"DELIVERY_STATUS\s*:\s*(COMPLETE|PARTIAL)", re.IGNORECASE)

_audit_state: dict[str, dict] = {}
_steer_sent: set[str] = set()
_timers: dict[str, asyncio.Task] = {}
_turn_text_cache: dict[str, str] = {}

STEER_TEXT = (
    "【桥审计】你的交付报告声称完成，但本会话工作区分支相对 base 没有任何新提交。"
    "立即在工作区内 git add/commit 并 git push 到分支；若确无代码改动，"
    "请在下一轮回复中说明 CHANGES 为何为空。"
)


def _audit_key(session_id: str, turn_id: str) -> str:
    return f"{session_id}:{turn_id or 'latest'}"


def claims_delivery(text: str) -> bool:
    return any(p.search(text or "") for p in _CLAIM_PATTERNS)


def _save_audit_event(session_id: str, turn_id: str, verdict: dict) -> None:
    try:
        from . import audit
        audit.log_event(
            event="turn_end_audit",
            endpoint="turn_end_audit",
            summary=f"{verdict.get('verdict')} sid={session_id[:8]} "
                    f"turn={turn_id or 'latest'}",
            **{k: v for k, v in verdict.items()
               if isinstance(v, (str, int, bool))})
    except Exception:
        pass


def _read_turn_text(session_id: str, turn_id: str) -> str | None:
    """尽力读取本轮 assistant 输出全文（供交付声明检测；失败返回 None）。"""
    try:
        from . import api_sessions, delivery_report, jsonl_store, kimi_messages
        try:
            items, _ = jsonl_store.read_messages(session_id, 10 ** 6, None)
        except Exception:
            items = None
        if items is None or (not items and _backend_kind(session_id) == "kimi"):
            try:
                items, _ = kimi_messages.read_messages(session_id, 10 ** 6, None)
            except Exception:
                items = None
        if not items:
            return None
        turn_msgs, _ = api_sessions._slice_turn(items, turn_id)
        return delivery_report.turn_text(turn_msgs)
    except Exception:
        return None


def _backend_kind(session_id: str) -> str:
    try:
        from . import session_meta
        return session_meta.get(session_id).get("backend") or ""
    except Exception:
        return ""


async def _steer(session_id: str, text: str) -> bool:
    """经桥现有 send 通道追投（复用同会话，不新建；busy 时排队注入
    turn 结束后自动续发，空闲时直接起新轮，均不丢消息）。返回是否送达。"""
    try:
        from . import backend
        sess = backend.registry().get(session_id)
        if sess is None:
            return False
        status = await sess.send(
            content=[{"type": "text", "text": text}],
            model="", plan_mode=False, permission_mode="manual")
        return status in ("queued", "running")
    except Exception:
        return False


def _branch_has_commits(session_id: str) -> bool | None:
    """工作区分支相对固化 base 是否有新提交。无 worktree/查询失败 → None。"""
    try:
        from . import session_meta, worktree
        meta = session_meta.get(session_id)
        if not meta.get("ws_id") and not meta.get("worktree_path"):
            return None
        d = worktree.diff(session_id)
        return (d.get("commits_ahead") or 0) > 0
    except Exception:
        return None


def _report_recorded(session_id: str, turn_id: str) -> bool:
    try:
        from . import delivery_report
        if delivery_report.load_report(session_id, turn_id or "latest"):
            return True
        # 报告通常由调度器侧端点落盘；audit 路径尽力而为，缺 turn_id 时不误判
        return False
    except Exception:
        return False


async def _window_expired(session_id: str, turn_id: str, key: str) -> None:
    """追投窗口（10 分钟）过后复查：仍零提交 → 如实上报未交付。"""
    try:
        await asyncio.sleep(STEER_WINDOW_S)
        has = _branch_has_commits(session_id)
        verdict = {
            "verdict": "delivery_claimed_no_commit" if not has else "rescued_by_commit",
            "session_id": session_id, "turn_id": turn_id or "latest",
            "claimed": True, "branch_has_commits": has,
            "report_recorded": _report_recorded(session_id, turn_id),
            "steered": True, "window_s": STEER_WINDOW_S,
            "ts": time.time(),
        }
        _audit_state[key] = verdict
        _save_audit_event(session_id, turn_id, verdict)
        if not has:
            try:
                from . import execution_registry
                await execution_registry.registry._emit(
                    {"session_id": session_id}, "delivery_claimed_no_commit",
                    {"session_id": session_id, "turn_id": turn_id or "latest",
                     "note": "交付报告声称完成但窗口过后分支仍零提交，"
                             "如实上报未交付（不再等 30 分钟空转超时）"})
            except Exception:
                pass
    finally:
        _timers.pop(key, None)


async def audit_turn_end(session_id: str, turn_id: str = "",
                         attempt_id: str = "", turn_text: str | None = None) -> dict:
    """turn/completed 监听点：交付声明三对照。幂等（同一 turn 只追投一次）。

    返回 verdict dict（含 verdict 字段），并落 audit.jsonl
    （event=turn_end_audit）。所有子步骤异常都被吞掉——审计不得阻断 turn 收尾。
    """
    key = _audit_key(session_id, turn_id)
    if _audit_state.get(key, {}).get("verdict") in (
            "delivery_claimed_no_commit", "rescued_by_commit"):
        return _audit_state[key]

    text = turn_text
    if text is None:
        text = _turn_text_cache.pop(key, None)
    if text is None:
        text = await asyncio.get_event_loop().run_in_executor(
            None, _read_turn_text, session_id, turn_id)

    claimed = claims_delivery(text or "")
    has_awaited = None
    try:
        from . import execution_registry
        has_awaited = bool(
            execution_registry.registry.unfinished(session_id, awaited_only=True))
    except Exception:
        pass
    has_commits = _branch_has_commits(session_id)
    recorded = _report_recorded(session_id, turn_id)

    if not claimed:
        verdict = {
            "verdict": "not_claimed", "claimed": False,
            "branch_has_commits": has_commits, "awaited_open": bool(has_awaited),
            "report_recorded": recorded,
            "session_id": session_id, "turn_id": turn_id or "latest",
            "ts": time.time(),
        }
        _audit_state[key] = verdict
        _save_audit_event(session_id, turn_id, verdict)
        return verdict

    if has_awaited:
        # 转 WAITING_MACHINE：Registry.on_turn_done 已上报
        # turn_completed_with_running_execution，审计只记录不抢判定
        verdict = {
            "verdict": "claimed_awaited_open", "claimed": True,
            "branch_has_commits": has_commits, "awaited_open": True,
            "report_recorded": recorded,
            "session_id": session_id, "turn_id": turn_id or "latest",
            "ts": time.time(),
        }
        _audit_state[key] = verdict
        _save_audit_event(session_id, turn_id, verdict)
        return verdict

    if has_commits:
        verdict = {
            "verdict": "claimed_with_commits", "claimed": True,
            "branch_has_commits": True, "awaited_open": False,
            "report_recorded": recorded,
            "session_id": session_id, "turn_id": turn_id or "latest",
            "ts": time.time(),
        }
        _audit_state[key] = verdict
        _save_audit_event(session_id, turn_id, verdict)
        return verdict

    # 声称交付 + 零提交 + 无 awaited → 自动追投（幂等：同一 turn 只一次）
    verdict = {
        "verdict": "steering", "claimed": True,
        "branch_has_commits": False, "awaited_open": False,
        "report_recorded": recorded,
        "steered": False, "steer_error": "",
        "session_id": session_id, "turn_id": turn_id or "latest",
        "ts": time.time(),
    }
    if key not in _steer_sent:
        _steer_sent.add(key)
        ok = await _steer(session_id, STEER_TEXT)
        verdict["steered"] = ok
        if not ok:
            verdict["steer_error"] = "steer 未注入（会话不在桥注册表）"
        # 无论 steer 是否注入，10 分钟窗口后复查并如实上报
        if key not in _timers:
            _timers[key] = asyncio.create_task(
                _window_expired(session_id, turn_id, key))
    else:
        prev = _audit_state.get(key) or {}
        verdict["steered"] = bool(prev.get("steered"))
        verdict["steer_error"] = prev.get("steer_error", "")
    _audit_state[key] = verdict
    _save_audit_event(session_id, turn_id, verdict)
    return verdict


def cache_turn_text(session_id: str, turn_id: str, text: str) -> None:
    """后端在 turn 进行中拿到的 assistant 文本可暂存，供审计避免二次读档。"""
    if text:
        _turn_text_cache[_audit_key(session_id, turn_id)] = text
        _turn_text_cache[_audit_key(session_id, "latest")] = text


def _reset_for_tests() -> None:
    _audit_state.clear()
    _steer_sent.clear()
    for t in _timers.values():
        t.cancel()
    _timers.clear()
    _turn_text_cache.clear()
