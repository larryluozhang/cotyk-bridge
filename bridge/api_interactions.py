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
import json
import logging

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from . import backend
from .drivers.base import TurnResult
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


def _driver(session_id: str):
    from . import driver_router
    try:
        return driver_router.get_driver(session_id)
    except Exception:
        return None


def _driver_id(session_id: str) -> str:
    from . import driver_router
    try:
        return driver_router.resolve_driver_id(session_id)
    except Exception:
        return ""


def _registry_interactions(sess) -> list[dict]:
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
    return items


def _respond_registry_interaction(session_id: str, interaction_id: str,
                                  body: dict) -> dict:
    sess = _registry().sessions.get(session_id)
    pending_q = getattr(sess, "pending_questions", {}) if sess else {}
    pending_a = getattr(sess, "pending_approvals", {}) if sess else {}
    if interaction_id in pending_q:
        ok = bool(sess.decide_question(
            interaction_id, (body or {}).get("answers") or {}))
    elif interaction_id in pending_a:
        ok = bool(sess.decide_approval(
            interaction_id, (body or {}).get("decision") == "approved"))
    else:
        ok = False
    return envelope({}, code=0 if ok else 40404,
                    msg="" if ok else "interaction 不存在或已处理")


def _list_native_interactions(session_id: str, status: str) -> list[dict]:
    if status != "pending":
        return []
    from . import kimi_native_proxy
    return [{
        "interaction_id": item.get("interaction_id", ""),
        "kind": item.get("kind", "approval"),
        "request": item.get("request") or {},
        "created_at": item.get("created_at", ""),
    } for item in kimi_native_proxy.list_interactions(session_id)]


def _respond_native_interaction(session_id: str, interaction_id: str,
                                body: dict) -> TurnResult:
    from . import kimi_native_proxy
    status, response = kimi_native_proxy.respond_interaction(
        session_id, interaction_id, body or {})
    ok = status == 200 and (response.get("code") in (0, None))
    return TurnResult(ok=ok, data={}, code=0 if ok else 40404,
                      msg="" if ok else "interaction 不存在或已处理")


# ---------- interactions：pending 审批+问答合并视图 ----------

def _canon(session_id: str) -> str:
    from .api_sessions import _canon_sid
    return _canon_sid(session_id)


@router.get("/{session_id}/interactions")
def list_interactions(session_id: str, status: str = Query("")):
    if status != "pending":
        return envelope({"items": []})
    session_id = _canon(session_id)
    driver = _driver(session_id)
    if driver is not None:
        try:
            items = driver.list_interactions(session_id, status)
            return envelope({"items": items})
        except Exception:
            pass
    sess = _registry().sessions.get(session_id)
    return envelope({"items": _registry_interactions(sess) if sess else []})


@router.post("/{session_id}/interactions/{interaction_id}")
def respond_interaction(session_id: str, interaction_id: str, body: dict):
    session_id = _canon(session_id)
    driver = _driver(session_id)
    if driver is not None:
        try:
            result = driver.respond_interaction(session_id, interaction_id, body)
            if result is not None:
                if result.data:
                    return envelope(result.data, code=result.code, msg=result.msg)
                return envelope({}, code=result.code, msg=result.msg)
        except Exception:
            pass
    return _respond_registry_interaction(session_id, interaction_id, body)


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
    """按会话归属读取全量历史；保留此薄壳供既有调用与 monkeypatch。"""
    driver = _driver(session_id)
    if driver is not None:
        try:
            result = await driver.read_turns(session_id, {"limit": _READ_LIMIT})
            if result.data:
                return list(result.data.get("items") or [])
        except Exception:
            pass
    return await _read_history_legacy(session_id)


async def _read_history_legacy(session_id: str) -> list[dict]:
    driver_id = _driver_id(session_id)
    if driver_id == "codex-app-server":
        from . import codex_backend
        items, _ = await codex_backend.read_messages(session_id, _READ_LIMIT, None)
        return items
    if driver_id in ("kimi-native", "kimi-sdk-legacy", "kimi-acp-legacy"):
        from . import wire_canonical as _wc
        _dir = _wc.find_session_dir(session_id)
        _wire = _dir / "agents" / "main" / "wire.jsonl" if _dir else None
        if _wire is not None and _wire.is_file():
            records = await asyncio.to_thread(
                _wc.parse_native_wire_cached, _wire)
            return records[::-1]
        sess = _registry().get(session_id)
        if hasattr(sess, "read_messages"):
            items, _ = await sess.read_messages(_READ_LIMIT, "")
            if items:
                return items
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
    """只读子代理 turns：按会话 Driver 读取对应子代理转录。"""
    from . import kimi_sdk_backend as _ksb
    if agent_id == "main":
        return await get_turns(session_id, page_size, before_ordinal)
    if not _ksb.is_valid_agent_id(agent_id):
        return JSONResponse(
            status_code=400,
            content=envelope({}, code=40001, msg="非法的 agent_id"))

    session_id = _canon(session_id)
    driver = _driver(session_id)
    if driver is not None:
        try:
            result = await driver.read_subagent_turns(
                session_id, agent_id,
                {"page_size": page_size, "before_ordinal": before_ordinal})
        except Exception:
            result = None
        if result is not None:
            if result.http_status != 200 or result.code:
                return envelope(result.data, code=result.code, msg=result.msg)
            if "records" in result.data:
                records = result.data.get("records") or []
                meta = result.data.get("meta")
                turns = aggregate_turns(records[::-1])
            else:
                turns = result.data.get("turns") or []
                meta = result.data.get("meta")
            for turn in turns:
                if isinstance(turn, dict):
                    turn.setdefault("agent_id", agent_id)
                    turn["readonly"] = True
            page, has_more = _paginate_turns(turns, page_size, before_ordinal)
            out = {"turns": page, "has_more": has_more}
            if meta:
                out["meta"] = meta
                _fill_subagent_meta(session_id, agent_id, out["meta"])
            return envelope(out)

    driver_id = _driver_id(session_id)
    if driver_id == "codex-app-server":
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
        _fill_subagent_meta(session_id, agent_id, meta)
        return envelope({"turns": page, "has_more": has_more, "meta": meta})

    if driver_id == "claude-stream-json":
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
        _fill_subagent_meta(session_id, agent_id, meta)
        return envelope({"turns": page, "has_more": has_more, "meta": meta})

    if driver_id == "kimi-native":
        from . import kimi_native_proxy as _knp
        try:
            data = await asyncio.to_thread(
                _knp.list_agent_turns, session_id, agent_id,
                page_size, before_ordinal)
        except _knp.NativeProxyError as e:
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
                _fill_subagent_meta(session_id, agent_id, out["meta"])
            return envelope(out)

    result = await asyncio.to_thread(
        _ksb.read_subagent_turns, session_id, agent_id)
    if result is None:
        return envelope({}, code=40404, msg="子代理转录不存在")
    _sdir, records, meta = result
    turns = aggregate_turns(records[::-1])
    for t in turns:
        t["agent_id"] = agent_id
        t["readonly"] = True
    page, has_more = _paginate_turns(turns, page_size, before_ordinal)
    out = {"turns": page, "has_more": has_more}
    if meta:
        out["meta"] = meta
        _fill_subagent_meta(session_id, agent_id, out["meta"])
    return envelope(out)


def _fill_subagent_meta(session_id: str, agent_id: str, meta: dict) -> None:
    """统一补齐子代理 meta 的 model/status（默认空串/completed，缺省不 500）。"""
    from . import kimi_sdk_backend as _ksb
    from .api_sessions import (
        _subagent_status, _resolve_kimi_subagent_model)
    status = str(meta.get("status") or "")
    sdir = None
    try:
        found = _ksb.find_sdk_session_dir(session_id)
        if found is not None:
            sdir = found
    except Exception:
        sdir = None
    wire = None
    # 磁盘 meta.json（含 launch_spec 等嵌套键）也并入 lookup，防止调用方传入的
    # meta 缺 launch_spec 时漏读；meta 自身已有的非空值优先，不被覆盖丢失。
    lookup_meta: dict = dict(meta)
    if sdir is not None:
        for sub_name in ("subagents", "agents"):
            adir = sdir / sub_name / agent_id
            meta_path = adir / "meta.json"
            if meta_path.is_file():
                try:
                    loaded = json.loads(
                        meta_path.read_text(
                            encoding="utf-8", errors="replace"))
                    if isinstance(loaded, dict):
                        for k, v in loaded.items():
                            lookup_meta.setdefault(k, v)
                        if not status:
                            status = str(loaded.get("status") or "")
                except (OSError, json.JSONDecodeError):
                    pass
            wire_path = adir / "wire.jsonl"
            if wire_path.is_file():
                wire = wire_path
                break
    if wire is not None:
        if not status:
            status = _subagent_status({}, wire, None)
    # 仅 kimi SDK 会话才做父会话模型兜底（非 kimi 驱动保持原行为）。
    is_kimi = sdir is not None
    model, source = _resolve_kimi_subagent_model(
        lookup_meta, wire, session_id if is_kimi else "")
    meta["model"] = model or ""
    meta["model_source"] = source
    meta.setdefault("status", status or "completed")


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
    from . import api_sessions, driver_router

    sid = api_sessions._canon_sid(session_id)
    try:
        driver = driver_router.get_driver(sid)
    except LookupError:
        return envelope({"ok": False})
    if api_sessions.is_native_session(sid):
        return await _cancel_native(sid)
    result = await driver.cancel(sid)
    if result.http_status != 200:
        return JSONResponse(status_code=result.http_status,
                            content=envelope(result.data, code=result.code,
                                             msg=result.msg))
    if result.data in ({"ok": True}, {"ok": False}):
        return envelope(result.data)
    return envelope({"ok": bool(result.ok)} if result.code == 0
                    else {"ok": False}, code=result.code, msg=result.msg)
