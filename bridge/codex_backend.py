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
from .codex_translate import CodexTranslator
from .ws import hub

rpc = CodexRpc()
log = logging.getLogger("codex-backend")

APPROVAL_POLICY = {"manual": "on-request", "yolo": "on-failure", "auto": "never"}

# FIX-11：工人跑在 worktree 里产生的 rollout 会话（FIX-10 压测探针污染 app 普通对话区）。
# cwd 在 worktree 下且 session_meta 无派单标记（dispatch_id / owner_agent_id），
# 只能是工人测试残留 → 枚举时跳过。正常派单会话带标记，不受影响；
# 不在 worktrees 下的人工 codex 会话也不受影响。
WORKTREE_CWD_MARK = ".claude-bridge/worktrees/"

# 2026-12-19 实证：FreeLLMAPI 网关已下线 auto:146codex 路由组，周末/夜间窗口
# 仍盲发该模型导致 codex 工人全部 400（Profile '146codex' not found）→ empty_delivery。
# 窗口模型必须经网关 /v1/models 可用性校验，缺失时回退 auto:codex（60s 缓存）。
_FALLBACK_MODEL = "auto:codex"
_OFFPEAK_CANDIDATE = "auto:146codex"
_gw_models_cache: tuple[float, set[str] | None] = (0.0, None)


def _gateway_model_ids() -> set[str] | None:
    """查询 FreeLLMAPI 网关可用模型 id 集合；不可达/未配 key 返回 None（60s 缓存）。"""
    global _gw_models_cache
    now = time.time()
    if now - _gw_models_cache[0] < 60.0:
        return _gw_models_cache[1]
    ids: set[str] | None = None
    try:
        import urllib.request
        from .codex_rpc import codex_env
        cfg = tomllib.loads(Path.home().joinpath(".codex/config.toml").read_text())
        prov = (cfg.get("model_providers") or {}).get("freellmapi") or {}
        base = str(prov.get("base_url") or "").rstrip("/")
        key = codex_env().get("FREELLMAPI_API_KEY") or ""
        if base and key:
            req = urllib.request.Request(
                f"{base}/models", headers={"Authorization": f"Bearer {key}"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            ids = {str(m.get("id")) for m in (data.get("data") or [])
                   if isinstance(m, dict) and m.get("id")}
    except Exception as e:
        log.warning("gateway /models probe failed: %s", e)
        ids = None
    _gw_models_cache = (now, ids)
    return ids


def _available_offpeak_model() -> str:
    """窗口内候选模型可用才用，否则回退 auto:codex；窗口外返回空串。"""
    cand = _offpeak_model()
    if not cand:
        return ""
    ids = _gateway_model_ids()
    if ids is not None and cand not in ids:
        log.warning("offpeak model %s absent from gateway; fallback to %s",
                    cand, _FALLBACK_MODEL)
        return _FALLBACK_MODEL
    return cand


def _offpeak_model() -> str:
    """东八区免费额度窗口返回 auto:146codex，否则空串（用默认）。

    窗口：每日 23:00-09:00 + 周末加长（周五 23:00 至周一 09:00，
    2026-11-13 起 GLM 周末额度促销）。显式 model 永远优先。

    窗口内走网关 auto:146codex 路由组（zcode shim → conatus-free → glm…）：
    首选仍是 zcode 免费额度，grant 异常时由网关自动回退，不直指单路由。
    2026-12-05 起作废两处直指：zcode-glm-5.3-flash 不在 grant 内（shim
    "active grant covers: GLM-5.4" 拒答且 error=null 假成功）；降级目标
    kimi-for-coding 是周额度，耗尽后 429 整周不恢复。
    ~/.cotyk-bridge/glm_grant_broken 开关随之失效。
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    h, wd = now.hour, now.weekday()          # wd: 周一=0 ... 周日=6
    weekend = (wd == 4 and h >= 23) or wd in (5, 6) or (wd == 0 and h < 9)
    nightly = h >= 23 or h < 9
    if weekend or nightly:
        return "auto:146codex"
    return ""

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
        self.translator = CodexTranslator()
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
        # 东八区 23:00-09:00 窗口内默认走 zcode 免费额度（GLM 5.3 Flash）；
        # 窗口外用配置默认模型。显式指定的 model 永远优先。
        m = explicit or _available_offpeak_model()
        if m:
            params["model"] = m
        try:
            result = await rpc.call("turn/start", params)
        except RuntimeError as e:
            if "thread not found" in str(e):
                # app-server 重启后内存里没了：resume 从 rollout 文件恢复再试一次
                await rpc.call("thread/resume", {"threadId": self.thread_id})
                result = await rpc.call("turn/start", params)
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

    def get(self, thread_id: str) -> CodexSession:
        s = self.sessions.get(thread_id)
        if not s:
            s = CodexSession(thread_id)
            self.sessions[thread_id] = s
        return s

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
async def _on_notification(method: str, params: dict) -> None:
    tid = params.get("threadId", "")
    if not tid:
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
        meta = session_meta.get(t["id"])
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
    if it == "userMessage":
        content = [{"type": "text", "text": b.get("text", "")}
                   for b in (item.get("content") or []) if b.get("type") == "text"]
        role = "user"
    elif it == "agentMessage":
        content = [{"type": "text", "text": item.get("text", "")}]
        role = "assistant"
    else:
        return None
    if not any(b["text"] for b in content):
        return None
    return {"id": item.get("id", ""), "role": role, "content": content,
            "created_at": item.get("createdAt") or item.get("timestamp") or ""}


async def read_messages(thread_id: str, page_size: int = 100,
                        before_id: str | None = None) -> tuple[list[dict], int]:
    await rpc.start()
    res = await rpc.call("thread/items/list",
                         {"threadId": thread_id, "limit": page_size * 3})
    # data 元素是 {turnId, item:{...}} 包装（实测 0.153.4）
    raw_items = [(e.get("item") or e) for e in res.get("data", [])]
    msgs = [m for m in (_item_to_message(i) for i in raw_items) if m]
    # 统一成最新在前；before_id 锚定向旧翻页
    msgs.reverse()
    if before_id:
        for i, m in enumerate(msgs):
            if m["id"] == before_id:
                msgs = msgs[i + 1:]
                break
    return msgs[:page_size], min(len(msgs), page_size)


async def session_usage(thread_id: str) -> tuple[int, int]:
    sess = registry.sessions.get(thread_id)
    # 真实窗口来自 codex 遥测（如 258400）；config 的 model_context_window=1M 与实际后端不符，仅兜底
    limit = (sess.context_window if sess and sess.context_window else _context_limit())
    return (sess.context_tokens if sess else 0), limit


async def list_models() -> list[dict]:
    """只暴露当前实际可用的默认路由模型（auto:146codex 下线时回退 auto:codex）。"""
    limit = _context_limit()
    ids = await asyncio.to_thread(_gateway_model_ids)
    model = (_OFFPEAK_CANDIDATE if (ids is None or _OFFPEAK_CANDIDATE in ids)
             else _FALLBACK_MODEL)
    return [{"provider": "freellmapi", "model": model,
             "display_name": model, "max_context_size": limit}]


async def list_workspaces() -> list[dict]:
    from collections import Counter
    await rpc.start()
    res = await rpc.call("thread/list", {"limit": 200})
    counter: Counter = Counter()
    for t in res.get("data", []):
        # 调度器派生的机器会话（owner_agent_id 标记）不进 cwd 桶，归虚拟工作区
        if session_meta.get(t["id"]).get("owner_agent_id"):
            continue
        cwd = (t.get("cwd") or session_meta.get(t["id"])["cwd"])
        if cwd:
            counter[cwd] += 1
    # meta 全扫兜底：owner 会话（含 jsonl 缺失的后端如 kimi）也聚合到虚拟工作区
    agent_n = 0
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


async def compact(thread_id: str) -> None:
    try:
        await rpc.call("thread/compact/start", {"threadId": thread_id})
    except RuntimeError:
        pass


async def archive(thread_id: str) -> None:
    session_meta.update(thread_id, archived=True)
    # app-server 已启动时同步归档其线程视图；未启动/调用失败不阻断（bridge 元数据已是真相来源）
    if rpc.proc:
        try:
            await rpc.call("thread/archive", {"threadId": thread_id})
        except RuntimeError:
            pass
