"""codex 后端：实现与 claude 后端相同的桥接接口（BRIDGE_BACKEND=codex 时启用）。

与 claude 后端的差别：无自管进程/jsonl——全部走 codex app-server JSON-RPC。
审批/问答：app-server 的 ServerRequest（method+id）→ pending map → 决策后 respond。
"""
from __future__ import annotations

import asyncio
import json
import os
import logging
import time
from .toml_compat import tomllib  # py<3.11 兼容
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import session_meta
from .codex_rpc import CodexRpc
from .codex_subagents import CodexSubagentTracker, agent_id_for_thread
from .codex_translate import CodexTranslator
from .ws import hub

rpc = CodexRpc()
log = logging.getLogger("codex-backend")

# Codex 0.167.0 app-server compact 协议（本机二进制 /usr/local/Caskroom/codex/0.167.0/bin/codex 核实）：
# - `ThreadItemPayload` 为 #[serde(tag="type", rename_all="camelCase")] 内部标签枚举，
#   变体 `ContextCompaction` 序列化 tag 为 `"contextCompaction"`（兼容 kebab `context-compaction`）。
# - `struct ContextCompactionItem with 1 element`（status），状态枚举值为
#   `in_progress` / `completed` / `failed`（亦兼容 camelCase `inProgress` / `cancelled`）。
# - `ItemStartedNotification` / `ItemCompletedNotification` 均 4 字段：
#   `(item, threadId, turnId, startedAtMs|completedAtMs)`；通知 method 为
#   `item/started` / `item/completed`，`params.threadId` 标识所属线程。
# - 通知列表中同时存在 `thread/compacted`（对应内部 `ContextCompactedEvent`）。
_CODEX_COMPACT_TIMEOUT_S = 240.0
_CODEX_COMPACT_GRACE_S = 0.5

_CODEX_KNOWN_NOTIFICATIONS = frozenset({
    'error',
    'thread/started',
    'thread/status/changed',
    'thread/readState/changed',
    'thread/archived',
    'thread/deleted',
    'thread/unarchived',
    'thread/closed',
    'thread/reverted',
    'skills/changed',
    'thread/name/updated',
    'thread/section/changed',
    'thread/attachment/updated',
    'thread/goal/updated',
    'thread/prediction/updated',
    'thread/goal/cleared',
    'thread/queue/changed',
    'project/changed',
    'thread/project/updated',
    'thread/environment/connected',
    'thread/environment/disconnected',
    'thread/settings/updated',
    'thread/tokenUsage/updated',
    'turn/started',
    'hook/started',
    'turn/completed',
    'hook/completed',
    'turn/diff/updated',
    'turn/plan/updated',
    'item/started',
    'item/autoApprovalReview/started',
    'item/autoApprovalReview/completed',
    'autoApprovalReview/strictReviewRequired',
    'item/completed',
    'item/agentMessage/delta',
    'item/plan/delta',
    'command/exec/outputDelta',
    'process/outputDelta',
    'process/exited',
    'item/commandExecution/outputDelta',
    'item/commandExecution/terminalInteraction',
    'item/fileChange/outputDelta',
    'item/fileChange/patchUpdated',
    'serverRequest/resolved',
    'item/mcpToolCall/progress',
    'mcpServer/oauthLogin/completed',
    'mcpServer/startupStatus/updated',
    'mcpServer/event/stream/notification',
    'account/updated',
    'account/gatewayOAuth/changed',
    'account/rateLimits/updated',
    'app/list/updated',
    'remoteControl/status/changed',
    'externalAgentConfig/import/progress',
    'externalAgentConfig/import/completed',
    'fs/changed',
    'item/reasoning/summaryTextDelta',
    'item/reasoning/summaryPartAdded',
    'item/reasoning/textDelta',
    'thread/compacted',
    'model/rerouted',
    'model/verification',
    'modelProvider/authRecoveryStarted',
    'modelProvider/authRecoveryCompleted',
    'turn/moderationMetadata',
    'model/safetyBuffering/updated',
    'warning',
    'guardianWarning',
    'deprecationNotice',
    'configWarning',
    'fuzzyFileSearch/sessionUpdated',
    'fuzzyFileSearch/sessionCompleted',
    'thread/realtime/started',
    'thread/realtime/itemAdded',
    'thread/realtime/item/started',
    'thread/realtime/item/transcript/delta',
    'thread/realtime/item/completed',
    'thread/realtime/transcript/delta',
    'thread/realtime/transcript/done',
    'thread/realtime/outputAudio/delta',
    'thread/realtime/sdp',
    'thread/realtime/error',
    'thread/realtime/closed',
    'windows/worldWritableWarning',
    'windowsSandbox/setupCompleted',
    'account/login/completed',
})

_COMPACT_ITEM_TYPES = frozenset({"contextCompaction", "context-compaction"})
_COMPACT_FAIL_STATUS = frozenset({"failed", "cancelled", "canceled", "interrupted", "errored"})

# thread_id -> 活跃的一次性 compact 等待器
_compact_waiters: dict[str, "_CodexCompactWaiter"] = {}
_compact_locks: dict[str, asyncio.Lock] = {}


def _codex_err_text(val) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        return str(val.get("message") or val.get("reason") or val.get("detail")
                   or val.get("title") or val.get("error") or "")
    return str(val)


def is_codex_compact_done_event(method: str, params: dict, thread_id: str) -> bool:
    """集中判定「明确的 Codex 压缩完成通知」（供终态等待器与单测复用）。

    仅认 `contextCompaction` item 完成或明确的 `thread/compacted` 通知；
    普通 `turn/completed` 或 `item/completed` 其它 item 不算压缩成功证据。
    """
    if not isinstance(params, dict):
        return False
    tid = str(params.get("threadId") or params.get("thread_id") or "")
    if thread_id and tid and tid != thread_id:
        return False
    item = params.get("item") if isinstance(params.get("item"), dict) else None
    if method in ("item/completed", "item/ended", "item/updated"):
        if item and item.get("type") in _COMPACT_ITEM_TYPES:
            st = str(item.get("status") or item.get("state") or "completed").lower()
            return st not in _COMPACT_FAIL_STATUS and st != "in_progress"
        return False
    if method in ("thread/compacted", "thread/contextCompacted", "context_compacted"):
        return True
    if "compacted" in method or "contextcompaction" in method.lower():
        if method.endswith("/started") or method.endswith("/delta"):
            return False
        return True
    return False


def _is_codex_compact_item(item: dict | None) -> bool:
    return bool(isinstance(item, dict) and item.get("type") in _COMPACT_ITEM_TYPES)


class _CodexCompactWaiter:
    """一次性 compact 终态等待器（一个 thread 同时最多一个活跃实例）。"""

    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.saw_item_started = False
        self.saw_item = False
        self.item_done = False
        self.turn_done = False
        self.turn_id: str | None = None
        self._grace_task: asyncio.Task | None = None

    def _ok(self) -> None:
        from .compact_drivers import CompactOutcome
        if not self.future.done():
            self.future.set_result(CompactOutcome(
                state="succeeded", error=None,
                result={"tokensBefore": None, "tokensAfter": None, "compactedCount": None}))

    def _fail(self, message: str, code: str = "provider.compaction_failed") -> None:
        from .compact_drivers import CompactOutcome
        if self._grace_task is not None and not self._grace_task.done():
            self._grace_task.cancel()
        if not self.future.done():
            self.future.set_result(CompactOutcome(
                state="failed",
                error={"code": code, "message": message or "codex compaction failed",
                       "providerCode": None},
                result=None))

    def _cancelled(self, message: str) -> None:
        from .compact_drivers import CompactOutcome
        if self._grace_task is not None and not self._grace_task.done():
            self._grace_task.cancel()
        if not self.future.done():
            self.future.set_result(CompactOutcome(
                state="cancelled",
                error={"code": "operation.cancelled", "message": message,
                       "providerCode": None},
                result=None))

    async def _grace_finish(self, delay: float, expect_item: bool) -> None:
        try:
            await asyncio.sleep(delay)
            if self.future.done():
                return
            if self.item_done and not self.future.done():
                # item/completed 已到（turn 正常完成或宽限期内未报错）→ 成功
                self._ok()
            elif self.turn_done and self.saw_item and not self.future.done():
                # turn/completed 已到但 contextCompaction 始终未完成 → 无法确认成功
                if not self.future.done():
                    from .compact_drivers import CompactOutcome
                    self.future.set_result(CompactOutcome(
                        state="unknown",
                        error={"code": "compact.unconfirmed",
                               "message": "codex turn 已结束但未收到 contextCompaction 完成通知",
                               "providerCode": None},
                        result=None))
        except asyncio.CancelledError:
            pass

    def _schedule_grace(self, delay: float, expect_item: bool) -> None:
        if self._grace_task is not None and not self._grace_task.done():
            return
        self._grace_task = asyncio.create_task(self._grace_finish(delay, expect_item))

    def on_notification(self, method: str, params: dict) -> None:
        if self.future.done():
            return
        item = params.get("item") if isinstance(params.get("item"), dict) else None
        tid = str(params.get("threadId") or "")
        turn_obj = params.get("turn") if isinstance(params.get("turn"), dict) else {}

        if method in ("item/started", "item/completed", "item/failed") and _is_codex_compact_item(item):
            if tid and tid != self.thread_id:
                return
            self.saw_item = True
            st = str(item.get("status") or item.get("state") or "").lower()
            err_msg = (_codex_err_text(item.get("error"))
                       or str(item.get("reason") or item.get("message") or ""))
            if method == "item/started":
                self.saw_item_started = True
                if st in _COMPACT_FAIL_STATUS:
                    self._fail(err_msg or f"contextCompaction status={st}")
                return
            if method == "item/failed" or st in _COMPACT_FAIL_STATUS:
                if st in ("cancelled", "canceled"):
                    self._cancelled(err_msg or "contextCompaction cancelled")
                else:
                    self._fail(err_msg or f"contextCompaction {method} status={st}")
                return
            # item/completed 且非失败
            self.item_done = True
            if self.turn_done:
                self._ok()
            else:
                # item 已完成但 turn/completed 未到：等 turn/completed 或短宽限期确认无错
                self._schedule_grace(_CODEX_COMPACT_GRACE_S, expect_item=False)
            return

        if is_codex_compact_done_event(method, params, self.thread_id):
            if item and (_codex_err_text(item.get("error")) or str(item.get("status") or "").lower() in _COMPACT_FAIL_STATUS):
                self._fail(_codex_err_text(item.get("error")) or "contextCompaction failed")
                return
            self.item_done = True
            self._ok()
            return

        if method == "turn/completed":
            # 若已有 compact item 进行中或本次 RPC 等待中，turn/completed 是重要终态/失败信号
            t_status = str(turn_obj.get("status") or params.get("status") or "").lower()
            t_err = _codex_err_text(turn_obj.get("error") or params.get("error"))
            self.turn_done = True
            if t_status in ("failed", "errored") or (t_err and t_status not in ("completed",)):
                self._fail(t_err or f"compact turn failed ({t_status})", "provider.compaction_failed")
                return
            if t_status in ("cancelled", "canceled", "interrupted"):
                self._cancelled(t_err or "compact turn cancelled/interrupted")
                return
            # turn 正常 completed：
            if self.item_done:
                self._ok()
            elif self.saw_item_started or self.saw_item:
                # contextCompaction item 已出现但 completed 尚未到（turn/completed 先到）：
                # 给短窗口等 item/completed 收尾；不到则交回总超时判 unknown
                self._schedule_grace(_CODEX_COMPACT_GRACE_S, expect_item=True)
            # 未见任何 compact item 的裸 turn/completed 不作为压缩成功证据（继续等 item 或超时）
            return

        if method == "error":
            if params.get("willRetry") is True:
                # codex 在当前 turn 内自动重试：compact 仍可能成功，不误判失败
                return
            if self.saw_item or self.saw_item_started or self.item_done:
                emsg = _codex_err_text(params.get("error")) or "codex error notification"
                self._fail(emsg)
            return

    def close(self) -> None:
        if self._grace_task is not None and not self._grace_task.done():
            self._grace_task.cancel()
        if not self.future.done():
            self.future.cancel()


async def handle_compact_notification(method: str, params: dict) -> bool:
    """在通知入口分发 compact 等待器；返回是否有等待器消费了该通知。"""
    if not isinstance(params, dict):
        return False
    tid = str(params.get("threadId") or params.get("thread_id") or "")
    if not tid and isinstance(params.get("turn"), dict):
        tid = str(params["turn"].get("threadId") or params["turn"].get("thread_id") or "")
    if not tid:
        return False
    waiter = _compact_waiters.get(tid)
    if waiter is None:
        return False
    waiter.on_notification(method, params)
    return False  # 不吞掉原有 translator/通知流（Codex item 类型本身不生成聊天文本帧）

APPROVAL_POLICY = {"manual": "on-request", "yolo": "on-failure", "auto": "never"}

# FIX-11：工人跑在 worktree 里产生的 rollout 会话（FIX-10 压测探针污染 app 普通对话区）。
# cwd 在 worktree 下且 session_meta 无派单标记（dispatch_id / owner_agent_id），
# 只能是工人测试残留 → 枚举时跳过。正常派单会话带标记，不受影响；
# 不在 worktrees 下的人工 codex 会话也不受影响。
WORKTREE_CWD_MARK = ".claude-bridge/worktrees/"

# 模型策略（productize v1.7.14）：不做私有路由/网关探测。
# 解析顺序固定为：显式 model > 桥 model_routing 配置 > 不传 model（跟随 CLI）。
# 绝不回退到任何硬编码模型名。见 bridge/model_routing.py。

def _effective_model(explicit: str, now=None) -> str:
    """按顺序解析当前生效模型名；返回空串 = 不传 model（跟随 CLI 默认）。"""
    try:
        from . import model_routing
        return model_routing.resolve_model(model_routing.routing_config(), explicit, now)
    except Exception as e:
        log.warning("model_routing: 解析失败视为不干预（跟随 CLI 默认）: %s", e)
        return explicit


# 模型被上游/CLI 拒绝的特征子串（通用，非任何私有网关专属）：
# turn/start 或流内返回 model not found / invalid model / profile 缺失等 400 类错误。
_MODEL_REJECT_MARKERS = (
    "model not found",
    "invalid model",
    "profile not found",
    "unknown model",
    "model does not exist",
    "not found or removed upstream",
)


def _is_model_rejected(msg: str) -> bool:
    """错误消息是否命中「模型不存在/被拒绝」特征（区分于普通网络/限流错误）。

    通用 503/429 冷却由 gateway_guard / CLI 重试处理，不在这里拦截。"""
    m = (msg or "").lower()
    return any(k in m for k in _MODEL_REJECT_MARKERS)


def _model_rejected_message(explicit: str, upstream: str) -> str:
    """构造可操作的模型拒绝错误信息：指出模型来源与上游原始错误。"""
    if explicit:
        source = f"显式参数 model={explicit!r}"
    else:
        from . import model_routing
        src = model_routing.routing_config().get("default") or ""
        source = f"model_routing 配置 default={src!r}" if src else "CLI 默认（未传 model）"
    return (f"所选模型被上游拒绝（{source}）；上游错误: {upstream}。"
            "请检查 codex config.toml 或 bridge model_routing 配置。")

# turn/start 的 approvalPolicy 枚举（实测 codex 0.167.0）无 on-failure：
# turn 级只能强制表达 manual/auto；yolo 依赖线程级 resume 设置的 on-failure
_TURN_APPROVAL_POLICY = {"manual": "on-request", "auto": "never"}

# FIX-10 看门狗：turn/start 返回 200 后 app-server 可能静默丢 turn（高并发时
# CPU 空闲、无事件、无报错，人工补发才唤醒——2026-11-17/18 多起空挂事故）。
# 启动后 N 秒内该 turn 一个事件都没流过即判定丢失：回收 busy 并自动重发一次。
# 2026-12-05：45s → 120s。网关 429 冷却期 codex 会做重试退避，期间无 turn 事件
# 但 turn 仍活着，45s 会误判丢失并重发（两次都撞冷却 → 账本 empty_delivery）。
# 配合 config.toml 重试降到 3 次（~7s 快速失败），120s 足够覆盖且不拖慢真卡死。
TURN_WATCHDOG_S = 120
# rollout 档 mtime 活性窗口：即使没有 turn 事件，rollout 近期仍在写 = turn 活着
# （重试/工具调用期间只有 rollout 写入，无 turn/* 通知）。
TURN_ROLLOUT_ACTIVE_S = 90


def _find_rollout_path(thread_id: str) -> Path | None:
    """codex rollout 档路径：`sessions/**/rollout-*-<thread_id>.jsonl`。

    档基目录按优先级三档兜底（2026-12-07 线上热修转正）：
    1. `CODEX_SESSIONS_DIR`（显式设置时优先）；
    2. `$CODEX_HOME/sessions`（146 部署只设 CODEX_HOME=/mnt/存储/codex/home，
       sessions 在其下；此前只认 ~/.codex/sessions 导致找错目录——~/.codex/sessions
       只有 2 个陈旧 rollout，真数据全在存储盘）；
    3. `~/.codex/sessions`（默认）。

    wire 档由 codex CLI 自写（桥不直写），桥以 app-server 通知为活性信号；
    找到档则事件携带真实 mtime/size，找不到退化为观测时刻。"""
    try:
        from . import wire_activity
        sess = os.environ.get("CODEX_SESSIONS_DIR")
        if not sess and os.environ.get("CODEX_HOME"):
            sess = os.path.join(os.environ["CODEX_HOME"], "sessions")
        base = Path(sess or str(Path.home() / ".codex" / "sessions"))
        if not base.is_dir():
            return None
        hits = sorted(base.glob(f"**/rollout-*{thread_id}*.jsonl"),
                      key=lambda p: p.stat().st_mtime if p.exists() else 0,
                      reverse=True)
        return hits[0] if hits else None
    except Exception:
        return None


def _rollout_recently_written(thread_id: str, window_s: float) -> bool:
    """rollout 档在最近 window_s 内是否仍在写（turn 活性旁证）。

    网关 429 重试退避期间 app-server 不产生 turn/* 通知，但会持续往 rollout
    写重试记录——据此区分"正在重试"与"turn 被静默丢弃"。读不到档一律 False
    （保持原严格语义，绝不因旁证缺失而放行真卡死）。
    """
    path = _find_rollout_path(thread_id)
    if path is None:
        return False
    try:
        return (time.time() - path.stat().st_mtime) <= window_s
    except OSError:
        return False


def _notify_activity(thread_id: str, turn_hint: str = "running") -> None:
    """codex 会话活性事件：节流/降级由 wire_activity 统一处理，绝不抛错。"""
    try:
        from . import wire_activity
        wire_activity.notify(thread_id, _find_rollout_path(thread_id),
                             turn_hint=turn_hint)
    except Exception:
        pass


def _context_limit() -> int:
    try:
        cfg = tomllib.loads(Path.home().joinpath(".codex/config.toml").read_text())
        return int(cfg.get("model_context_window", 0))
    except (OSError, tomllib.TOMLDecodeError, ValueError):
        return 0


class CodexSession:
    def __init__(self, thread_id: str):
        self.thread_id = thread_id
        self.subagent_tracker = CodexSubagentTracker(thread_id)
        self.translator = CodexTranslator(subagent_tracker=self.subagent_tracker)
        self.parent_thread_id: str = ""
        self.agent_id: str = ""
        self.agent_role: str = ""
        self.agent_nickname: str = ""
        self.agent_path: str = ""
        self.queue: list[dict] = []
        self.active: dict | None = None
        self.active_turn_id: str | None = None
        self.busy = False
        self.last_touch = time.time()
        self.pending_approvals: dict[str, dict] = {}
        self.pending_questions: dict[str, dict] = {}
        self.context_tokens = 0
        self.context_window = 0  # thread/tokenUsage/updated 上报的真实模型窗口（覆盖 config 的 1M 估写值）
        self._resumed = False
        self._thread_policy = None  # resume 成功设置的线程级 approvalPolicy
        self._lock = asyncio.Lock()
        # FIX-10 看门狗状态：turn 代际号（每轮自增，过期看门狗自然失效）、
        # 事件计数快照、丢 turn 自动重发剩余次数（有事件流过即复位）
        self._turn_epoch = 0
        self._turn_events = 0
        self._drop_retries = 0
        # 最近一次 turn 的用户 prompt 全文：网关冷却死亡（task_complete+503）
        # 时 gateway_guard 据此自动 resume 续跑原 prompt（session/上下文全保留）
        self.last_prompt = ""

    async def send(self, content: list[dict], model: str, plan_mode: bool,
                   permission_mode: str) -> str:
        self.last_touch = time.time()
        async with self._lock:
            if self.busy:
                self.queue.append({"prompt_id": uuid.uuid4().hex,
                                   "content": content,
                                   "created_at": datetime.now(timezone.utc).isoformat(),
                                   "model": model, "permission_mode": permission_mode})
                return "queued"
            await self._start_turn(content, model, permission_mode)
            return "running"

    async def _start_turn(self, content: list[dict], model: str, permission_mode: str) -> None:
        await rpc.start()
        text = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
        if text.strip():
            self.last_prompt = text
        wanted = APPROVAL_POLICY.get(permission_mode, "on-request")
        if not self._resumed:
            try:
                await rpc.call("thread/resume", {
                    "threadId": self.thread_id,
                    "approvalPolicy": wanted,
                    "sandboxPolicy": {"type": "dangerFullAccess"}})
                self._thread_policy = wanted
            except RuntimeError:
                # "already has an active writer" = 线程已加载，resume 改策略被拒；
                # 此时线程级策略不可变，只能靠 turn 级覆盖（见下）
                pass
            self._resumed = True
        elif wanted != getattr(self, "_thread_policy", None):
            # 权限档中途切换：再试一次线程级更新（仅线程恰好未加载时可行）
            try:
                await rpc.call("thread/resume", {
                    "threadId": self.thread_id,
                    "approvalPolicy": wanted,
                    "sandboxPolicy": {"type": "dangerFullAccess"}})
                self._thread_policy = wanted
            except RuntimeError:
                pass
        params: dict = {"threadId": self.thread_id,
                        "input": [{"type": "text", "text": text}]}
        # turn/start 的 approvalPolicy 枚举与线程级不同：无 on-failure。
        # manual/auto 可 turn 级强制；yolo（on-failure）只能依赖线程级策略
        # （resume 设上即生效，被 active writer 拒绝则退化为线程原策略）
        turn_level = _TURN_APPROVAL_POLICY.get(permission_mode)
        if turn_level:
            params["approvalPolicy"] = turn_level
        # turn 级显式带 sandboxPolicy：0.167.0 实测线程级 dangerFullAccess 不传导到
        # turn（默认 read-only 沙盒，写文件 operation not permitted），turn 必须自带
        params["sandboxPolicy"] = {"type": "dangerFullAccess"}
        explicit = model.split("/")[-1] if model else ""
        # productize v1.7.14：模型策略——显式 > model_routing 配置 > 不传（跟随 CLI）。
        m = _effective_model(explicit)
        if m:
            params["model"] = m
        try:
            result = await rpc.call("turn/start", params)
        except RuntimeError as e:
            if "thread not found" in str(e):
                # app-server 重启后内存里没了：resume 从 rollout 文件恢复再试一次
                await rpc.call("thread/resume", {"threadId": self.thread_id})
                result = await rpc.call("turn/start", params)
            elif _is_model_rejected(str(e)):
                # 模型被上游/CLI 拒绝：给出可操作错误，绝不静默换模型
                self.busy = False
                self.active = None
                self.active_turn_id = None
                await hub.work_changed(self.thread_id, False)
                errmsg = _model_rejected_message(explicit, str(e))
                log.error("codex model rejected: %s", errmsg)
                await hub.broadcast_ops(self.thread_id, [{
                    "op": "turn.upsert",
                    "turn": {"state": "failed", "error": errmsg[:200]}}])
                return
            else:
                raise
        turn = (result or {}).get("turn") or {}
        self.active_turn_id = turn.get("id") or None
        self.active = {"content": content,
                       "created_at": datetime.now(timezone.utc).isoformat()}
        self.busy = True
        await hub.work_changed(self.thread_id, True)
        # 活性信号：turn/start 成功即推送一次（session_activity 消费端据此
        # 判 WAIT_MACHINE；节流见 wire_activity）
        _notify_activity(self.thread_id, "running")
        # FIX-10：调度看门狗——N 秒内无事件流过即判定 turn 被静默丢弃
        self._turn_epoch += 1
        epoch = self._turn_epoch
        events0 = self._turn_events
        asyncio.create_task(
            self._watch_turn(epoch, events0, content, model, permission_mode))

    async def _watch_turn(self, epoch: int, events0: int,
                          content: list[dict], model: str,
                          permission_mode: str) -> None:
        """FIX-10：turn 启动验证。turn/start 成功但 app-server 静默丢 turn 时
        （高并发竞态，2026-11-17 P0 a2 卡 20 分钟、FIX-10 a3 卡 8.5 小时），
        自动回收并安全重发一次；重发仍丢则记日志交巡逻兜底，不无限重试。"""
        try:
            await asyncio.sleep(TURN_WATCHDOG_S)
            if self._turn_epoch != epoch or not self.busy:
                return  # turn 已正常结束/被新 turn 取代
            if self._turn_events > events0:
                self._drop_retries = 0  # turn 活着，复位重发预算
                return
            # 2026-12-05：rollout 仍在写 = turn 活着（网关重试退避期只有 rollout
            # 写入，没有 turn/* 通知）。不加这层会把"正在重试"误判为"静默丢失"。
            if _rollout_recently_written(self.thread_id, TURN_ROLLOUT_ACTIVE_S):
                log.info("turn watchdog: %s 无 turn 事件但 rollout 近 %ds 仍在写，"
                         "判定仍活跃（多为网关重试退避），延长观察",
                         self.thread_id, TURN_ROLLOUT_ACTIVE_S)
                asyncio.create_task(self._watch_turn(
                    epoch, self._turn_events, content, model, permission_mode))
                return
            log.warning("turn watchdog: %s 的 turn %s 启动 %ds 无事件，"
                        "判定静默丢失，自动重发", self.thread_id,
                        self.active_turn_id, TURN_WATCHDOG_S)
            async with self._lock:
                if self._turn_epoch != epoch or not self.busy:
                    return
                self.busy = False
                self.active = None
                self.active_turn_id = None
            await hub.work_changed(self.thread_id, False)
            if self._drop_retries < 1:
                self._drop_retries += 1
                await self.send(content, model, False, permission_mode)
            else:
                log.error("turn watchdog: %s 重发后仍无事件，放弃自动恢复"
                          "（交巡逻/人工兜底）", self.thread_id)
        except Exception:
            log.exception("turn watchdog error: %s", self.thread_id)

    def bind_parent(self, parent_tid: str, subagent_type: str = "",
                    parent_tool_call_id: str = "") -> None:
        """登记本线程为 parent_tid 的子代理（通知只路由到父会话）。"""
        if not parent_tid or parent_tid == self.thread_id:
            return
        self.parent_thread_id = parent_tid
        self.agent_id = agent_id_for_thread(self.thread_id)
        parent = registry.sessions.get(parent_tid)
        if parent is not None:
            parent.subagent_tracker.register_child(
                self.thread_id, self.agent_id, subagent_type, parent_tool_call_id,
                {"agent_role": self.agent_role, "agent_nickname": self.agent_nickname,
                 "agent_path": self.agent_path})

    async def _turn_done(self) -> None:
        async with self._lock:
            self.active = None
            self.active_turn_id = None
            # Turn-end 审计钩子（发队列前）：交付声明三对照——声称交付+零提交
            # 时追投消息入队，由下面的 queue.pop 在同会话内立即续发，不新建会话
            try:
                from . import turn_end_audit
                await turn_end_audit.audit_turn_end(self.thread_id)
            except Exception:
                pass
            # 网关冷却守门（2026-11-28 夜间战役第二道防线）：rollout 尾行
            # task_complete+503 → 退避后自动 resume 续跑原 prompt。
            # 有排队消息时不起独立续跑（queue.pop 会继续推进会话），只复位计数。
            try:
                from . import gateway_guard
                if self.queue:
                    gateway_guard._consecutive.pop(self.thread_id, None)
                else:
                    await gateway_guard.on_turn_end(
                        self.thread_id, self.last_prompt)
            except Exception:
                pass
            if self.queue:
                nxt = self.queue.pop(0)
                await self._start_turn(nxt["content"], nxt.get("model", ""),
                                       nxt.get("permission_mode", "manual"))
            else:
                self.busy = False
                # Managed Exec：turn 收尾检查未完成 awaited executions（同 claude 路径）
                try:
                    from . import execution_registry
                    verdict = await execution_registry.registry.on_turn_done(
                        self.thread_id)
                    if verdict.get("awaited"):
                        self._awaiting_exec = verdict["awaited"]
                except Exception:
                    pass
                await hub.work_changed(self.thread_id, False)

    async def steer(self, prompt_ids: list[str]) -> tuple[list[str], str]:
        """Steer in request order; failed or unprocessed prompts remain queued."""
        async with self._lock:
            if not self.busy or self.active is None:
                return [], "no active turn to steer"
            if not self.active_turn_id:
                return [], "active Codex turn has no turn id; prompts remain queued"
            by_id = {q["prompt_id"]: q for q in self.queue}
            requested_ids = list(dict.fromkeys(prompt_ids))
            missing = [pid for pid in requested_ids if pid not in by_id]
            if missing:
                return [], "queued prompt(s) not found: " + ", ".join(missing)
            steered = []
            for pid in requested_ids:
                prompt = by_id[pid]
                text = "\n".join(b.get("text", "") for b in prompt["content"]
                                 if b.get("type") == "text")
                try:
                    await rpc.call("turn/steer", {
                        "threadId": self.thread_id,
                        "expectedTurnId": self.active_turn_id,
                        "input": [{"type": "text", "text": text}],
                        "clientUserMessageId": pid})
                except (RuntimeError, AssertionError, BrokenPipeError,
                        ConnectionResetError, asyncio.TimeoutError) as e:
                    msg = f"codex turn/steer failed; unsteered prompts remain queued: {e}"
                    if steered:
                        msg += "; already steered: " + ", ".join(steered)
                    return steered, msg
                self.queue.remove(prompt)
                steered.append(pid)
            return steered, ""

    def queue_state(self) -> dict:
        return {"queued": [{"prompt_id": q["prompt_id"], "content": q["content"],
                            "created_at": q["created_at"]} for q in self.queue],
                "active": self.active}

    # ---- 审批/问答（ServerRequest 处理） ----
    async def handle_server_request(self, rpc_id: int, method: str, params: dict) -> None:
        entry_id = uuid.uuid4().hex[:12]
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        if "requestUserInput" in method:
            questions = []
            for i, q in enumerate(params.get("questions") or []):
                questions.append({
                    "id": f"q{i}", "question": q.get("question", ""),
                    "header": q.get("header", ""),
                    "options": [{"id": f"q{i}o{j}", "label": o.get("label", ""),
                                 "description": o.get("description", "")}
                                for j, o in enumerate(q.get("options") or [])],
                    "allow_other": True})
            self.pending_questions[entry_id] = {
                "fut": fut, "rpc_id": rpc_id, "question_id": entry_id,
                "questions": questions,
                "created_at": datetime.now(timezone.utc).isoformat()}
        else:
            cmd = params.get("command") or params.get("reason") or ""
            if isinstance(cmd, list):
                cmd = " ".join(str(c) for c in cmd)
            self.pending_approvals[entry_id] = {
                "fut": fut, "rpc_id": rpc_id,
                "approval_id": entry_id,
                "tool_name": "Bash" if "command" in method.lower() or "exec" in method.lower() else method,
                "action": "execute",
                "tool_input_display": {"summary": str(cmd)[:200]},
                "created_at": datetime.now(timezone.utc).isoformat()}
        try:
            decision = await asyncio.wait_for(fut, 600)
        except asyncio.TimeoutError:
            decision = {"decision": "decline"}
        finally:
            self.pending_approvals.pop(entry_id, None)
            self.pending_questions.pop(entry_id, None)
        await rpc.respond(rpc_id, decision)

    def decide_approval(self, approval_id: str, approved: bool) -> bool:
        e = self.pending_approvals.get(approval_id)
        if not e or e["fut"].done():
            return False
        e["fut"].set_result({"decision": "accept" if approved else "decline"})
        return True

    def decide_question(self, question_id: str, answers: dict) -> bool:
        e = self.pending_questions.get(question_id)
        if not e or e["fut"].done():
            return False
        result = {}
        for q in e["questions"]:
            a = answers.get(q["id"])
            if not a:
                continue
            if a.get("kind") == "single":
                result[q["id"]] = {"answers": [next(
                    (o["label"] for o in q["options"] if o["id"] == a.get("option_id")), "")]}
            elif a.get("kind") == "other":
                result[q["id"]] = {"answers": [a.get("text", "")]}
        e["fut"].set_result({"answers": result})
        return True

    async def interrupt(self) -> None:
        try:
            await rpc.call("turn/interrupt", {"threadId": self.thread_id, "turnId": "current"})
        except RuntimeError:
            pass
        self.busy = False
        self.active = None
        self.active_turn_id = None
        self.queue.clear()
        await hub.broadcast_ops(self.thread_id,
                                [{"op": "turn.upsert", "turn": {"state": "cancelled"}}])
        await hub.work_changed(self.thread_id, False)

    async def stop(self) -> None:
        pass  # 无自管进程


class CodexRegistry:
    def __init__(self):
        self.sessions: dict[str, CodexSession] = {}
        # 子 threadId → 主 threadId（FEAT-UNIFIED-SUBAGENTS：子线程事件不独立成会话）
        self.child_to_parent: dict[str, str] = {}

    def get(self, thread_id: str) -> CodexSession:
        s = self.sessions.get(thread_id)
        if not s:
            s = CodexSession(thread_id)
            self.sessions[thread_id] = s
        return s

    def register_child(self, parent_tid: str, child_tid: str, agent_id: str = "",
                       subagent_type: str = "", parent_tool_call_id: str = "",
                       meta: dict | None = None) -> str:
        if not parent_tid or not child_tid or parent_tid == child_tid:
            return ""
        self.child_to_parent[child_tid] = parent_tid
        aid = agent_id or agent_id_for_thread(child_tid)
        parent = self.get(parent_tid)
        parent.subagent_tracker.register_child(
            child_tid, aid, subagent_type, parent_tool_call_id, meta)
        child = self.sessions.get(child_tid)
        if child is not None and not child.parent_thread_id:
            child.parent_thread_id = parent_tid
            child.agent_id = aid
        return aid

    def resolve_parent(self, thread_id: str) -> str:
        """返回 thread_id 所属的主会话 id（最多向上追 4 层嵌套）。"""
        cur = thread_id
        for _ in range(4):
            nxt = self.child_to_parent.get(cur, "")
            if not nxt:
                s = self.sessions.get(cur)
                nxt = s.parent_thread_id if s else ""
            if not nxt or nxt == cur:
                break
            cur = nxt
        return cur

    def busy(self, thread_id: str) -> bool:
        s = self.sessions.get(thread_id)
        return bool(s and s.busy)

    def pending_interaction(self, thread_id: str) -> str:
        """有待审批 → "approval"，有待回答 → "question"（审批优先），否则 "none"。
        api_sessions 列表项统一调用；codex 会话对象的 pending_approvals/pending_questions
        由 getattr 兜底，缺省即 none。"""
        s = self.sessions.get(thread_id)
        if not s:
            return "none"
        if getattr(s, "pending_approvals", None):
            return "approval"
        if getattr(s, "pending_questions", None):
            return "question"
        return "none"


registry = CodexRegistry()
hub.sessions = registry.sessions  # WS reset 快照读取用


# ---------- 通知分发 ----------
def _discover_child_from_rollout(thread_id: str) -> tuple[str, dict]:
    """rollout session_meta 兜底识别子代理（parent_thread_id / thread_spawn）。

    返回 (parent_thread_id, meta)；非子代理返回 ("", {})。
    """
    path = _find_rollout_path(thread_id)
    if path is None:
        return "", {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for _ in range(8):
                line = f.readline()
                if not line:
                    break
                if "parent_thread_id" not in line and "subagent" not in line:
                    continue
                d = json.loads(line)
                p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
                if d.get("type") not in ("session_meta", None) and "id" not in p:
                    continue
                parent = str(p.get("parent_thread_id") or "")
                src = p.get("source")
                ts = (src or {}).get("thread_spawn") if isinstance(src, dict) else None
                if isinstance(ts, dict) and ts.get("parent_thread_id"):
                    parent = str(ts["parent_thread_id"])
                    return parent, {
                        "subagent_type": ts.get("agent_role") or ts.get("agent_nickname") or "codex-agent",
                        "agent_path": ts.get("agent_path"),
                        "agent_nickname": ts.get("agent_nickname"),
                    }
                if parent and parent != thread_id:
                    return parent, {"subagent_type": p.get("agent_role") or "codex-agent"}
    except (OSError, json.JSONDecodeError):
        pass
    return "", {}


async def _route_subagent_notification(method: str, tid: str, params: dict) -> bool:
    """若 tid 是已知/可识别的子代理线程，把事件归并到主会话并返回 True。"""
    parent_tid = registry.resolve_parent(tid)
    if not parent_tid or parent_tid == tid:
        # thread/started 携带完整 Thread 元数据（parentThreadId / agentRole / agentNickname）
        if method == "thread/started":
            th = params.get("thread") or {}
            ptid = str(th.get("parentThreadId") or th.get("parent_thread_id") or "")
            if ptid and ptid != tid:
                stype = str(th.get("agentRole") or th.get("agentNickname") or "codex-agent")
                registry.register_child(ptid, tid, subagent_type=stype, meta={
                    "agent_role": th.get("agentRole"),
                    "agent_nickname": th.get("agentNickname"),
                })
                parent_tid = ptid
        if not parent_tid or parent_tid == tid:
            ptid, meta = await asyncio.to_thread(_discover_child_from_rollout, tid)
            if not ptid:
                return False
            registry.register_child(ptid, tid, subagent_type=meta.get("subagent_type", ""), meta=meta)
            parent_tid = ptid

    parent = registry.get(parent_tid)
    aid = registry.register_child(parent_tid, tid)
    child_ops, child_meta = parent.subagent_tracker.handle_child_notification(tid, method, params)
    child_ops.extend(parent.subagent_tracker.sync_tool_frames(
        parent.translator.frames, parent.translator.order))
    if child_ops:
        await hub.broadcast_ops(parent_tid, child_ops)
    if child_meta and child_meta.get("usage"):
        # 子代理 token 用量不覆盖主会话 context_window；仅广播子代理自身事件已足够
        pass
    # 主会话正忙时子代理仍在跑，保持主会话活性信号（不触发主会话 busy_changed）
    if method in ("turn/started", "item/started") and parent.busy:
        _notify_activity(parent_tid, "running")
    return True


async def _on_notification(method: str, params: dict) -> None:
    tid = params.get("threadId", "")
    if not tid and isinstance(params.get("turn"), dict):
        tid = str(params["turn"].get("threadId") or "")
    if not tid and method == "thread/started":
        tid = str((params.get("thread") or {}).get("id") or "")
    if tid:
        await handle_compact_notification(method, params)
    if not tid:
        return
    if await _route_subagent_notification(method, tid, params):
        return
    sess = registry.get(tid)
    sess._turn_events += 1  # FIX-10 看门狗：turn 存活信号
    _notify_activity(tid, "running")  # wire 活性事件（节流在 wire_activity）
    # Managed Exec：codex item/commandExecution 生命周期 → worker 裸用 &/nohup
    # 的逃逸在桥侧可见即标记（不强行杀，unmanaged_bg 上报）。
    if method == "item/started":
        item = (params.get("item") or {})
        if item.get("type") == "commandExecution":
            cmd = str(item.get("command", "") or "")
            from .execution_registry import ASYNC_ESCAPE_MARKERS
            if any(m in cmd for m in ASYNC_ESCAPE_MARKERS):
                try:
                    from . import execution_registry
                    await execution_registry.registry.report_unmanaged(
                        tid, 0, cmd, reason="async_escape_codex_item")
                except Exception:
                    pass
    ops, metas, turn_done = sess.translator.handle(method, params)
    if not ops and method not in _CODEX_KNOWN_NOTIFICATIONS and not metas and not turn_done:
        try:
            from . import native_event_log
            native_event_log.record_for_session(tid, f"codex:{method}", params)
        except Exception:
            log.debug("codex native event archive failed", exc_info=True)
    if ops:
        await hub.broadcast_ops(tid, ops)
    for m in metas:
        if "usage" in m:
            sess.context_tokens = m["usage"].get("total_tokens", 0)
        if "context_window" in m:
            sess.context_window = m["context_window"]
        await hub.broadcast_meta(tid, m)
    for b in sess.translator.busy_changed:
        await hub.work_changed(tid, b)
    sess.translator.busy_changed.clear()
    if turn_done:
        _notify_activity(tid, "completed")
        await sess._turn_done()


async def _on_server_request(rpc_id: int, method: str, params: dict) -> None:
    tid = params.get("threadId", "")
    if tid:
        await registry.get(tid).handle_server_request(rpc_id, method, params)
    else:
        await rpc.respond(rpc_id, {"decision": "decline"})


rpc.on_notification = _on_notification
rpc.on_server_request = _on_server_request


# ---------- 桥接接口函数 ----------
async def ensure_rpc() -> None:
    await rpc.start()


def _iso_or_epoch(v) -> str:
    """codex thread/list 的 updatedAt/createdAt 是 Unix 秒（int 或数字字符串），
    kimi 契约要求 ISO 字符串——app 端按 ISO 解析，直接透传会被排到最后且显示 1970。"""
    if v is None:
        return ""
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(float(v), timezone.utc).isoformat()
    s = str(v)
    if s.isdigit():
        return datetime.fromtimestamp(float(s), timezone.utc).isoformat()
    return s


async def list_sessions(page_size: int = 50, include_archive: bool = False,
                        archived_only: bool = False,
                        deleted_only: bool = False) -> list[dict]:
    """archived/deleted 是 bridge 侧 session_meta 标志，在本地过滤 thread/list 结果。
    多拉一截（≥200）防止过滤后不足一页；deleted 只在 thread/list 可见的线程里找。"""
    await rpc.start()
    res = await rpc.call("thread/list", {"limit": max(page_size, 200)})
    items = []
    for t in res.get("data", []):
        tid = t["id"]
        # 子代理线程归入父会话的 subagent.*，不作为独立会话出现在列表
        if t.get("parentThreadId") or tid in registry.child_to_parent:
            ptid = t.get("parentThreadId") or registry.child_to_parent.get(tid, "")
            if ptid:
                registry.register_child(
                    ptid, tid, subagent_type=t.get("agentRole") or t.get("agentNickname") or "",
                    meta={"agent_role": t.get("agentRole"),
                          "agent_nickname": t.get("agentNickname")})
            continue
        meta = session_meta.get(tid)
        cwd = t.get("cwd") or meta["cwd"]
        if (WORKTREE_CWD_MARK in cwd
                and not meta["dispatch_id"] and not meta["owner_agent_id"]):
            continue
        archived, deleted = meta["archived"], meta["deleted"]
        if deleted_only:
            if not deleted:
                continue
        elif deleted:
            continue
        elif archived_only:
            if not archived:
                continue
        elif not include_archive and archived:
            continue
        items.append({
            "id": t["id"],
            "title": meta["title"] or (t.get("preview") or "")[:50],
            "last_prompt": t.get("preview") or "",
            "updated_at": _iso_or_epoch(t.get("updatedAt") or t.get("createdAt")),
            "busy": registry.busy(t["id"]),
            "workspace_id": ("__agent_dispatch__"
             if session_meta.get(t["id"])["owner_agent_id"]
             else session_meta.get(t["id"])["workspace_id"]),
            "pending_interaction": registry.pending_interaction(t["id"]),
        })
    if archived_only or deleted_only:
        # thread/list 不回传已被 app-server 归档的线程：用 session_meta 标志补齐，
        # 否则归档/删除后的 codex 会话在 archived_only/deleted_only 里永久不可见（无法恢复）
        seen = {t["id"] for t in res.get("data", [])}
        for f in session_meta.SESSIONS_META_DIR.glob("*.json"):
            sid = f.stem
            if sid in seen:
                continue
            m = session_meta.get(sid)
            want = m["deleted"] if deleted_only else (m["archived"] and not m["deleted"])
            if not want:
                continue
            items.append({
                "id": sid,
                "title": m["title"],
                "last_prompt": "",
                "updated_at": _iso_or_epoch(m["created_at"] or None),
                "busy": False,
                "workspace_id": ("__agent_dispatch__" if m["owner_agent_id"]
             else m["workspace_id"]),
                "pending_interaction": registry.pending_interaction(sid),
            })
    return items[:page_size]


async def create_session(cwd: str, workspace_id: str) -> dict:
    await rpc.start()
    res = await rpc.call("thread/start", {
        "cwd": cwd or str(Path.home()),
        "approvalPolicy": "on-request",
        "sandboxPolicy": {"type": "dangerFullAccess"}})
    t = res.get("thread") or {}
    tid = t.get("id", "")
    session_meta.update(tid, workspace_id=workspace_id, cwd=cwd, created_at=time.time())
    registry.get(tid)._resumed = True
    return {"id": tid, "title": "",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "workspace_id": workspace_id}


def _item_to_message(item: dict) -> dict | None:
    it = item.get("type")
    extra: dict = {}
    if it == "userMessage":
        content = [{"type": "text", "text": b.get("text", "")}
                   for b in (item.get("content") or []) if b.get("type") == "text"]
        role = "user"
    elif it == "agentMessage":
        content = [{"type": "text", "text": item.get("text", "")}]
        role = "assistant"
    elif it == "reasoning":
        parts = [str(x) for x in (item.get("summary") or []) + (item.get("content") or []) if x]
        content = [{"type": "text", "text": "\n".join(parts)}]
        role = "thinking"
    elif it == "commandExecution":
        cmd = str(item.get("command") or "")
        out = str(item.get("aggregatedOutput") or "")
        status = str(item.get("status") or "inProgress")
        done = status in ("completed", "failed", "declined")
        body = f"$ {cmd[:200]}" + (f"\n{out[:2000]}" if out else "")
        content = [{"type": "text", "text": body}]
        role = "tool"
        extra = {"tool_name": "Bash", "tool_done": done}
    elif it in ("collabAgentToolCall", "subAgentActivity"):
        from .codex_translate import _collab_tool_frame
        fr = _collab_tool_frame(item)
        content = [{"type": "text", "text": fr["display"]["summary"]}]
        role = "tool"
        extra = {"tool_name": "Agent", "tool_done": fr["state"] == "done"}
    else:
        return None
    if not any(b["text"] for b in content):
        return None
    ts = item.get("createdAt") or item.get("timestamp") or ""
    if not ts:
        from .codex_subagents import _ms_to_iso
        ts = _ms_to_iso(item.get("startedAtMs") or item.get("completedAtMs"))
    return {"id": item.get("id", ""), "role": role, "content": content,
            "created_at": ts, **extra}


async def read_messages(thread_id: str, page_size: int = 100,
                        before_id: str | None = None) -> tuple[list[dict], int]:
    await rpc.start()
    # Codex thread/items/list 单页上限 100；owner 实测该 RPC 原生支持
    # sortDirection="desc"：返回页序即【最新在前】，页与页 nextCursor 拼接后
    # 仍严格新→旧、零重叠。统一传 desc，拿到手即最新在前，不做 reverse。
    # before_id 语义：取锚点之后（更旧）一段（与 wire_canonical.read_page 对齐）。
    raw_items: list[dict] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    # 安全上限：至多翻 100 页；无 before_id 时按映射后 message 数足够即停
    # （_item_to_message 会过滤空文本/未知类型），before_id 则翻到锚点为止。
    page_limit = 100
    msg_count = 0
    for _ in range(100):
        params: dict = {"threadId": thread_id, "limit": page_limit,
                        "sortDirection": "desc"}
        if cursor:
            params["cursor"] = cursor
        res = await rpc.call("thread/items/list", params)
        data = res.get("data") or []
        # data 元素是 {turnId, item:{...}} 包装（实测 0.153.4）
        for e in data:
            if isinstance(e, dict):
                item = e.get("item") or e
                raw_items.append(item)
                if _item_to_message(item) is not None:
                    msg_count += 1
        next_cursor = res.get("nextCursor")
        if isinstance(next_cursor, (dict, list)):
            try:
                next_cursor = json.dumps(next_cursor)
            except (TypeError, ValueError):
                next_cursor = str(next_cursor)
        if next_cursor is None:
            next_cursor = ""
        next_cursor = str(next_cursor)
        if before_id:
            # 带 before_id：必须翻到锚点（或游标耗尽/页上限），不能用 message 数截断
            if any((i.get("id") or "") == before_id for i in raw_items):
                break  # 锚点已进入结果集，后续页只是更旧历史
        elif msg_count >= page_size:
            break
        if not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    # raw_items 已是【最新在前】，转成 message 后仍保持新→旧。
    msgs = [m for m in (_item_to_message(i) for i in raw_items) if m]
    if before_id:
        for i, m in enumerate(msgs):
            if m["id"] == before_id:
                msgs = msgs[i + 1:]  # 锚点之后（索引更大）= 更旧
                break
    msgs = msgs[:page_size]  # 新→旧列表直接截前 page_size，无需 reverse
    return msgs, len(msgs)


async def session_usage(thread_id: str) -> tuple[int, int]:
    sess = registry.sessions.get(thread_id)
    # 真实窗口来自 codex 遥测（如 258400）；config 的 model_context_window=1M 与实际后端不符，仅兜底
    limit = (sess.context_window if sess and sess.context_window else _context_limit())
    return (sess.context_tokens if sess else 0), limit


def _cli_default_model() -> tuple[str, str]:
    """读 codex CLI 自身 config.toml 的 model 与 model_provider；失败返回 ("", "")。"""
    try:
        import tomllib
        cfg_path = Path(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")) / "config.toml"
        cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        return str(cfg.get("model") or ""), str(cfg.get("model_provider") or "")
    except Exception:
        return "", ""


async def list_models() -> list[dict]:
    """返回当前生效的默认模型（桥 model_routing.default > CLI config.toml），不含私有硬编码。"""
    from . import model_routing
    limit = _context_limit()
    default = model_routing.routing_config().get("default") or ""
    if default:
        return [{"provider": "model_routing", "model": default,
                 "display_name": default, "max_context_size": limit}]
    model, provider = _cli_default_model()
    if model:
        return [{"provider": provider, "model": model,
                 "display_name": model, "max_context_size": limit}]
    return []


async def list_workspaces() -> list[dict]:
    from collections import Counter
    from . import workspace_scope
    await rpc.start()
    res = await rpc.call("thread/list", {"limit": 200})
    counter: Counter = Counter()
    # 调度器派生的机器会话（owner_agent_id 标记）不进 cwd 桶，归虚拟工作区；
    # 任务 worktree 路径同样归并（meta 跨桥不可见时的兜底）
    agent_n = 0
    for t in res.get("data", []):
        if session_meta.get(t["id"]).get("owner_agent_id"):
            continue
        cwd = (t.get("cwd") or session_meta.get(t["id"])["cwd"])
        if cwd and not workspace_scope.is_task_worktree(cwd):
            counter[cwd] += 1
    # meta 全扫兜底：owner 会话（含 jsonl 缺失的后端如 kimi）也聚合到虚拟工作区
    seen_ids = {t["id"] for t in res.get("data", [])}
    for f in session_meta.SESSIONS_META_DIR.glob("*.json"):
        if f.stem in seen_ids:
            continue
        if session_meta.get(f.stem).get("owner_agent_id"):
            agent_n += 1
    from .config import WORKTREE_DIR
    from .jsonl_store import workspace_id_of
    items = [{"id": workspace_id_of(cwd), "name": Path(cwd).name or cwd,
              "root": cwd, "session_count": n} for cwd, n in counter.most_common()]
    if agent_n:
        items.insert(0, {"id": "__agent_dispatch__", "name": "🤖 调度任务",
                         "root": str(WORKTREE_DIR), "session_count": agent_n})
    return items


async def undo(thread_id: str, count: int) -> tuple[bool, str]:
    try:
        await rpc.call("thread/rollback", {"threadId": thread_id, "numTurns": count})
        return True, f"rollback {count} turns"
    except RuntimeError as e:
        return False, str(e)


async def fork(thread_id: str) -> str | None:
    try:
        res = await rpc.call("thread/fork", {"threadId": thread_id})
        return ((res.get("thread") or {}).get("id"))
    except RuntimeError:
        return None


async def compact(thread_id: str, timeout: float | None = None) -> dict:
    """发起 Codex `thread/compact/start` 并等待真实 `contextCompaction` 终态。

    - 删除旧的 `except RuntimeError: pass`：RPC 连接失败/JSON-RPC error 原样抛出；
    - 在调用 RPC 之前注册一次性 `_CodexCompactWaiter`（防通知早于 RPC 响应到达）；
    - 只有 `contextCompaction` item 完成（或明确的 `thread/compacted`）才返回 succeeded；
      item/turn 失败返回 failed/cancelled；总超时无终态返回 unknown（绝不默认成功）；
    - 完成后在 finally 中清理 Future、grace task 与注册表项，防内存泄漏。
    返回 dict：{"state": "succeeded"|"failed"|"cancelled"|"unknown", "error": ..., "result": ...}
    """
    timeout_s = _CODEX_COMPACT_TIMEOUT_S if timeout is None else float(timeout)
    lock = _compact_locks.setdefault(thread_id, asyncio.Lock())
    async with lock:
        existing = _compact_waiters.get(thread_id)
        if existing is not None and not existing.future.done():
            return await asyncio.shield(existing.future)

        waiter = _CodexCompactWaiter(thread_id)
        _compact_waiters[thread_id] = waiter
        try:
            # 原样透传 RPC 异常（不吞错、不假成功）
            await rpc.call("thread/compact/start", {"threadId": thread_id})
            try:
                return await asyncio.wait_for(waiter.future, timeout=timeout_s)
            except asyncio.TimeoutError:
                from .compact_drivers import CompactOutcome
                return CompactOutcome(
                    state="unknown",
                    error={
                        "code": "compact.unknown_timeout",
                        "message": f"codex compact 超过 {timeout_s:g}s 未收到 contextCompaction 终态",
                        "providerCode": None,
                    },
                    result=None)
        finally:
            waiter.close()
            if _compact_waiters.get(thread_id) is waiter:
                _compact_waiters.pop(thread_id, None)
            _compact_locks.pop(thread_id, None)


async def archive(thread_id: str) -> None:
    session_meta.update(thread_id, archived=True)
    # app-server 已启动时同步归档其线程视图；未启动/调用失败不阻断（bridge 元数据已是真相来源）
    if rpc.proc:
        try:
            await rpc.call("thread/archive", {"threadId": thread_id})
        except RuntimeError:
            pass
