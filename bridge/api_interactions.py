"""API27（kimi code 2.7.0）：/interactions /turns /cancel 共享端点。

三后端（claude/codex/kimi）一份实现：
- interactions 直接复用 registry 的 pending_approvals/pending_questions 队列
  （与 pending_interaction 同源），响应字段对齐 2.7.0 客户端解析约定
  （interaction_id/kind/request{tool_name,action,tool_input_display|questions}/created_at）。
- turns 按 turn（一轮 user→assistant 往返）聚合 messages，统一走 get_messages
  同款读取分派；ordinal 为时间序轮次号（1 起），before_ordinal 向前翻页。
- cancel 中断进行中的 turn；无进行中 turn 幂等返回 ok:false。
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from . import backend
from .config import envelope

router = APIRouter(prefix="/api/v1/sessions")

# 聚合用全量读取上限（一条 page 拉全史，翻页在 turn 维度做）
_READ_LIMIT = 10000
_PAGE_DEFAULT = 200

# 会话对象内部字段，不得外泄
_INTERNAL_KEYS = ("fut", "tool_input", "rpc_id",
                  "approval_id", "question_id", "created_at")


def _registry():
    return backend.registry()


def _clean(entry: dict, keys=_INTERNAL_KEYS) -> dict:
    return {k: v for k, v in entry.items() if k not in keys}


# ---------- interactions：pending 审批+问答合并视图 ----------

def _canon(session_id: str) -> str:
    from .api_sessions import _canon_sid
    return _canon_sid(session_id)


@router.get("/{session_id}/interactions")
def list_interactions(session_id: str, status: str = Query("")):
    if status != "pending":
        return envelope({"items": []})
    session_id = _canon(session_id)
    sess = _registry().sessions.get(session_id)
    if not sess:
        # HOTFIX 2026-11-28：native 会话的 pending interactions 由原生服务
        # 持有——registry 无档时透传原生（此前恒空，native 审批/问答卡在
        # app 完全不可见、无法选择，owner 75a4a89e 实证）。
        if backend.is_kimi():
            from . import kimi_native_proxy as _knp
            items = []
            for it in _knp.list_interactions(session_id):
                items.append({
                    "interaction_id": it.get("interaction_id", ""),
                    "kind": it.get("kind", "approval"),
                    "request": it.get("request") or {},
                    "created_at": it.get("created_at", ""),
                })
            return envelope({"items": items})
        return envelope({"items": []})
    items = []
    for e in getattr(sess, "pending_approvals", {}).values():
        items.append({
            "interaction_id": e.get("approval_id", ""),
            "kind": "approval",
            "request": _clean(e, _INTERNAL_KEYS + ("questions",)),
            "created_at": e.get("created_at", ""),
        })
    for e in getattr(sess, "pending_questions", {}).values():
        items.append({
            "interaction_id": e.get("question_id", ""),
            "kind": "question",
            "request": {"questions": e.get("questions", [])},
            "created_at": e.get("created_at", ""),
        })
    return envelope({"items": items})


@router.post("/{session_id}/interactions/{interaction_id}")
def respond_interaction(session_id: str, interaction_id: str, body: dict):
    """2.7.0 统一响应入口：body 带 kind（approval/question），
    按 id 实际归属分派（kind 缺失时兜底）。"""
    session_id = _canon(session_id)
    sess = _registry().sessions.get(session_id)
    pending_q = getattr(sess, "pending_questions", {}) if sess else {}
    pending_a = getattr(sess, "pending_approvals", {}) if sess else {}
    if interaction_id in pending_q:
        ok = sess.decide_question(interaction_id, (body or {}).get("answers") or {})
    elif interaction_id in pending_a:
        ok = sess.decide_approval(interaction_id,
                                  (body or {}).get("decision") == "approved")
    elif backend.is_kimi() and not sess:
        # native 会话：应答透传原生（body 与原生 2.7.0 同构：kind+decision/answers）
        from . import kimi_native_proxy as _knp
        _st, _resp = _knp.respond_interaction(session_id, interaction_id,
                                              body or {})
        ok = _st == 200 and (_resp.get("code") in (0, None))
    elif (body or {}).get("kind") == "question":
        ok = False
    else:
        ok = False
    return envelope({}, code=0 if ok else 40404,
                    msg="" if ok else "interaction 不存在或已处理")


# ---------- turns：按 user→assistant 往返聚合 ----------

def _to_turn_item(entry: dict) -> dict:
    """messages 条目（id/role/content/created_at）→ 2.7.0 turn item。"""
    role = entry.get("role", "")
    text_parts: list[str] = []
    attachments: list[dict] = []
    for b in entry.get("content") or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text" and b.get("text"):
            text_parts.append(b["text"])
        elif b.get("type") == "image":
            fid = (b.get("source") or {}).get("file_id", "")
            if fid:
                attachments.append({"kind": "image", "file_id": fid})
    # 2026-11-28 渲染分层根治：thinking/tool 不再压平成 assistant_message
    # （owner 实证"操作过程/工具调用与正文无分别，很混乱"）——桌面端按
    # thinking 折叠、tool_call 卡片呈现（parseTurnsPage 已支持），安卓端
    # 丢弃非 user/assistant 项（只见干净正文）。原生 2.7.0 同语义
    # （其 type=reasoning/tool_call，此处按客户端已实现的字面量下发）。
    if role == "thinking":
        # turns 视图截断（2026-11-29 手机端加载根治）：大会话单页 3.4MB，
        # 手机 tailscale 中继 30s 读不完必超时；思考默认折叠展示，1.2KB 足够
        t = "\n".join(text_parts)
        if len(t) > 1200:
            t = t[:1200] + "\n…（思考截断，全文见消息流）"
        return {
            "item_id": entry.get("id", ""),
            "type": "thinking",
            "text": t,
            "created_at": entry.get("created_at", ""),
        }
    if role == "tool":
        done = bool(entry.get("tool_done", True))
        # 工具卡只展示摘要，2KB 封顶（同上手机端实测）
        t = "\n".join(text_parts)
        if len(t) > 2000:
            t = t[:2000] + "\n…（输出截断，全文见消息流）"
        return {
            "item_id": entry.get("id", ""),
            "type": "tool_call",
            "text": t,
            "created_at": entry.get("created_at", ""),
            "name": entry.get("tool_name", ""),
            "tool_name": entry.get("tool_name", ""),
            "tool_done": done,
            "status": "ended" if done else "running",
        }
    text = "\n".join(text_parts)
    if role == "user":
        from .wire_canonical import clean_user_display_text
        text = clean_user_display_text(text)
    return {
        "item_id": entry.get("id", ""),
        "type": "user_message" if role == "user" else "assistant_message",
        "text": text,
        "created_at": entry.get("created_at", ""),
        "origin": {"kind": role},
        "attachments": attachments,
    }


def aggregate_turns(items: list[dict]) -> list[dict]:
    """时间序 messages → turn 列表（ordinal 从 1 起）。
    每条 user 消息开新 turn；assistant 归入当前 turn；
    开头无 user 的 assistant 归入首个 turn（历史截断兜底）。"""
    turns: list[dict] = []
    for entry in reversed(items):  # 最新在前 → 时间序
        item = _to_turn_item(entry)
        if not item["text"] and not item.get("attachments") and item["type"] == "user_message":
            continue
        if entry.get("role") == "user" or not turns:
            turns.append({"ordinal": len(turns) + 1, "items": []})
        turns[-1]["items"].append(item)
    return turns


async def _read_history(session_id: str) -> list[dict]:
    """get_messages 同款三后端分派，全量读取（不分页）。"""
    if backend.is_codex():
        items, _ = await backend.read_messages(session_id, _READ_LIMIT, None)
        return items
    if backend.is_kimi():
        # HOTFIX 2026-11-28：native 档案走 wire_canonical 增量缓存快路径——
        # 旧链 kimi_messages 每次全量重扫（109MB 主控会话 turns 端点
        # 10-15s/次实证，app 进对话转圈半分钟）；与 get_messages 同源缓存，
        # 同一解析器记录结构完全一致，稳态毫秒级。to_thread 防阻塞事件循环。
        from . import wire_canonical as _wc
        _dir = _wc.find_session_dir(session_id)
        _wire = _dir / "agents" / "main" / "wire.jsonl" if _dir else None
        if _wire is not None and _wire.is_file():
            records = await asyncio.to_thread(
                _wc.parse_native_wire_cached, _wire)
            return records[::-1]  # 旧→新 反转=最新在前（read_messages 同款语义）
        sess = _registry().get(session_id)
        if hasattr(sess, "read_messages"):
            items, _ = await sess.read_messages(_READ_LIMIT, "")
            if not items:
                # KimiSdkRegistry.get 惰性恢复——cwd 哈希错位时恢复出空壳，
                # read_messages 恒空（beelink 实证）；真转录在 context.jsonl
                from . import kimi_sdk_backend as _ksb
                recs = _ksb.read_sdk_context(session_id)
                if recs:
                    return recs[::-1]  # 旧→新 反转=最新在前
        else:
            from . import kimi_sdk_backend as _ksb
            recs = _ksb.read_sdk_context(session_id)
            if recs is not None:
                return recs[::-1]
            from . import kimi_messages
            items, _ = kimi_messages.read_messages(session_id, _READ_LIMIT, "")
        return items
    from . import jsonl_store
    items, _ = jsonl_store.read_messages(session_id, _READ_LIMIT, None)
    return items


def _paginate_turns(turns: list[dict], page_size: int,
                    before_ordinal: int) -> tuple[list[dict], bool]:
    """turns 分页（get_turns 与子代理 turns 共用）：
    before_ordinal 过滤更旧 → 取末尾 page_size → 从最新往回按 600KB 字节
    预算装页（至少装 1 个 turn）→ 恢复最新在前，返回 (page, has_more)。"""
    if before_ordinal > 0:
        turns = [t for t in turns if t["ordinal"] < before_ordinal]
    _BYTE_BUDGET = 600 * 1024
    picked: list[dict] = []
    size = 0
    for t in reversed(turns[-page_size:]):  # 从最新往旧装
        t_size = sum(len(it.get("text") or "") + 240 for it in t["items"])
        if picked and size + t_size > _BYTE_BUDGET:
            break
        picked.append(t)
        size += t_size
    page = list(reversed(picked))  # 恢复最新在前
    has_more = len(turns) > len(page)
    return page, has_more


async def get_turns(session_id: str, page_size: int = Query(_PAGE_DEFAULT, ge=1),
                    before_ordinal: int = Query(0, ge=0)):
    """2.7.0 历史读取：data={turns:[{ordinal,items:[...]}], has_more}，
    turns 最新在前、turn 内时间序；before_ordinal 取更旧一页。"""
    items = await _read_history(session_id)
    turns = aggregate_turns(items)
    page, has_more = _paginate_turns(turns, page_size, before_ordinal)
    return envelope({"turns": page, "has_more": has_more})


@router.get("/{session_id}/agents/main/turns")
async def get_turns_agents(session_id: str, page_size: int = Query(_PAGE_DEFAULT, ge=1),
                           before_ordinal: int = Query(0, ge=0)):
    return await get_turns(session_id, page_size, before_ordinal)


@router.get("/{session_id}/agents/{agent_id}/turns")
async def get_agent_turns(session_id: str, agent_id: str,
                          page_size: int = Query(50, ge=1),
                          before_ordinal: int = Query(0, ge=0)):
    """只读子代理 turns：与原生 kimi-web 点开会话子代理卡片同路径。

    - agent_id == "main"：直接委托 get_turns（行为与 /agents/main/turns 一致）。
    - codex 会话：经 app-server thread/items/list（或 rollout jsonl 回退）
      读取子 thread 转录，聚合 + 同款分页。
    - claude 会话：直读 ~/.claude/projects/<slug>/<sid>/subagents/agent-<aid>.jsonl。
    - native 会话且原生服务可达：转发原生 agents/{agent_id}/turns；原生
      不可达时回落本地 wire 直读（native 子代理在 agents/<aid>/wire.jsonl）。
    - kimi 桥/SDK 会话：直读 <session_dir>/subagents/<aid>/wire.jsonl（无 wire
      回退 context.jsonl），聚合 + 同款分页；turn 标 agent_id/readonly=True。
    所有后端无转录时统一返回 code=40404。
    """
    from . import kimi_sdk_backend as _ksb
    if agent_id == "main":
        return await get_turns(session_id, page_size, before_ordinal)
    if not _ksb.is_valid_agent_id(agent_id):
        return JSONResponse(
            status_code=400,
            content=envelope({}, code=40001, msg="非法的 agent_id"))

    session_id = _canon(session_id)
    if backend.is_codex():
        from . import codex_backend as _cb
        from . import codex_subagents as _cs
        sess = _cb.registry.sessions.get(session_id)
        tracker = sess.subagent_tracker if sess is not None else None
        result = await _cs.read_subagent_records(
            session_id, agent_id, _cb.rpc, tracker)
        if result is None:
            return envelope({}, code=40404, msg="子代理转录不存在")
        records, meta = result
        turns = aggregate_turns(records[::-1])
        for t in turns:
            t["agent_id"] = agent_id
            t["readonly"] = True
        page, has_more = _paginate_turns(turns, page_size, before_ordinal)
        return envelope({"turns": page, "has_more": has_more, "meta": meta})

    if not backend.is_kimi():
        from . import claude_subagents as _csa
        result = await asyncio.to_thread(
            _csa.read_subagent_records, session_id, agent_id)
        if result is None:
            return envelope({}, code=40404, msg="子代理转录不存在")
        _sdir, records, meta = result
        turns = aggregate_turns(records[::-1])
        for t in turns:
            t["agent_id"] = agent_id
            t["readonly"] = True
        page, has_more = _paginate_turns(turns, page_size, before_ordinal)
        return envelope({"turns": page, "has_more": has_more, "meta": meta})

    from . import api_sessions
    if api_sessions.is_native_session(session_id):
        from . import kimi_native_proxy as _knp
        try:
            data = await asyncio.to_thread(
                _knp.list_agent_turns, session_id, agent_id,
                page_size, before_ordinal)
        except _knp.NativeProxyError as e:
            # 原生不可达 → 尝试本地子代理 wire 直读兜底；原生明确返回
            # HTTP 错误（如 40401 子代理不存在）则如实透传，不掩盖。
            if e.status is not None:
                parsed = getattr(e, "parsed", None) or {}
                code = parsed.get("code")
                msg = parsed.get("msg") or parsed.get("message") or e.detail
                return envelope(
                    {}, code=code if isinstance(code, int) and code else 40404,
                    msg=str(msg))
            data = None
        if data is not None:
            for t in data.get("turns") or []:
                if isinstance(t, dict):
                    t.setdefault("agent_id", agent_id)
                    t["readonly"] = True
            out = {"turns": data.get("turns") or [],
                   "has_more": bool(data.get("has_more"))}
            if isinstance(data.get("meta"), dict):
                out["meta"] = data["meta"]
            return envelope(out)

    result = await asyncio.to_thread(
        _ksb.read_subagent_turns, session_id, agent_id)
    if result is None:
        return envelope({}, code=40404, msg="子代理转录不存在")
    _sdir, records, meta = result
    turns = aggregate_turns(records[::-1])  # 旧→新 反转为最新在前
    for t in turns:
        t["agent_id"] = agent_id
        t["readonly"] = True
    page, has_more = _paginate_turns(turns, page_size, before_ordinal)
    out = {"turns": page, "has_more": has_more}
    if meta:
        out["meta"] = meta
    return envelope(out)


@router.get("/{session_id}/turns")
async def get_turns_alias(session_id: str, page_size: int = Query(_PAGE_DEFAULT, ge=1),
                          before_ordinal: int = Query(0, ge=0)):
    return await get_turns(session_id, page_size, before_ordinal)


# ---------- cancel：中断进行中的 turn（幂等） ----------

async def _cancel_native(session_id: str):
    """native 会话取消 → 代理转发原生 :cancel（与 api_interact.abort_session
    同构，2026-12-07）。kimi_native_proxy.cancel_session 内部对老版本 CLI
    回退原生 :abort；错误映射一致：不可达 503/50301、5xx 透传 HTTP 状态
    +50201、原生拒绝透传原生 code（int 时）+msg（否则桥契约 40001）
    ——绝不假成功。"""
    from . import kimi_native_proxy
    try:
        await asyncio.to_thread(kimi_native_proxy.cancel_session,
                                session_id)
    except kimi_native_proxy.NativeProxyError as e:
        log = logging.getLogger("uvicorn")
        if e.status is None:
            log.warning("native cancel unreachable for %s: %s",
                        session_id, e.detail)
            return JSONResponse(
                status_code=503,
                content=envelope({"ok": False}, code=50301,
                                 msg="原生 kimi 服务不可达，无法停止，"
                                     "请稍后重试"))
        if e.status >= 500:
            log.warning("native cancel %s for %s: %s",
                        e.status, session_id, e.detail)
            return JSONResponse(
                status_code=e.status,
                content=envelope(
                    {"ok": False, "native_status": e.status},
                    code=50201,
                    msg=f"原生 kimi 服务错误（{e.status}）"))
        parsed_err = getattr(e, "parsed", None) or {}
        native_msg = parsed_err.get("msg") or e.detail
        native_code = parsed_err.get("code")
        code = (native_code if isinstance(native_code, int) and native_code
                else 40001)
        return envelope({"ok": False}, code=code, msg=native_msg)
    return envelope({"ok": True})


@router.post("/{session_id}/cancel")
@router.post("/{session_id}:cancel")
async def cancel_turn(session_id: str):
    # native 会话不在桥 registry（registry 只收 bridge/SDK 会话），必须先于
    # registry 查询判定并代理转发，否则原生 turn 继续跑、桥返回假成功
    # （修复前 /cancel 对 native 会话恒 ok:false 即此漏洞；:abort 端点
    # api_interact.abort_session 同判定）。
    # :cancel 是 v2.7.0 客户端「中断会话」首选端点（桌面 Api.abortSession
    # 先 :cancel、仅 404 回退 :abort，405 直接抛错）——此前桥无此会话级
    # 路由，Starlette 把路径按 GET /api/v1/sessions/{session_id}（路径
    # 参数 [^/]+ 吞冒号后缀）部分匹配，方法不符回 405（2026-12-07 owner
    # 实测「中断会话」HTTP 405 事故根因）。两个式同 handler 同语义。
    from . import api_sessions
    if api_sessions.is_native_session(session_id):
        return await _cancel_native(session_id)
    sess = _registry().sessions.get(session_id)
    if sess and getattr(sess, "busy", False):
        await sess.interrupt()
        return envelope({"ok": True})
    return envelope({"ok": False})
