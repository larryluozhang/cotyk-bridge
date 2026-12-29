"""sessions / messages / profile / prompts / search 端点（M2：对话）。"""
from __future__ import annotations

import asyncio
import json
import os
import logging
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse

from . import backend, jsonl_store, session_meta
from . import kimi_native_listing

_WEEK = 7 * 86400


def _jsonl_active_after_delete(scan: dict, meta: dict) -> bool:
    """软删除的会话 jsonl 是否在删除之后仍有新活动。

    deleted_at>0：mtime > deleted_at 即恢复；
    deleted_at==0（旧数据无此键）：mtime 在最近 7 天内也恢复（一次性兜底）。"""
    mtime = scan.get("mtime", 0.0)
    deleted_at = meta.get("deleted_at") or 0.0
    if deleted_at:
        return mtime > deleted_at
    return (time.time() - mtime) < _WEEK
from .config import envelope
from .drivers.base import TurnResult

# 注意：必须在进程启动后解析（launchd kickstart 后 BRIDGE_BACKEND 才确定），
# 不能在 import 期固化 registry 引用
def _registry():
    return backend.registry()


def _process_driver_id(session_id: str) -> str:
    """Legacy fallback for sessions without persisted meta.

    Product traffic normally resolves from per-session meta; this helper keeps
    old direct-call tests and unregistered legacy ids aligned with the process
    backend without spreading backend checks into endpoint bodies.
    """
    from . import driver_router
    if session_meta.exists(session_id):
        return driver_router.resolve_driver_id(session_id)
    try:
        if backend.is_codex():
            return driver_router.CODEX_APP_SERVER
        if backend.is_kimi():
            if is_native_session(session_id):
                return driver_router.KIMI_NATIVE
            return driver_router.KIMI_SDK_LEGACY
    except Exception:
        pass
    return driver_router.resolve_driver_id(session_id)

router = APIRouter(prefix="/api/v1")

# Legacy process-level compatibility is deliberately confined to aggregates and
# id normalization. Per-session detail/read/write paths resolve from meta driver.
_LEGACY_AGGREGATE_EXEMPT = {
    "_canon_sid",
    "search",
    "list_sessions",
    "_process_driver_id",
}

async def _native_model_availability_gate(model: str):
    """native 发送/创建前模型可用性校验（2026-12-21 502 根治）。

    原生 Kimi 服务读本机 config.toml；桥 overlay 已授权的模型须同步进原生
    配置才可解析。此处只拦「显式真名且未声明」的请求：裸 auto:* 由
    kimi_native_proxy 剥掉后走原生默认路由，不校验；declared 为 None
    （配置不可读）时保持宽松放行，不阻塞发送。"""
    from . import kimi_sdk_config
    m = (model or "").strip()
    if not m or m.startswith("auto:"):
        return None
    try:
        declared = kimi_sdk_config.kimi_declared_model_keys()
    except Exception:
        return None
    if declared is None:
        return None
    if m in declared:
        return None
    try:
        canonical = kimi_sdk_config.canonical_model_key(m, declared)
    except Exception:
        canonical = m
    if canonical in declared:
        return None
    import socket
    host = (socket.gethostname() or "目标机").strip() or "目标机"
    return JSONResponse(
        status_code=400,
        content=envelope(
            {"status": "model_not_on_host", "model": m, "host": host},
            code=40012,
            msg=f"目标机 {host} 未配置模型 {m}，请在模型选择器切换或同步配置"))

async def _model_gate(model: str):
    """池校验（pool-ledger v1.6.0 三态）：显式 model 被策略拒绝 → 400
    透传 app（msg 含 MODEL_DENIED / MODEL_NOT_ALLOWED）；空 model 不干预
    （走默认链）；OPEN 放行（显式 Deny 仍拒）。native 代理与 SDK 两路径
    共用——交互聊天 app→桥直连，桥是唯一执行前校验点（服务端仍是派单链
    权威，桥管交互链）。"""
    from . import model_pool_cache
    allowed, msg = await asyncio.to_thread(
        model_pool_cache.check_model_allowed, model)
    if not allowed:
        return JSONResponse(
            status_code=400,
            content=envelope({"status": "error"}, code=40001, msg=msg))
    return None

def _backfill_sdk_meta_cwd(session_id: str, meta: dict) -> None:
    """旧 SDK 会话 cwd 为空时，用可验证的上下文补全；无法确认就不猜。"""
    if meta.get("cwd") or meta.get("worktree_path"):
        return
    try:
        from . import jsonl_store, kimi_sdk_backend
        session_dir = None
        ctx = kimi_sdk_backend.find_sdk_context(session_id)
        if ctx is not None:
            session_dir = ctx.parent
        if session_dir is None:
            session_dir = kimi_sdk_backend.find_sdk_session_dir(session_id)
        if session_dir is None:
            return
        parent = session_dir.parent.name
        if len(parent) != 12:
            return
        # 仅接受可见上下文：明确候选必须通过父目录 hash 校验，
        # 目录父 hash 本身不能反解，故没有候选时保持空。
        # 读取旧 context 的显式 cwd 字段；只有父目录 hash 与字段一致才落盘。
        ctx = session_dir / "context.jsonl"
        if not ctx.is_file():
            return
        import json
        for line in ctx.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            candidate = record.get("cwd") if isinstance(record, dict) else ""
            if (isinstance(candidate, str) and candidate
                    and jsonl_store.workspace_id_of(candidate) == parent):
                session_meta.update(session_id, cwd=candidate)
                return
    except Exception:
        return


def _canon_sid(session_id: str) -> str:
    """kimi 裸 uuid → session_ 前缀正典 id（2026-11-28 孪生会话黑洞根治）。

    native 会话真身是 session_<uuid>；客户端某些路径用裸 uuid 访问时，
    桥会为裸 id 建独立 meta（列表出现"（未命名会话）"孪生），发送被
    _route_native_prompt 判成非 native → 落 SDK 空壳（200 但消息进黑洞，
    owner 实证）。凡裸 id 能匹配到 native 档案目录即归一到正典 id。

    收紧判据（2026-12-28）：旧 SDK 布局 sessions/<cwd 哈希>/<裸uuid>/
    context.jsonl 的目录名就是裸 uuid，且无 state.json——桥重启后注册表
    为空时，旧实现把它们当成 native 档案目录误归一成 session_<uuid>，
    孪生 meta 无 origin → 解析 kimi-native → 转发原生 404 → 桥 50202
    （25 个 bridge_owned 裸 id 会话实证）。现只在确凿原生证据（严格
    session_<uuid> 目录名 + 原生档案特征，或 meta/native 显式证实）下
    才归一；裸 id 的 session_meta 明确 bridge_owned 时直接原样返回。

    2026-12-28 双向归一（根治 40913）：session_<uuid> 孪生 meta（改名生成的
    孤儿，origin=""）不再原样返回——确凿桥属裸 <uuid> 在场时归一到裸 <uuid>
    并合并标题，杜绝带前缀 ID 落入 _SdkHandle.ensure archived 的 409 路径。
    """
    return resolve_sdk_twin_session_id(session_id)


def resolve_sdk_twin_session_id(session_id: str) -> str:
    """SDK 孪生 ID 归一（双向，2026-12-28 根治 40913 / 孪生列表）。

    旧 SDK 布局 sessions/<cwd 哈希>/<裸uuid>/context.jsonl 的会话可能同时存在
    两条 meta：裸 <uuid>（origin=bridge_owned，真身）与 session_<uuid>（改名时
    生成的孤儿孪生，origin=""）。带前缀 ID 发消息时 _canon_sid 原样返回 →
    resolve_driver_id 落 kimi-sdk-legacy 但 _SdkHandle.ensure 判 archived → 40913。

    归一规则（优先保证 SDK 归属唯一）：
    - 输入 session_<uuid>：自身 bridge_owned / 确凿原生（is_native_session_dir
      命中或 origin ∈ {bridge_native, native}）→ 原样；否则裸 <uuid> 桥属
      （origin=bridge_owned 或在册）→ 归一到裸 <uuid> 并合并改名标题。
    - 输入裸 <uuid>：沿用 v1.7.38 收紧判据（meta.origin=bridge_owned 或在册 →
      裸；仅严格原生证据归一到 session_<uuid>，不回退）。
    """
    from . import driver_router
    if driver_router.process_backend_name() != "kimi":
        return session_id
    if session_id.startswith(("session_", "ses_")):
        prefix = "session_" if session_id.startswith("session_") else "ses_"
        uuid_part = session_id[len(prefix):]
        pm = session_meta.get(session_id)
        # 真身就是带前缀的 bridge_owned → 不改写
        if pm.get("origin") == "bridge_owned":
            return session_id
        # 确凿原生会话 → 绝不归一到裸 ID（真身独立）
        if pm.get("origin") in ("bridge_native", "native"):
            return session_id
        from . import wire_canonical as _wc
        try:
            if _wc.is_native_session_dir(session_id) is not None:
                return session_id
        except Exception:
            pass
        # 否则看裸 <uuid> 是否桥属 → 归一 + 合并标题
        bare_meta = session_meta.get(uuid_part)
        if bare_meta.get("origin") == "bridge_owned":
            _merge_twin_title(session_id, uuid_part, bare_meta)
            return uuid_part
        try:
            if uuid_part in getattr(backend.registry(), "sessions", {}):
                _merge_twin_title(session_id, uuid_part, bare_meta)
                return uuid_part
        except Exception:
            pass
        return session_id
    # 裸 uuid：沿用 v1.7.38 收紧判据
    meta = session_meta.get(session_id)
    if meta.get("origin") == "bridge_owned":
        _backfill_sdk_meta_cwd(session_id, meta)
        return session_id
    try:
        if session_id in getattr(backend.registry(), "sessions", {}):
            return session_id
    except Exception:
        pass
    from . import wire_canonical as _wc
    cand = "session_" + session_id
    try:
        if _wc.is_native_session_dir(cand) is not None:
            return cand
    except Exception:
        pass
    return session_id


def _merge_twin_title(prefixed_id: str, bare_id: str, bare_meta: dict) -> None:
    """session_<uuid> 改名/标题合并不丢失：把带前缀孪生 meta 的 title+pin 写回裸 ID。

    仅当带前缀 title 非空且（title_pinned=True 或裸 ID 无标题/占位标题）时写回；
    幂等——两侧 title 与 pin 一致时不重复写文件。
    """
    pm = session_meta.get(prefixed_id)
    title = str(pm.get("title") or "").strip()
    if not title:
        return
    pinned = bool(pm.get("title_pinned"))
    bare_title = str(bare_meta.get("title") or "").strip()
    bare_pinned = bool(bare_meta.get("title_pinned"))
    if bare_title == title and bare_pinned == pinned:
        return
    can_merge = pinned or not bare_title or bare_title == "（未命名会话）"
    if not can_merge:
        return
    try:
        session_meta.update(bare_id, title=title, title_pinned=pinned)
    except Exception:
        logging.getLogger("uvicorn").debug(
            "merge twin title failed %s -> %s", prefixed_id, bare_id, exc_info=True)




# ---------- 搜索（kimi 原生 /search 的 bridge 实现：标题 + 转录内容子串匹配） ----------

def _snippet(text: str, query: str, radius: int = 60) -> str:
    i = text.lower().find(query.lower())
    if i < 0:
        return ""
    start = max(0, i - radius)
    end = min(len(text), i + len(query) + radius)
    return ("…" if start > 0 else "") + text[start:end].replace("\n", " ") + ("…" if end < len(text) else "")


def _search_claude(query: str, page_size: int, scope: str = "all") -> list[dict]:
    q = query.lower()
    out: list[dict] = []
    seen: set[str] = set()

    def emit(s: dict, snippet: str):
        if s["id"] in seen or len(out) >= page_size:
            return
        seen.add(s["id"])
        meta = session_meta.get(s["id"])
        out.append({
            "session_id": s["id"],
            "session_title": meta["title"] or s["title"] or s["last_prompt"][:50] or "（未命名会话）",
            "workspace_id": s["workspace_id"],
            "snippet": snippet,
            "updated_at": s["updated_at"],
        })

    sessions = jsonl_store.list_sessions()  # 扫描缓存加持，未变更文件零开销
    if scope == "title":
        # 仅标题模式：只匹配展示标题（与 emit 的 session_title 同一字符串），跳过内容扫描
        for s in sessions:
            title = (session_meta.get(s["id"])["title"] or s["title"]
                     or s["last_prompt"][:50] or "（未命名会话）")
            if q in title.lower():
                emit(s, _snippet(title, query))
        return out
    # 1) 标题/last_prompt 命中优先
    for s in sessions:
        text = " ".join([s["title"], s["last_prompt"]])
        sn = _snippet(text, query)
        if sn:
            emit(s, sn)
    # 2) 内容搜索：按最新在前逐文件扫原始行（JSON 转义不影响中文子串匹配），
    #    每条会话取首个命中，凑满 page_size 即止
    for s in sessions:
        if len(out) >= page_size or s["id"] in seen:
            continue
        path = jsonl_store.find_session_file(s["id"])
        if not path:
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if q not in line.lower():
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = d.get("message") or {}
                    parts = [b.get("text", "") for b in (msg.get("content") or [])
                             if isinstance(b, dict) and b.get("type") == "text"]
                    text = "\n".join(p for p in parts if p)
                    sn = _snippet(text, query)
                    if sn:
                        emit(s, sn)
                    break  # 每条会话一个命中即可
        except OSError:
            continue
    return out


async def _search_codex(query: str, page_size: int, scope: str = "all") -> list[dict]:
    """codex 侧无本地转录可 grep：先标题/preview 匹配；scope!=title 且命中不足再对候选读消息补内容匹配。"""
    res = await backend.list_sessions(page_size=200)
    q = query.lower()
    out = []
    candidates = []
    for t in res:
        text = " ".join([t.get("title") or "", t.get("last_prompt") or ""])
        sn = _snippet(text, query)
        if sn:
            out.append({
                "session_id": t["id"],
                "session_title": t.get("title") or t.get("last_prompt", "")[:50] or "（未命名会话）",
                "workspace_id": t.get("workspace_id", ""),
                "snippet": sn,
                "updated_at": t.get("updated_at", ""),
            })
        elif scope != "title":
            candidates.append(t)
        if len(out) >= page_size:
            break
    if scope != "title":
        for t in candidates:
            if len(out) >= page_size:
                break
            try:
                page = await backend.read_messages(t["id"], page_size=50)
                for m in page[0]:
                    sn = _snippet(m.get("text", ""), query)
                    if sn:
                        out.append({
                            "session_id": t["id"],
                            "session_title": t.get("title") or "（未命名会话）",
                            "workspace_id": t.get("workspace_id", ""),
                            "snippet": sn,
                            "updated_at": t.get("updated_at", ""),
                        })
                        break
            except Exception:
                continue
    return out[:page_size]


def _search_kimi(query: str, page_size: int, scope: str = "all") -> list[dict]:
    """FIX-20261121-6：kimi 会话搜索——标题（session_meta）+ 桥存消息档内容。

    此前 kimi 落入 _search_claude 扫 claude jsonl，kimi 会话（ACP 自存、
    桥侧只有 session_meta + BRIDGE_DIR/messages 消息档）永远搜不到。"""
    from .config import BRIDGE_DIR
    q = query.lower()
    out: list[dict] = []
    seen: set[str] = set()
    metas = [m for m in session_meta.list_all() if not m["deleted"]]

    def emit(m: dict, snippet: str):
        if m["session_id"] in seen or len(out) >= page_size:
            return
        seen.add(m["session_id"])
        out.append({
            "session_id": m["session_id"],
            "session_title": m["title"] or "（未命名会话）",
            "workspace_id": ("__agent_dispatch__" if m["owner_agent_id"]
                             else m["workspace_id"] or ""),
            "snippet": snippet,
            "updated_at": datetime.fromtimestamp(
                m["_mtime"] or m["created_at"] or time.time(),
                timezone.utc).isoformat(),
        })

    # 1) 标题命中优先
    for m in metas:
        if sn := _snippet(m["title"] or "", query):
            emit(m, sn)
    # 2) 内容搜索：BRIDGE_DIR/messages/{sid}.jsonl 逐行扫（桥存消息档）
    if scope != "title" and len(out) < page_size:
        msg_dir = BRIDGE_DIR / "messages"
        for m in metas:
            if len(out) >= page_size or m["session_id"] in seen:
                continue
            path = msg_dir / f"{m['session_id']}.jsonl"
            try:
                with path.open("r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if q not in line.lower():
                            continue
                        try:
                            d = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        text = "\n".join(
                            b.get("text", "") for b in (d.get("content") or [])
                            if isinstance(b, dict) and b.get("type") == "text")
                        if sn := _snippet(text, query):
                            emit(m, sn)
                        break
            except OSError:
                continue
    return out[:page_size]


@router.post("/search")
async def search(body: dict):
    """kimi 原生 /search 的 bridge 版：标题 + 内容子串搜索（app 依赖此端点跨主机搜索）。
    scope="title" 仅搜标题（跳过内容扫描，官方 kimi 服务端不识别该字段时由 app 端过滤）。"""
    query = (body.get("query") or "").strip()
    page_size = min(int(body.get("page_size") or 20), 50)
    scope = (body.get("scope") or "all").lower()
    if not query:
        return envelope({"items": []})
    if backend.is_codex():
        items = await _search_codex(query, page_size, scope)
    elif backend.is_kimi():
        items = await asyncio.to_thread(_search_kimi, query, page_size, scope)
    else:
        items = await asyncio.to_thread(_search_claude, query, page_size, scope)
    return envelope({"items": items, "total": len(items)})


# ---------- kimi 同店双视图：native 存量进列表（origin=native/bridge） ----------

def _origin_of(m: dict, sid: str) -> str:
    """对外会话来源归一：
    - bridge_owned（SDK 自建）→ "bridge"；
    - bridge_native（桥经原生服务创建）与存量 native → "native"（避免客户端
      把 bridge_native 当未知枚举，同时确保路由一律走原生代理，绝不进 SDK）。"""
    if m.get("origin") == "bridge_owned":
        return "bridge"
    if m.get("origin") == "bridge_native":
        return "native"
    if m.get("origin"):
        return m["origin"]
    if (m.get("kimi_adapter") or "").startswith("kimi-agent-sdk"):
        return "bridge"
    # 存量未打标的桥自建会话：注册表在场即桥属（title-pin 断言 500 根治——
    # beelink/mac 新建 SDK 会话 origin 空被兜底误判 native 实证）
    try:
        if sid in getattr(backend.registry(), "sessions", {}):
            return "bridge"
    except Exception:
        pass
    return "native"


def _last_run_fields(m: dict) -> dict:
    """会话级运行方式（session_meta 真源）随列表/详情下发。

    model 优先级（FIX-MODEL-ECHO 2026-12-07）：显式选择（meta.model，
    用户经 profile 端点设置）> 最近受理记录（last_model）。旧实现只报
    last_model——用户手改模型后、新模型尚未随 prompt 实际受理前，API
    仍回旧运行值，客户端重进会话显示"改不了"（owner 实证：手选
    auto:kimi，重进显示 k3——k3 是此前一条显式带 k3 的测试 prompt
    记下的受理值）。last_model 保留"实际生效记录"语义不动。
    permission_mode 同理取显式设置优先。空串=未知——native 存量会话
    从未经桥受理 prompt 且未显式设置时保持空，不做臆测回填。"""
    return {"permission_mode": (m.get("permission_mode") if m.get(
                "permission_mode_set") else "") or
            (m.get("last_permission_mode") or ""),
            "model": m.get("model") or (m.get("last_model") or "")}


def _dedup_sdk_twin_items(items: list[dict]) -> list[dict]:
    """SDK 孪生 ID 列表去重（2026-12-28）：同店裸 <uuid>（origin=bridge_owned）
    与非原生的 session_<uuid> 只保留裸 <uuid>，合并 title 与更晚 updated_at。

    真原生 session_<uuid>（is_native_session_dir 命中）绝不合并——那是独立的
    原生真身。deleted/archived 过滤由调用方在合并前完成，此处只去重不改变
    _filter 语义。"""
    from . import wire_canonical as _wc
    by_id = {it["id"]: it for it in items}
    drop: set[str] = set()
    for it in items:
        pref = it["id"]
        if not (pref.startswith("session_") or pref.startswith("ses_")):
            continue
        uuid_part = (pref[len("session_"):] if pref.startswith("session_")
                     else pref[len("ses_"):])
        bare = by_id.get(uuid_part)
        if bare is None or bare.get("origin") != "bridge":
            continue
        try:
            if _wc.is_native_session_dir(pref) is not None:
                continue  # 真原生会话：保持独立，不归一
        except Exception:
            continue
        # 孪生：合并 title（若带前缀更具体）与更晚 updated_at 到裸条目
        ptitle = str(it.get("title") or "")
        btitle = str(bare.get("title") or "")
        if ptitle and ptitle != "（未命名会话）" and (
                not btitle or btitle == "（未命名会话）"):
            bare["title"] = ptitle
        elif ptitle and not btitle:
            bare["title"] = ptitle
        try:
            from datetime import datetime as _dt
            p_ts = _dt.fromisoformat(it["updated_at"]).timestamp()
            b_ts = _dt.fromisoformat(bare["updated_at"]).timestamp()
            if p_ts > b_ts:
                bare["updated_at"] = it["updated_at"]
        except Exception:
            pass
        drop.add(pref)
    if not drop:
        return items
    return [x for x in items if x["id"] not in drop]


@router.get("/sessions")
async def list_sessions(
    page_size: int = Query(50),
    include_archive: bool = Query(False),
    exclude_empty: bool = Query(False),
    archived_only: bool = Query(False),
    deleted_only: bool = Query(False),
):
    def _filter(archived: bool, deleted: bool) -> bool:
        """会话是否应出现在当前查询结果里：
        deleted_only → 只回 deleted；archived_only → archived 且未 deleted；
        主列表 → 排除 archived 与 deleted（include_archive=true 时可带 archived）"""
        if deleted_only:
            return deleted
        if deleted:
            return False
        if archived_only:
            return archived
        return include_archive or not archived

    if backend.is_kimi():
        # kimi ACP 会话只存在于 session_meta + 内存 registry（不落 claude jsonl），
        # 列表全量走 meta（修复：此前落入 claude jsonl 扫描分支，返回的是 9100 的会话表）
        from . import wire_canonical as _wc
        items = []
        reg = _registry()
        # NATIVE-BUSY 2026-11-27：native 会话忙闲/待交互由原生服务持有，
        # 桥 registry 只看得见桥发起的 turn——批量合并原生状态表，修复
        # 双端 app 列表"运行中"标识缺失（一直显示空闲）。失败回空表不拖垮列表。
        from . import kimi_native_proxy as _knp
        try:
            native_states = await asyncio.to_thread(_knp.list_session_states)
        except Exception:
            native_states = {}

        def _native_busy(sid: str) -> bool:
            act = (native_states.get(sid) or {}).get("activity") or ""
            return bool(act) and act != "idle"

        def _merged_pending(sid: str) -> str:
            p = reg.pending_interaction(sid)
            if p != "none":
                return p
            np_ = (native_states.get(sid) or {}).get("pending_interaction") or "none"
            return np_ if np_ in ("approval", "question") else "none"

        def _outcome_of(sid: str) -> str:
            return (native_states.get(sid) or {}).get("last_turn_outcome") or ""

        native_by_id = {n["id"]: n for n in kimi_native_listing.scan()}
        for m in session_meta.list_all():
            if not _filter(m["archived"], m["deleted"]):
                continue
            sid = m["session_id"]
            origin = _origin_of(m, sid)
            if origin == "native" and sid in getattr(reg, "sessions", {}):
                origin = "bridge"
            title = m["title"]
            if not title and not m["title_pinned"]:
                # 标题首锁（2026-11-27）：meta 无标题的 native 会话回落
                # native 当前值并播种——覆盖"先建 meta（空标题）后进列表"
                # 的窗口，与 native 分支播种同口径。
                n = native_by_id.get(sid)
                if n and n["title"]:
                    title = session_meta.seed_native_title(
                        sid, n["title"])["title"]
            last_prompt = ""
            if origin == "native":
                last_prompt = (native_by_id.get(sid) or {}).get("last_prompt") or ""
            items.append(
                {
                    "id": sid,
                    "title": title or "（未命名会话）",
                    "last_prompt": last_prompt,
                    "updated_at": datetime.fromtimestamp(
                        m["_mtime"] or m["created_at"] or time.time(), timezone.utc
                    ).isoformat(),
                    "busy": reg.busy(sid) or _native_busy(sid),
                    "workspace_id": (
                        "__agent_dispatch__" if m["owner_agent_id"]
                        else m["workspace_id"] or ""
                    ),
                    "dispatch_id": m["dispatch_id"],
                    "pending_interaction": _merged_pending(sid),
                    "last_turn_outcome": _outcome_of(sid) if origin == "native" else "",
                    "origin": origin,
                    **_last_run_fields(m),
                }
            )
        items = _dedup_sdk_twin_items(items)
        # 同店双视图（2026-11-24）：SDK 会话与 native 同落 ~/.kimi-code，
        # native 存量不在 bridge_meta——扫 ~/.kimi-code 档案求并集。
        # 同 ID 去重 meta 优先（信息更全：workspace_id/dispatch/title 覆盖）；
        # meta 未打标 origin 且已注册 SDK 会话 → bridge（native 列表整店
        # 端出时同 ID 双出现，靠 origin 供 app 合并）。
        # HOTFIX 2026-11-25：meta 档 updated_at 也会过期——会话被 native
        # 进程（:58627）续跑时桥看不见，meta._mtime 冻结在注册时刻，
        # 活跃对话沉底（主控对话实证）。meta 命中 native 档案时取时间较大者。
        for it in items:
            n = native_by_id.get(it["id"])
            if n and n["updated_at"]:
                from datetime import datetime as _dt
                cur = _dt.fromisoformat(it["updated_at"]).timestamp()
                if n["updated_at"] > cur:
                    it["updated_at"] = _dt.fromtimestamp(
                        n["updated_at"], timezone.utc).isoformat()
        seen_ids = {i["id"] for i in items}
        for n in native_by_id.values():
            if n["id"] in seen_ids:
                continue
            # 目录扫描并集里若出现与已保留桥属裸 ID 对应的非原生 session_/ses_
            # 壳记录，且确凿原生证据缺失，直接跳过——不得把它重新 append 回来
            # 造成孪生双条（2026-12-28 加固：meta 去重后 native 并集复燃根因）。
            nid = n["id"]
            if nid.startswith(("session_", "ses_")):
                uuid_part = (nid[len("session_"):] if nid.startswith("session_")
                             else nid[len("ses_"):])
                bare_item = next((it for it in items if it["id"] == uuid_part), None)
                if bare_item is not None and bare_item.get("origin") == "bridge":
                    try:
                        strict_native = _wc.is_native_session_dir(nid) is not None
                    except Exception:
                        strict_native = False
                    if not strict_native:
                        continue  # 桥属裸 ID 已存在且非确凿原生 → 跳过壳
            # 标题首锁（2026-11-27）：native 首次进列表时把当时的 native
            # 标题播种进 meta；此后列表以 meta 为准——kimi CLI 周期性重写
            # native 标题（state.json custom_title），桥不跟随。meta 无标题
            # 时（空标题未播种成功/解锁后）才回落 native 当前值。
            meta = session_meta.seed_native_title(nid, n["title"])
            origin = _origin_of(meta, nid)
            if origin == "native" and nid in getattr(reg, "sessions", {}):
                origin = "bridge"
            # 软删除/归档必须与 meta 分支同口径过滤（2026-12-28 会话漂移事故）：
            # 此前只判 archived，`:delete` 只落 meta.deleted，已删会话仍整店端出
            # ——手机端把已删会话当有效会话继续发消息，表现为"会话漂移"。
            if not _filter(n["archived"], meta["deleted"]):
                continue
            items.append({
                "id": nid,
                "title": meta["title"] or n["title"] or "（未命名会话）",
                "last_prompt": n["last_prompt"],
                "updated_at": datetime.fromtimestamp(
                    n["updated_at"] or time.time(), timezone.utc).isoformat(),
                "busy": reg.busy(nid) or _native_busy(nid),
                # meta 是归属真相（桥建会话带 workspace_id，调度会话带
                # owner_agent_id）；native 存量无 meta 时才为空
                "workspace_id": ("__agent_dispatch__" if meta["owner_agent_id"]
                                 else meta["workspace_id"] or ""),
                "dispatch_id": meta["dispatch_id"],
                "pending_interaction": _merged_pending(nid),
                "last_turn_outcome": _outcome_of(nid),
                "origin": origin,
                **_last_run_fields(meta),
            })
        # 最终孪生去重：native 并集可能把被 meta 去重 drop 掉的 session_ 壳带回来
        # （2026-12-28 加固），sort 前再跑一次保证最终列表唯一（确凿原生除外）。
        items = _dedup_sdk_twin_items(items)
        items.sort(key=lambda x: x["updated_at"], reverse=True)
        from . import driver_router
        for item in items:
            item["driver"] = driver_router.resolve_driver_id(item["id"])
        return envelope({"items": items[:page_size], "total": len(items)})
    if backend.is_codex():
        items = await backend.list_sessions(
            page_size, include_archive, archived_only, deleted_only)
        # codex_backend 按 meta 构造列表但不带运行方式字段——与详情端点同口径补齐
        from . import driver_router
        for it in items:
            it.update(_last_run_fields(session_meta.get(it["id"])))
            it["driver"] = driver_router.resolve_driver_id(it["id"])
        return envelope({"items": items, "total": len(items)})
    if backend.is_kimi():
        # kimi（ACP 子进程会话）无 jsonl：从桥侧 session_meta 全量列。
        # 热修 2026-11-16：此前落入下方 claude jsonl 分支，错返回 claude 会话表
        # （两桥列表逐条相同已证实），kimi 派工会话永不出现、无法归调度区。
        # FIX-6 将带测试的完整版合入，本分支行为以彼为准。
        items = []
        for f in session_meta.SESSIONS_META_DIR.glob("*.json"):
            m = session_meta.get(f.stem)
            if not m or not _filter(m["archived"], m["deleted"]):
                continue
            try:
                mtime = f.stat().st_mtime
            except OSError:
                mtime = m.get("created_at") or 0
            items.append({
                "id": f.stem,
                "title": m.get("title") or "（未命名会话）",
                "last_prompt": "",
                "updated_at": datetime.fromtimestamp(
                    mtime, timezone.utc).isoformat(),
                "busy": _registry().busy(f.stem),
                "workspace_id": ("__agent_dispatch__" if m.get("owner_agent_id")
                                 else (m.get("workspace_id") or "")),
                "dispatch_id": m.get("dispatch_id") or "",
                "pending_interaction": _registry().pending_interaction(f.stem),
                **_last_run_fields(m),
            })
        items.sort(key=lambda x: x["updated_at"], reverse=True)
        from . import driver_router
        for item in items:
            item["driver"] = driver_router.resolve_driver_id(item["id"])
        return envelope({"items": items[:page_size], "total": len(items)})
    items = []
    meta_by_id = {}
    for s in jsonl_store.list_sessions():
        meta = session_meta.get(s["id"])
        if meta["deleted"] and _jsonl_active_after_delete(s, meta):
            # 软删除后 jsonl 仍有新活动（如 claude CLI 里继续活跃）→ 自动恢复，
            # 避免"主列表过滤 deleted → app 里彻底消失"的幽灵丢失（事故 2026-11-12）
            meta = session_meta.update(s["id"], deleted=False, deleted_at=0.0)
            logging.getLogger("uvicorn").warning(
                "auto-restore deleted session %s (jsonl mtime > deleted_at)", s["id"])
        if not _filter(meta["archived"], meta["deleted"]):
            continue
        meta_by_id[s["id"]] = meta
        items.append(
            {
                "id": s["id"],
                "title": meta["title"] or s["title"],
                "last_prompt": s["last_prompt"],
                "updated_at": s["updated_at"],
                "busy": _registry().busy(s["id"]),
                "workspace_id": (
                    "__agent_dispatch__" if meta["owner_agent_id"] else s["workspace_id"]
                ),
                "dispatch_id": meta["dispatch_id"],
                "pending_interaction": _registry().pending_interaction(s["id"]),
                "origin": _origin_of(meta, s["id"]),
                **_last_run_fields(meta),
            }
        )
    # bridge 侧新建但尚无 jsonl 的会话（M2 才有内容）；按当前查询模式同样过滤 archived/deleted
    known = {s["id"] for s in items}
    for f in session_meta.SESSIONS_META_DIR.glob("*.json"):
        sid = f.stem
        if sid in known:
            continue
        m = session_meta.get(sid)
        if not _filter(m["archived"], m["deleted"]):
            continue
        meta_by_id[sid] = m
        items.append(
            {
                "id": sid,
                "title": m["title"],
                "last_prompt": "",
                "updated_at": datetime.fromtimestamp(
                    m["created_at"] or time.time(), timezone.utc
                ).isoformat(),
                "busy": False,
                "workspace_id": (
                    "__agent_dispatch__" if m["owner_agent_id"] else m["workspace_id"]
                ),
                "dispatch_id": m["dispatch_id"],
                "pending_interaction": _registry().pending_interaction(sid),
                "origin": _origin_of(m, sid),
                **_last_run_fields(m),
            }
        )
    from . import driver_router
    for item in items:
        item["driver"] = driver_router.resolve_driver_id(
            item["id"], meta=meta_by_id.get(item["id"]))
    items = items[:page_size]
    return envelope({"items": items, "total": len(items)})


def _adopt_native_created(native: dict, *, cwd: str,
                          workspace_id: str, dispatch_id: str,
                          owner_agent_id: str, title: str,
                          permission_mode: str, model: str = "",
                          plan_mode: bool = False) -> dict:
    """原生建档确认后落桥 meta（origin=bridge_native），返回桥建会话响应。"""
    new_id = str(native["id"])
    native_ws = str(native.get("workspace_id") or "")
    native_root = str(native.get("workspace_root") or native.get("cwd") or cwd)
    effective_title = (native.get("title") or title or "")
    eff_mode = permission_mode or "manual"
    from . import driver_router

    session_meta.update(
        new_id,
        workspace_id=workspace_id,
        cwd=native_root,
        created_at=time.time(),
        backend="kimi",
        origin="bridge_native",
        native_id=new_id,
        native_workspace_id=native_ws,
        dispatch_id=dispatch_id,
        owner_agent_id=owner_agent_id,
        title=effective_title,
        permission_mode=eff_mode,
        model=model or "",
        plan_mode=bool(plan_mode),
    )
    try:
        driver_router.bind_new_session_driver(new_id, driver_router.KIMI_NATIVE)
    except Exception:
        logging.getLogger("uvicorn").warning(
            "driver bind failed for %s; meta inference will retry", new_id)
    return envelope({
        "id": new_id,
        "title": effective_title,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "workspace_id": workspace_id,
        "origin": "native",
        "native_workspace_id": native_ws,
    })


def _reconcile_native_create(kimi_native_proxy, *, cwd: str, title: str,
                             started_at: float) -> dict | None:
    """5xx/超时后核对原生是否已建档：命中同 cwd 且 created_at >= started_at-5s
    的会话则采用之；明确查无 → None（可安全回落 SDK）；查询失败抛异常（不可回落）。
    """
    candidates = kimi_native_proxy.list_sessions(
        workspace_root=cwd, page_size=50)
    cutoff = started_at - 5.0
    matched: list[tuple[float, dict]] = []
    for it in candidates:
        if not str(it.get("id") or "").startswith("session_"):
            continue
        created = kimi_native_proxy._parse_iso_ts(it.get("created_at"))
        if created is not None and created < cutoff:
            continue
        matched.append((created or 0.0, it))
    if not matched:
        return None
    matched.sort(key=lambda x: x[0], reverse=True)
    return matched[0][1]


async def _try_create_native_kimi_session(
        body: dict, *, cwd: str, workspace_id: str, dispatch_id: str,
        owner_agent_id: str, title: str, permission_mode: str):
    """用户手动新建 kimi 会话优先走原生服务（NATIVE-FIRST-CREATE）。

    返回 (response, fallback_sdk)：
    - (envelope, False)：已采用原生会话 ID（含 5xx/超时对账命中已建档）；
    - (None, True)：仅连接未建立（请求未发出）→ 安全回落 SDK；
    - (JSONResponse/envelope error, False)：4xx 参数错误 / 5xx / 超时未确认，拒绝双 ID。
    """
    from . import kimi_native_proxy, model_pool_cache, runtime_config
    if not runtime_config.kimi_native_first_create():
        return None, True
    if not cwd:
        # 原生要求 workspace_root 非空；桥未给 cwd 时无工作目录可归属，保持 SDK 原路径
        return None, True
    # 与 _model_gate 同口径的池校验前置（原生 40113 模型未解析不能误当 4xx 拒绝透传）
    req_model = (body.get("model") or "").strip()
    if not req_model:
        req_model = ((body.get("metadata") or {}).get("model") or "").strip()
    if req_model:
        allowed, msg = await asyncio.to_thread(
            model_pool_cache.check_model_allowed, req_model)
        if not allowed:
            return JSONResponse(
                status_code=400,
                content=envelope({"status": "error"}, code=40001, msg=msg)), False
    missing = await _native_model_availability_gate(req_model)
    if missing is not None:
        return missing, False
    plan_mode = body.get("plan_mode")
    if plan_mode is None and "plan_mode" in (body.get("metadata") or {}):
        plan_mode = bool(body["metadata"]["plan_mode"])
    started_at = time.time()
    try:
        native = await asyncio.to_thread(
            kimi_native_proxy.create_session,
            workspace_root=cwd,
            title=title or None,
            model=req_model or None,
            permission_mode=permission_mode or None,
            plan_mode=plan_mode,
        )
    except kimi_native_proxy.NativeProxyError as e:
        log = logging.getLogger("uvicorn")
        # 1) 连接未建立（请求未发出）→ 安全回落 SDK
        if e.status is None and not getattr(e, "request_sent", True):
            log.info("native create unreachable before send for %s: %s; "
                     "fallback to SDK", cwd, e.detail)
            return None, True
        # 2) 原生 4xx 参数校验拒绝（未建档）→ 明确错误透传，不回落 SDK
        parsed = getattr(e, "parsed", None) or {}
        native_code = parsed.get("code")
        if isinstance(e.status, int) and 400 <= e.status < 500:
            log.warning("native create rejected %s for %s: %s",
                        e.status, cwd, e.detail)
            return JSONResponse(
                status_code=e.status,
                content=envelope(
                    {"status": "native_rejected", "native_status": e.status},
                    code=(native_code if isinstance(native_code, int) and native_code
                          else 40001),
                    msg=f"原生服务拒绝创建会话：{parsed.get('msg') or e.detail}")), False
        # 3) 5xx / 网关超时 / 读取超时 / 请求已发出后断连：原生可能已建档。
        #    先对账：查到已建档直接采用该原生 ID；查不到或对账失败均返回
        #    503/502，绝不回落 SDK（请求在途/原生最终落盘会造成双 ID）。
        try:
            existing = await asyncio.to_thread(
                _reconcile_native_create, kimi_native_proxy,
                cwd=cwd, title=title, started_at=started_at)
        except Exception as re:
            log.warning("native create outcome unknown for %s (%s); "
                        "reconcile failed: %s — refuse SDK fallback",
                        cwd, e.detail, re)
            existing = None
        if existing is not None:
            log.info("native create reconciled existing session %s for %s",
                     existing.get("id"), cwd)
            return _adopt_native_created(
                existing, cwd=cwd, workspace_id=workspace_id,
                dispatch_id=dispatch_id, owner_agent_id=owner_agent_id,
                title=title, permission_mode=permission_mode,
                model=req_model, plan_mode=bool(plan_mode)), False
        if isinstance(e.status, int) and e.status >= 500:
            http_status = e.status
            code = 50201
            msg = f"原生 kimi 服务错误（{e.status}），未回落 SDK，避免双会话"
        elif e.status is None:
            http_status = 503
            code = 50302
            msg = "原生创建会话结果未确认，为避免双会话未回落 SDK，请稍后重试"
        else:
            http_status = 502
            code = native_code if isinstance(native_code, int) and native_code else 50202
            msg = f"原生服务拒绝创建会话：{parsed.get('msg') or e.detail}"
        return JSONResponse(
            status_code=http_status,
            content=envelope(
                {"status": "native_create_unconfirmed",
                 "native_status": e.status},
                code=code, msg=msg)), False
    return _adopt_native_created(
        native, cwd=cwd, workspace_id=workspace_id,
        dispatch_id=dispatch_id, owner_agent_id=owner_agent_id,
        title=title, permission_mode=permission_mode,
        model=req_model, plan_mode=bool(plan_mode)), False


@router.post("/sessions")
async def create_session(body: dict):
    from . import driver_router

    md = body.get("metadata") or {}
    cwd = md.get("cwd") or ""
    want_worktree = bool(md.get("worktree"))
    dispatch_id = md.get("dispatch_id") or ""
    if want_worktree and not cwd:
        return envelope({}, code=40001, msg="worktree 模式必须提供 cwd")
    requested_driver = str(body.get("driver") or "").strip()
    if requested_driver and requested_driver not in driver_router.KNOWN_DRIVER_IDS:
        # 规格书 §2.3：未在 DRIVERS 注册的显式 driver 返回 400 code=40001，
        # 不得静默回落进程默认 driver。
        return envelope({}, code=40001,
                        msg=f"driver not registered: {requested_driver}")
    create_driver_id = ""
    try:
        # 未显式选 driver 时也解析默认值；SDK/worktree 分支按实建路径
        # allow_native=False，避免原生兜底前误绑。
        create_driver_id = driver_router.default_create_driver_id(body)
        if not requested_driver and (dispatch_id or want_worktree):
            create_driver_id = driver_router.default_create_driver_id(
                body, allow_native=False)
    except ValueError as e:
        return envelope({}, code=40001, msg=str(e))
    if create_driver_id == driver_router.CODEX_APP_SERVER:
        if want_worktree:
            # codex 同样走 session_meta：先建 worktree，把 worktree 路径作为会话 cwd。
            # 注意 codex 后端自建 tid（id 不是请求方的），worktree meta 需从临时 sid 迁到 tid
            from . import worktree
            tmp_sid = str(uuid.uuid4())
            try:
                info = await asyncio.to_thread(worktree.create, tmp_sid, cwd)
            except worktree.WorktreeError as e:
                return envelope({}, code=40001, msg=str(e))
            res = await backend.create_session(
                info["path"] or cwd, body.get("workspace_id") or "")
            tid = res.get("id") or ""
            m = session_meta.get(tmp_sid)
            session_meta.update(
                tid, ws_id=m["ws_id"], worktree_path=m["worktree_path"],
                worktree_branch=m["worktree_branch"], worktree_base=m["worktree_base"],
                worktree_state=m["worktree_state"], host_id=m["host_id"],
                backend=os.environ.get("BRIDGE_BACKEND", "codex"),
                dispatch_id=(body.get("metadata") or {}).get("dispatch_id") or "",
                owner_agent_id=(body.get("metadata") or {}).get("owner_agent_id") or "",
                # 展示标题随建会话带入：派工会话以任务标题命名，避免首条
                # prompt 前缀（工作目录铁律）同质化无法辨认（2026-11-17）
                title=(body.get("metadata") or {}).get("title") or "",
                # 权限档必须随迁：claude 路径已带，此处缺失导致调度器放权
                # （auto）被重置 manual → 接工对话每步人工批准（2026-11-16 事故）
                permission_mode=(body.get("metadata") or {}).get("permission_mode")
                or "manual",
            )
            try:
                driver_router.bind_new_session_driver(tid, create_driver_id)
            except Exception:
                logging.getLogger("uvicorn").warning(
                    "driver bind failed for %s; meta inference will retry", tid)
            (session_meta.SESSIONS_META_DIR / f"{tmp_sid}.json").unlink(missing_ok=True)
            return envelope(res)
        # codex 非 worktree 建会话（返工续现场等 plain 路径）：元数据必须落库——
        # 否则 owner/dispatch 标记丢失，派工会话漏进普通区（2026-11-17 事故）
        res = await backend.create_session(cwd, body.get("workspace_id") or "")
        tid = (res or {}).get("id") or ""
        md = body.get("metadata") or {}
        if tid:
            session_meta.update(
                tid, cwd=cwd, created_at=time.time(),
                backend=os.environ.get("BRIDGE_BACKEND", "codex"),
                # 桥自建必须打标：origin 空会被 _origin_of 兜底判 native——
                # 发送被 title-pin 防御断言 500 拒（beelink 新会话实证，
                # mac 全靠 registry 兜底掩盖同款病灶）
                origin="bridge_owned",
                dispatch_id=md.get("dispatch_id") or "",
                owner_agent_id=md.get("owner_agent_id") or "",
                title=md.get("title") or "",
                permission_mode=md.get("permission_mode") or "manual",
            )
            try:
                driver_router.bind_new_session_driver(tid, create_driver_id)
            except Exception:
                logging.getLogger("uvicorn").warning(
                    "driver bind failed for %s; meta inference will retry", tid)
        return envelope(res)
    workspace_id = body.get("workspace_id") or (
        jsonl_store.workspace_id_of(cwd) if cwd else ""
    )
    # 实际创建路径与绑定 Driver 必须一致：显式 kimi-native 仅用于原生创建；
    # 派工(dispatch_id)/worktree 只能走 SDK → 明确拒绝，绝不冻结错绑。
    if (create_driver_id == driver_router.KIMI_NATIVE
            and (dispatch_id or want_worktree)):
        return envelope({}, code=40001,
                        msg="kimi-native 不支持派工(dispatch_id)/worktree 创建，"
                            "请改用 kimi-sdk-legacy")
    # NATIVE-FIRST-CREATE（方案 A，owner 2026-12-18）：仅用户手动新建
    # （无 dispatch_id 且非 worktree）优先走原生 :58627；派工 worker 与
    # worktree 会话保持 SDK 路径（看门狗 / turn_end_audit / worktree 生命周期）。
    if (create_driver_id in (driver_router.KIMI_NATIVE, driver_router.KIMI_SDK_LEGACY,
                             driver_router.KIMI_ACP_LEGACY)
            and not dispatch_id and not want_worktree
            and create_driver_id == driver_router.KIMI_NATIVE):
        native_resp, fallback_sdk = await _try_create_native_kimi_session(
            body, cwd=cwd, workspace_id=workspace_id, dispatch_id=dispatch_id,
            owner_agent_id=md.get("owner_agent_id") or "",
            title=md.get("title") or "",
            permission_mode=md.get("permission_mode") or "")
        if not fallback_sdk:
            return native_resp
        # 原生请求未发出才回落 SDK：此时会话归属是 SDK，不能绑 kimi-native。
        if create_driver_id == driver_router.KIMI_NATIVE:
            create_driver_id = driver_router.KIMI_SDK_LEGACY
    if not create_driver_id:
        # 走到 SDK/worktree 实建路径：按 SDK 归属解析，绝不用 allow_native
        # 的默认值把未走原生的会话绑成 kimi-native。
        try:
            create_driver_id = driver_router.default_create_driver_id(
                body, allow_native=False)
        except ValueError as e:
            return envelope({}, code=40001, msg=str(e))
    sid = str(uuid.uuid4())
    if want_worktree:
        from . import worktree
        try:
            await asyncio.to_thread(worktree.create, sid, cwd)
        except worktree.WorktreeError as e:
            # worktree.create 失败路径会在 meta 留 failed 态记录；会话本身未建成，
            # 删掉 meta 防污染会话列表（审计现场在 ops.jsonl 里保留）
            (session_meta.SESSIONS_META_DIR / f"{sid}.json").unlink(missing_ok=True)
            return envelope({}, code=40001, msg=str(e))
    session_meta.update(
        sid, workspace_id=workspace_id, cwd=cwd, created_at=time.time(),
        backend=os.environ.get("BRIDGE_BACKEND", "claude"),
        # 桥自建打标（kimi/claude 落此分支）：漏标会被 _origin_of 兜底判
        # native → 首发 prompt 被自动命名防御断言 500（beelink 实证；
        # 上一笔补丁误打在 codex 分支）
        origin="bridge_owned",
        dispatch_id=(body.get("metadata") or {}).get("dispatch_id") or "",
        owner_agent_id=(body.get("metadata") or {}).get("owner_agent_id") or "",
        title=(body.get("metadata") or {}).get("title") or "",
        # 创建时带入权限档：app 侧后续任何发消息都沿用此档，
        # 防止调度器放权会话被 app 的 manual 默认重建（每步确认事故）
        permission_mode=(body.get("metadata") or {}).get("permission_mode") or "manual",
    )
    try:
        driver_router.bind_new_session_driver(sid, create_driver_id)
    except Exception:
        logging.getLogger("uvicorn").warning(
            "driver bind failed for %s; meta inference will retry", sid)
    return envelope(
        {
            "id": sid,
            "title": (body.get("metadata") or {}).get("title") or "",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "workspace_id": workspace_id,
        }
    )


# ---------- E1 worktree ----------

@router.get("/sessions/{session_id}/worktree")
async def get_worktree(session_id: str, file: str = Query(""),
                       files_only: bool = Query(False)):
    """inspect + workspace diff：state/branch/base/文件级统计/untracked/冲突/patch。

    patch 超预算时 truncated=true 且 patch=null（不回半截 patch），用 file 参数逐文件取。
    files_only=true 只回 stat 不回 patch（省流量，手机端 L1 摘要用）。
    """
    from . import worktree
    try:
        d = await asyncio.to_thread(worktree.diff, session_id, file)
        if files_only:
            d["patch"] = None
        summary = {
            "changed_files": [{"path": f["path"], "add": f["add"], "del": f["del"]}
                              for f in d.get("files", [])],
            "total_add": sum(f["add"] or 0 for f in d.get("files", [])),
            "total_del": sum(f["del"] or 0 for f in d.get("files", [])),
            "untracked_count": len(d.get("untracked", [])),
        }
        d["summary"] = summary
        return envelope(d)
    except worktree.WorktreeError as e:
        return envelope({}, code=40404, msg=str(e))


@router.post("/sessions/{session_id}/worktree:close")
async def close_worktree(session_id: str, body: dict):
    """安全销毁：busy 拒；默认拒绝销毁仍有未交付内容（改动/untracked/未汇流提交）的工作区。

    push=true 先 push 再销毁；分支仅在已 push 后才删（分支是业务成果，不随销毁自动删）。
    """
    from . import worktree
    if _registry().busy(session_id):
        return envelope({}, code=40912, msg="会话忙碌中，停止任务后再销毁工作区")
    try:
        return envelope(await asyncio.to_thread(
            worktree.close, session_id,
            force=bool((body or {}).get("force", False)),
            do_push=bool((body or {}).get("push", False))))
    except worktree.WorktreeError as e:
        return envelope({}, code=40911, msg=str(e))


def _cached_context_usage(session_id: str) -> tuple[int, int]:
    """读取 WS 实时缓存的上下文用量（operation_manager / kimi_native_ws）。"""
    from . import kimi_native_ws, operation_manager
    candidates = []
    try:
        snap = operation_manager.op_manager.get_latest_session_snapshot(session_id)
        candidates.append(snap.get("usage"))
    except Exception:
        pass
    candidates.append(kimi_native_ws.get_cached_usage(session_id))
    for op in candidates:
        if not isinstance(op, dict):
            continue
        try:
            used = int(op.get("usedTokens") or 0)
            max_t = int(op.get("maxTokens") or 0)
        except (TypeError, ValueError):
            continue
        if used > 0:
            return used, max(0, max_t)
    return 0, 0


@router.get("/sessions/{session_id}")
async def get_session(session_id: str):
    # FIX-PROMPTS-QUEUE-CANON（2026-12-07）：归一裸 uuid → session_ 前缀，
    # 与 POST /prompts 同口径。裸 id 访问 native 会话时 registry 查无此键
    # + 原生状态表查不到 → busy 恒 false、active 恒 null（owner 实测裸 id
    # 详情 busy=false 而 prefixed busy=true），客户端/调度器据此误判空闲。
    session_id = _canon_sid(session_id)
    # backend 归属：claude/codex 共享 session meta 池，"会话存在"跨后端失真
    # （2026-11-17 路由漂移事故），调度器重派须以此字段校验归属
    meta = session_meta.get(session_id)
    meta_backend = meta.get("backend") or ""
    # 不回落进程身份：共享 meta 池下"查不到归属"必须如实报未知，
    # 否则 codex 桥会把无标记的 claude 会话说成自己的（2026-11-17 二次事故）
    owned = meta_backend
    from . import driver_router
    driver_id = _process_driver_id(session_id)
    if driver_id == driver_router.CODEX_APP_SERVER:
        try:
            tokens, limit = await backend.session_usage(session_id)
        except Exception:
            from . import codex_backend as _cb_usage
            tokens, limit = await _cb_usage.session_usage(session_id)
        # updated_at：codex rollout 转录档 mtime 折算（activity 真源）。2026-12-07
        # allocator-hang 根因：此前该分支不返回 updated_at，调度器 _session_activity_at
        # 只剩 worktree files mtime 兜底，读多写少任务被 attempt_silent 误杀。
        # 活性用 rollout 档文件 mtime（非 JSON 内时间戳字段）；找不到档 → None，
        # 异常吞掉不 500（updated_at 只是辅助信号，不得因它让 get_session 失败）。
        _rollout_path = None
        try:
            from . import codex_backend as _cb
            _rollout_path = _cb._find_rollout_path(session_id)
        except Exception:
            _rollout_path = None
        _upd = None
        if _rollout_path is not None:
            try:
                _upd = datetime.fromtimestamp(
                    _rollout_path.stat().st_mtime, timezone.utc).isoformat()
            except Exception:
                _upd = None
        from . import capabilities
        return envelope({"id": session_id, "backend": owned,
                         "driver": driver_id,
                         "capabilities": capabilities.capabilities_for(session_id)["capabilities"],
                         "busy": _registry().busy(session_id),
                         "updated_at": _upd,
                         "usage": {"context_tokens": tokens,
                                   "context_limit": limit},
                         **_last_run_fields(meta)})
    tokens, limit = jsonl_store.session_usage(session_id)
    if driver_id in (driver_router.KIMI_NATIVE, driver_router.KIMI_SDK_LEGACY,
                     driver_router.KIMI_ACP_LEGACY) and not tokens:
        # kimi SDK 会话不落 claude 转录——context_tokens 真源是 SDK
        # context.jsonl 的 _usage 簿记（X1 实证：曾恒 0 被误判零产出）
        from . import kimi_sdk_backend as _ksb
        sdk_tokens, sdk_limit = _ksb.sdk_context_usage(session_id)
        if sdk_tokens:
            tokens, limit = sdk_tokens, sdk_limit or limit
    if not tokens:
        try:
            drv = driver_router.get_driver_by_id(driver_id)
            d_tokens, d_limit = await asyncio.to_thread(
                drv.read_context_usage, session_id)
            if d_tokens and d_tokens > 0:
                tokens, limit = d_tokens, d_limit or limit
        except Exception:
            logging.getLogger("uvicorn").debug(
                "driver.read_context_usage failed for %s", session_id, exc_info=True)
    # busy：调度器监控/完成检测依赖此字段——曾缺失导致 session_info 永远
    # busy=False → 租约永不续期 + 完成翻转永不触发（2026-11-18 AUTO-1
    # lease_expired 异常根因）。claude 走统一注册表，与列表端点同源。
    # NATIVE-BUSY 2026-11-27：kimi native 会话忙闲以原生服务为准（同列表端点）。
    native_busy = False
    if driver_id == driver_router.KIMI_NATIVE:
        from . import kimi_native_proxy as _knp
        try:
            _st = (await asyncio.to_thread(_knp.list_session_states)).get(session_id) or {}
            _act = _st.get("activity") or ""
            native_busy = bool(_act) and _act != "idle"
        except Exception:
            native_busy = False
    from . import capabilities
    return envelope(
        {"id": session_id, "backend": owned,
         "driver": driver_id,
         "capabilities": capabilities.capabilities_for(session_id)["capabilities"],
         "busy": _registry().busy(session_id) or native_busy,
         "usage": {"context_tokens": tokens, "context_limit": limit},
         **_last_run_fields(meta)}
    )


def _subagent_wire_head(wire: Path, limit: int = 30) -> list[str]:
    """只读 wire 前 N 行做轻量探测，不把大文件读入内存。"""
    lines: list[str] = []
    try:
        with open(wire, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= limit:
                    break
                line = line.strip()
                if line:
                    lines.append(line)
    except OSError:
        pass
    return lines


def _subagent_wire_tail(wire: Path, budget: int = 65536) -> list[str]:
    """只读 wire 末尾片段判断终态，不把大文件读入内存。"""
    try:
        with open(wire, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - budget))
            raw = f.read().splitlines()
        return [ln.strip().decode("utf-8", "replace") for ln in raw if ln.strip()]
    except OSError:
        return []


def _extract_model_from_lines(lines: list[str]) -> str:
    """从 wire 头部行提取 model（完整标识原样透传，不剥前缀不写死映射）。"""
    for raw in lines:
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        m = d.get("model")
        if isinstance(m, str) and m.strip():
            return m.strip()
        for holder in (d.get("message"), d.get("event")):
            if not isinstance(holder, dict):
                continue
            m = holder.get("model")
            if isinstance(m, str) and m.strip():
                return m.strip()
            pl = holder.get("payload")
            if isinstance(pl, dict):
                m = pl.get("model")
                if isinstance(m, str) and m.strip():
                    return m.strip()
    return ""


def _subagent_prompt_from_line(obj: dict) -> str:
    """从 wire 头部行提取任务描述。"""
    for holder in (obj, obj.get("message"), obj.get("event")):
        if not isinstance(holder, dict):
            continue
        for key in ("user_input", "prompt", "input", "description"):
            v = holder.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, list):
                txt = "".join(str(b.get("text", "")) for b in v
                              if isinstance(b, dict) and b.get("text"))
                if txt.strip():
                    return txt.strip()
    return ""


def _subagent_status(meta: dict, wire: Path | None,
                     tracker_state: dict | None) -> str:
    """running / completed / failed：优先内存跟踪器，再 meta，再 wire 终态。"""
    if tracker_state:
        if tracker_state.get("started") and not tracker_state.get("finished"):
            return "running"
        if tracker_state.get("finished"):
            return "completed"
    st = str(meta.get("status") or meta.get("state") or "")
    if st in ("failed", "errored"):
        return "failed"
    if st in ("running", "active", "started"):
        return "running"
    if st in ("idle", "completed", "finished", "done"):
        return "completed"
    head = _subagent_wire_head(wire) if wire is not None and wire.is_file() else []
    tail = _subagent_wire_tail(wire) if wire is not None and wire.is_file() else []
    text = "\n".join(head + tail)
    if ('"isApiErrorMessage"' in text
            or '"status": "failed"' in text or '"status": "errored"' in text):
        return "failed"
    if any(k in text for k in ('"TurnEnd"', '"turn.ended"', '"task.terminated"',
                               '"finished": true')):
        return "completed"
    if wire is not None and wire.is_file():
        try:
            if time.time() - wire.stat().st_mtime < 300 and head:
                return "running"
        except OSError:
            pass
    return "completed"


def _subagent_description(meta: dict, wire: Path | None, agent_id: str) -> str:
    desc = str(meta.get("description") or meta.get("prompt") or "")
    if not desc and wire is not None and wire.is_file():
        for raw in _subagent_wire_head(wire):
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            desc = _subagent_prompt_from_line(obj)
            if desc:
                break
    return str(desc or "").strip()[:120]


def _resolve_kimi_subagent_model(
    meta: dict,
    wire: Path | None = None,
    session_id: str = "",
) -> tuple[str, str]:
    """统一子代理模型解析（REST/详情/WS 实时事件共用）。返回 (model, source)。

    优先级（取到非空字符串即返回，模型名原样透传，不剥离前缀/不做映射）：
    1. override：meta.launch_spec.effective_model → launch_spec.model_override
    2. meta：meta.model（顶层非空）
    3. wire：wire.jsonl 前若干行的 model 字段
    4. parent：子代理未指定模型时继承父会话模型
       （session_meta.model → last_model → 内存会话对象 _last_model/model）
    全空返回 ("", "")，不编造默认模型名。
    """
    def _nonempty(v) -> bool:
        return isinstance(v, str) and bool(v.strip())

    ls = meta.get("launch_spec")
    if isinstance(ls, dict):
        for key in ("effective_model", "model_override"):
            v = ls.get(key)
            if _nonempty(v):
                return v.strip(), "override"
    v = meta.get("model")
    if _nonempty(v):
        return v.strip(), "meta"
    if wire is not None:
        try:
            if wire.is_file():
                v = _extract_model_from_lines(_subagent_wire_head(wire))
                if _nonempty(v):
                    return v.strip(), "wire"
        except OSError:
            pass
    if session_id:
        try:
            pm = session_meta.get(session_id)
            if isinstance(pm, dict):
                v = pm.get("model") or pm.get("last_model")
                if _nonempty(v):
                    return v.strip(), "parent"
        except Exception:
            pass
        try:
            registry = backend.registry()
            sessions = getattr(registry, "sessions", {}) or {}
            sess = sessions.get(session_id)
            if sess is None:
                getter = getattr(registry, "get", None)
                if callable(getter):
                    sess = getter(session_id)
            for attr in ("_last_model", "model"):
                if sess is None:
                    break
                try:
                    v = getattr(sess, attr, "")
                except Exception:
                    continue
                if _nonempty(v):
                    return v.strip(), "parent"
        except Exception:
            pass
    return "", ""


def _scan_kimi_subagents(session_id: str) -> list[dict]:
    """扫当前会话目录 depth=1 的 subagents/ 与 agents/（排除 main），构建统一子代理列表。"""
    from . import kimi_sdk_backend as _ksb
    from . import native_subagents as _ns
    sdir = _ksb.find_sdk_session_dir(session_id)
    if sdir is None:
        return []
    state_agents: dict = {}
    try:
        state_path = sdir / "state.json"
        if state_path.is_file():
            sd = json.loads(state_path.read_text(encoding="utf-8",
                                                  errors="replace"))
            agents = sd.get("agents")
            if isinstance(agents, dict):
                state_agents = agents
    except (OSError, json.JSONDecodeError):
        pass
    tracker = None
    try:
        tracker = _ns.watcher._trackers.get(session_id)
    except Exception:
        pass
    out: list[dict] = []
    for sub_name in ("subagents", "agents"):
        base = sdir / sub_name
        if not base.is_dir():
            continue
        try:
            cands = [p for p in base.iterdir() if p.is_dir()]
        except OSError:
            continue
        for adir in cands:
            aid = adir.name
            if aid == "main" or not _ksb.is_valid_agent_id(aid):
                continue
            if _ksb._safe_subdir(base, aid) is None:
                continue
            meta: dict = {}
            mp = adir / "meta.json"
            if mp.is_file():
                try:
                    loaded = json.loads(mp.read_text(encoding="utf-8",
                                                      errors="replace"))
                    if isinstance(loaded, dict):
                        meta = loaded
                except (OSError, json.JSONDecodeError):
                    meta = {}
            state_m = state_agents.get(aid)
            if isinstance(state_m, dict):
                labels = (state_m.get("labels") if isinstance(
                    state_m.get("labels"), dict) else {})
                for key in ("model", "agentType", "subagent_type", "type",
                            "status", "state", "prompt", "description"):
                    v = state_m.get(key) or labels.get(key)
                    if v is not None and not meta.get(key):
                        meta[key] = v
            wire = adir / "wire.jsonl"
            head = _subagent_wire_head(wire) if wire.is_file() else []
            model, model_source = _resolve_kimi_subagent_model(
                meta, wire if wire.is_file() else None, session_id)
            sub_type = (str(meta.get("subagent_type")
                            or meta.get("agentType")
                            or meta.get("type") or "")
                        or _extract_subagent_type(head) or "subagent")
            desc = _subagent_description(meta, wire, aid)
            tracker_state = (tracker.states.get(aid)
                             if tracker is not None else None)
            status = _subagent_status(meta, wire if wire.is_file() else None,
                                      tracker_state)
            usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
            out.append({
                "agent_id": aid,
                "subagent_type": sub_type,
                "description": desc,
                "model": model,
                "model_source": model_source,
                "status": status,
                "usage": usage,
            })
    return out


def _extract_subagent_type(head: list[str]) -> str:
    for raw in head:
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        for holder in (d, d.get("message"), d.get("event")):
            if not isinstance(holder, dict):
                continue
            for key in ("subagent_type", "agentType", "type"):
                v = holder.get(key)
                if isinstance(v, str) and v.strip():
                    return v.strip()
    return ""


def _scan_claude_subagents(session_id: str) -> list[dict]:
    from . import claude_subagents as _csa
    sdir = _csa.find_session_dir(session_id)
    if sdir is None:
        return []
    sub_dir = sdir / "subagents"
    if not sub_dir.is_dir():
        return []
    out: list[dict] = []
    try:
        cands = [p for p in sub_dir.iterdir()
                 if p.is_file() and p.name.startswith("agent-")
                 and p.name.endswith(".jsonl")]
    except OSError:
        return []
    for f in cands:
        aid = f.name[len("agent-"):-len(".jsonl")]
        if not _csa.valid_agent_id(aid):
            continue
        meta = _csa._read_meta(sub_dir, aid)
        status = str(meta.get("status") or "")
        if status in ("failed", "errored"):
            status = "failed"
        elif status in ("running", "active"):
            status = "running"
        else:
            status = "completed"
        out.append({
            "agent_id": aid,
            "subagent_type": str(meta.get("agentType")
                                  or meta.get("subagent_type")
                                  or "general-purpose"),
            "description": str(meta.get("description")
                               or meta.get("prompt") or "")[:120],
            "model": str(meta.get("model") or ""),
            "status": status,
            "usage": meta.get("usage") if isinstance(meta.get("usage"), dict) else {},
        })
    return out


def _scan_codex_subagents(session_id: str) -> list[dict]:
    from . import codex_backend as _cb
    from . import kimi_sdk_backend as _ksb
    sess = _cb.registry.sessions.get(session_id)
    tracker = getattr(sess, "subagent_tracker", None) if sess is not None else None
    if tracker is None:
        return []
    out: list[dict] = []
    for aid, meta in tracker.agent_meta.items():
        if not _ksb.is_valid_agent_id(aid):
            continue
        st = tracker.ops.states.get(aid, {})
        if st.get("started") and not st.get("finished"):
            status = "running"
        else:
            status = "completed"
        out.append({
            "agent_id": aid,
            "subagent_type": str(meta.get("subagent_type") or "codex-agent"),
            "description": str(meta.get("prompt") or meta.get("description") or "")[:120],
            "model": str(meta.get("model") or ""),
            "status": status,
            "usage": {},
        })
    return out


@router.get("/sessions/{session_id}/subagents")
async def list_session_subagents(session_id: str):
    """REST 子代理列表（200+空数组为常规空态；404 仅会话不存在）。"""
    session_id = _canon_sid(session_id)
    exists = session_meta.exists(session_id)
    if not exists:
        try:
            exists = bool(session_id in getattr(
                backend.registry(), "sessions", {}))
        except Exception:
            exists = False
    if not exists:
        try:
            from . import kimi_sdk_backend as _ksb
            exists = _ksb.find_sdk_session_dir(session_id) is not None
        except Exception:
            exists = False
    if not exists:
        return envelope({}, code=40404, msg="会话不存在")
    from . import driver_router
    driver_id = driver_router.resolve_driver_id(session_id)
    if driver_id in (driver_router.KIMI_SDK_LEGACY,
                     driver_router.KIMI_ACP_LEGACY,
                     driver_router.KIMI_NATIVE):
        subagents = await asyncio.to_thread(_scan_kimi_subagents, session_id)
    elif driver_id == driver_router.CLAUDE_STREAM_JSON:
        subagents = await asyncio.to_thread(_scan_claude_subagents, session_id)
    elif driver_id == driver_router.CODEX_APP_SERVER:
        subagents = _scan_codex_subagents(session_id)
    else:
        subagents = []
    return envelope({"subagents": subagents})


@router.get("/sessions/{session_id}/messages")
async def get_messages(
    session_id: str,
    page_size: int = Query(100),
    before_id: str | None = Query(None),
):
    session_id = _canon_sid(session_id)
    from . import driver_router
    try:
        driver = driver_router.get_driver(session_id)
        result = await driver.read_messages(
            session_id, {"page_size": page_size, "before_id": before_id})
        return envelope(result.data)
    except Exception:
        return await _read_messages_legacy(session_id, page_size, before_id)


async def _read_messages_legacy(
    session_id: str,
    page_size: int = 100,
    before_id: str | None = None,
):
    from . import driver_router
    driver_id = _process_driver_id(session_id)
    if driver_id == driver_router.CODEX_APP_SERVER:
        from . import codex_backend
        items, raw = await codex_backend.read_messages(
            session_id, page_size, before_id)
        return envelope({"items": items, "raw_count": raw})
    if driver_id in (driver_router.KIMI_NATIVE, driver_router.KIMI_SDK_LEGACY,
                     driver_router.KIMI_ACP_LEGACY):
        # HOTFIX 2026-11-25：native 档案在 ~/.kimi-code 的会话走 canonical
        # 快路径——旧链 KimiSdkSession.read_messages→sdk_history 每次全量
        # 解析 102MB wire（11-14s/请求，事件循环全阻塞，app"经常卡死"实证）。
        # wire_canonical.read_page 毫秒级且格式即 A 正典版。
        from . import wire_canonical as _wc
        _dir = _wc.find_session_dir(session_id)
        _wire = (_dir / "agents" / "main" / "wire.jsonl") if _dir is not None else None
        if _wire is not None and _wire.is_file():
            try:
                def _read_page_sync():
                    _records = _wc.parse_native_wire_cached(_wire)
                    return _wc.read_page(_records, page_size=page_size or 100,
                                         before_id=before_id)
                # 必须离开事件循环：冷扫/大批次解析可达 10-19s（103MB 主控
                # 会话实证），同步执行会冻结全桥——prompts 发送排队 30s 超时
                # （mac 端"发送失败"实证）、WS/健康检查全灭。
                recs, total = await asyncio.to_thread(_read_page_sync)
                return envelope({"items": recs, "raw_count": total})
            except Exception:
                pass  # 回落旧链
        # FIX-9102C：ACP 消息档（桥自存，见 KimiSession.read_messages）优先，
        # 老会话无档回落 wire.jsonl 翻译。
        sess = _registry().get(session_id)
        if hasattr(sess, "read_messages"):
            items, raw = await sess.read_messages(page_size, before_id)
            if not items:
                # 惰性恢复空壳兜底：直读 context.jsonl（同 turns 读径）
                from . import kimi_sdk_backend as _ksb
                from . import wire_canonical as _wc2
                recs = _ksb.read_sdk_context(session_id)
                if recs:
                    page, total = _wc2.read_page(recs, page_size=page_size or 100,
                                                 before_id=before_id)
                    return envelope({"items": page, "raw_count": total})
        else:
            # 桥重启后 registry 失档：SDK 转录直读（同 turns 读径）
            from . import kimi_sdk_backend as _ksb
            recs = _ksb.read_sdk_context(session_id)
            if recs is not None:
                from . import wire_canonical as _wc
                page, total = _wc.read_page(recs, page_size=page_size or 100,
                                            before_id=before_id)
                return envelope({"items": page, "raw_count": total})
            from . import kimi_messages
            items, raw = kimi_messages.read_messages(session_id, page_size,
                                                     before_id)
        return envelope({"items": items, "raw_count": raw})
    items, raw = jsonl_store.read_messages(session_id, page_size, before_id)
    return envelope({"items": items, "raw_count": raw})



async def _read_native_messages(session_id: str, body: dict) -> TurnResult:
    page_size = int((body or {}).get("page_size") or 100)
    before_id = (body or {}).get("before_id")
    from . import wire_canonical as _wc
    session_dir = _wc.find_session_dir(session_id)
    wire = session_dir / "agents" / "main" / "wire.jsonl" if session_dir else None
    if wire is not None and wire.is_file():
        def _page_sync():
            records = _wc.parse_native_wire_cached(wire)
            return _wc.read_page(records, page_size=page_size, before_id=before_id)
        try:
            items, total = await asyncio.to_thread(_page_sync)
            return TurnResult(data={"items": items, "raw_count": total})
        except Exception:
            pass
    sess = _registry().get(session_id)
    if hasattr(sess, "read_messages"):
        items, raw = await sess.read_messages(page_size, before_id)
        if items:
            return TurnResult(data={"items": items, "raw_count": raw})
    from . import kimi_sdk_backend as _ksb
    recs = _ksb.read_sdk_context(session_id)
    if recs is not None:
        page, total = _wc.read_page(recs, page_size=page_size, before_id=before_id)
        return TurnResult(data={"items": page, "raw_count": total})
    from . import kimi_messages
    items, raw = kimi_messages.read_messages(session_id, page_size, before_id)
    return TurnResult(data={"items": items, "raw_count": raw})


async def _read_kimi_messages(session_id: str, body: dict) -> TurnResult:
    return await _read_native_messages(session_id, body)

# ---------- native-active-lock-01（2026-12-05 owner 立项）：活跃锁检测 ----------

NATIVE_BUSY_CODE = 40913
NATIVE_BUSY_MSG = "会话在 Native 活跃中，请关闭原生服务后再试"

def _native_busy_registry_cleanup(session_id: str) -> None:
    """40913 路径清理：把本次请求惰性建出的空壳注册项弹出，绝不残留。"""
    try:
        _registry().sessions.pop(session_id, None)
    except Exception:
        pass

async def _route_native_prompt(session_id: str, content: list, body: dict):
    """native 会话 → 代理转发原生服务；bridge/SDK 会话 → None（走原路径）。

    路由判定（满足任一即 native）：
    1. 活跃锁被 native 进程持有（kimi_native_lock 探针）——原生持有
       = 原生能续，正因如此才走代理（替代旧 409 拒绝语义）；
    2. origin=native：bridge_meta 打标 native，或 meta 未打标且
       （~/.kimi-code 档案扫描命中 或 原生服务确认存在该会话）。

    失败兜底：原生不可达/超时 → HTTP 503；原生 5xx → 同状态透传；
    原生 4xx → HTTP 502 带原生 msg。任何失败都绝不回落 SDK（回落即
    空壳，2026-11-27 实证）。
    """
    from . import kimi_native_lock, kimi_native_proxy
    from . import wire_canonical as _wc
    # 原生判定走严格子判据（目录名须 session_/ses_ 前缀且带原生档案特征），
    # 旧 SDK 裸 uuid + context.jsonl 目录不得当原生档案命中（50202 根因）。
    _wc_is_native_session_dir = _wc.is_native_session_dir
    holder = kimi_native_lock.native_holder(session_id)
    if holder is None:
        meta = session_meta.get(session_id)
        # NATIVE-FIRST-CREATE：bridge_native 由桥亲自经原生服务创建并确认 ID，
        # 原生身份已确证——即使原生暂时不可达/扫描缓存未刷新，也必须走原生
        # 代理（不可达回 503），绝不跌回 SDK 空壳。仅存量未确证会话需二次取证。
        if meta.get("origin") != "bridge_native":
            if _origin_of(meta, session_id) != "native":
                return None
            # meta 未打标的存量会话：SDK 注册表已接管（bridge 会话）则不走代理。
            # HOTFIX-2 2026-11-27：注册表存在性会被失败尝试"投毒"（首次漏判
            # 建 SDK 对象后，后续请求全被本条短路回 SDK→防御 500，主控会话
            # 实证）。真 native 会话有 agents/main/wire.jsonl（SDK 空壳只有
            # context.jsonl）——有真 wire 档案时注册表存在不作数。
            _d = _wc_is_native_session_dir(session_id)
            _has_native_wire = bool(
                _d and (_d / "agents" / "main" / "wire.jsonl").is_file())
            if (not meta.get("origin")
                    and session_id in getattr(_registry(), "sessions", {})
                    and not _has_native_wire):
                return None
            known = (any(n["id"] == session_id
                         for n in kimi_native_listing.scan())
                     or kimi_native_proxy.get_session(session_id) is not None
                     # HOTFIX 2026-11-27：与空壳防御同口径——档案目录存在即
                     # native。scan() TTL 缓存/原生服务瞬时不可达曾致路由
                     # 漏判回落 SDK 被防御 500（主控会话用户实证），权威
                     # 判定（目录存在性）必须参与路由。
                     or _wc_is_native_session_dir(session_id) is not None)
            if not known:
                return None
    # 池校验（pool-ledger）：native 代理路径同样拦池外显式 model
    deny = await _model_gate(body.get("model") or "")
    if deny is not None:
        return deny
    missing = await _native_model_availability_gate(body.get("model") or "")
    if missing is not None:
        return missing
    try:
        # 模式优先级：prompt 显式带 > 桥 meta（用户曾在 app 显式设置）> 省略
        # （原生保持 CLI 侧所设）。此前缺省强灌 "manual"——CLI 设的放权被
        # 每条 app 消息打回"始终询问"（2026-11-28 owner 实证）。
        _meta = session_meta.get(session_id)
        _mode = (body.get("permission_mode")
                 or (_meta["permission_mode"] if _meta.get("permission_mode_set") else ""))
        _status, parsed = await asyncio.to_thread(
            kimi_native_proxy.send_prompt,
            session_id, content,
            (body.get("model") or "").strip(),
            _mode)
    except kimi_native_proxy.NativeProxyError as e:
        log = logging.getLogger("uvicorn")
        if e.status is None:
            log.warning("native proxy unreachable for %s: %s",
                        session_id, e.detail)
            return JSONResponse(
                status_code=503,
                content=envelope(
                    {"status": "native_unreachable"},
                    code=50301,
                    msg="原生 kimi 服务不可达，native 会话暂时无法续聊，"
                        "请稍后重试（未走 SDK，避免空壳）"))
        if e.status >= 500:
            log.warning("native proxy %s for %s: %s",
                        e.status, session_id, e.detail)
            return JSONResponse(
                status_code=e.status,
                content=envelope(
                    {"status": "native_error", "native_status": e.status},
                    code=50201,
                    msg=f"原生 kimi 服务错误（{e.status}），未走 SDK，避免空壳"))
        # 原生 4xx（如 40001 参数校验）：透传原生 msg
        native_msg = getattr(e, "parsed", {}).get("msg") or e.detail
        return JSONResponse(
            status_code=502,
            content=envelope(
                {"status": "native_rejected", "native_status": e.status},
                code=50202,
                msg=f"原生服务拒绝：{native_msg}"))
    # 原生已受理（status: running/queued）：透传原生响应 data。
    # 受理即记录本次实际生效的 permission_mode/model 进 session_meta
    # （会话级运行方式真源，列表/详情下发）——仅在拿到原生 2xx 响应后
    # 写，失败路径（上方 503/5xx/4xx 提前 return）不记。
    # HOTFIX 2026-11-30：body 未带 mode 时保持既有真值（keep-last）——
    # 旧规则"空记 manual"让任何不带 mode 的发送者（诊断 curl/watcher/
    # 第三方脚本）把用户所选模式踩回每步确认（owner 多次改自动失效实证）；
    # 原生对未带 mode 的 prompt 本就沿用它自己的当前模式，keep-last 才是
    # 对"实际生效值"的忠实记录。与 SDK 路径 eff_mode 语义对齐。
    _meta = session_meta.get(session_id)
    eff_mode = (body.get("permission_mode") or "").strip() or (
        _meta.get("last_permission_mode") or "manual")
    eff_model = (body.get("model") or "").strip() or (
        _meta.get("last_model") or "")
    session_meta.update(
        session_id,
        last_permission_mode=eff_mode,
        last_model=eff_model)
    data = parsed.get("data") if isinstance(parsed, dict) else None
    if isinstance(data, dict):
        data.setdefault("status", "running")
        data["via"] = "native_proxy"
        return envelope(data)
    return envelope({"status": "running", "via": "native_proxy"})


@router.post("/sessions/{session_id}/prompts")
async def send_prompt(session_id: str, body: dict):
    """发送 prompt。busy 时入队；image 块 file_id → base64 注入。"""
    session_id = _canon_sid(session_id)
    from . import driver_router
    try:
        driver = driver_router.get_driver(session_id)
    except LookupError as e:
        return envelope({}, code=40914, msg=str(e))
    try:
        result = await driver.send_prompt(session_id, body)
    except session_meta.DriverConflictError as e:
        return envelope({}, code=40914, msg=str(e))
    if result.http_status != 200:
        return JSONResponse(status_code=result.http_status,
                            content=envelope(result.data, code=result.code,
                                             msg=result.msg))
    return envelope(result.data, code=result.code, msg=result.msg)


async def _prepare_prompt_content(body: dict):
    from . import filecache
    content = []
    for b in body.get("content") or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            content.append(b)
        elif b.get("type") == "image":
            src = b.get("source") or {}
            fid = src.get("file_id", "")
            if src.get("kind") == "file" and fid:
                try:
                    data, mime = filecache.load(fid)
                    import base64
                    content.append({"type": "image", "source": {
                        "type": "base64", "media_type": mime,
                        "data": base64.b64encode(data).decode()}})
                except FileNotFoundError:
                    continue
    return content or None


def _assert_not_native_auto_name(session_id: str) -> None:
    m = session_meta.get(session_id)
    if not session_meta.exists(session_id):
        return
    from . import kimi_native_lock as _knl
    from . import wire_canonical as _wc
    assert not (
        _origin_of(m, session_id) == "native"
        and session_id not in getattr(_registry(), "sessions", {})
        and not m.get("last_permission_mode")
        and (_knl.native_holder(session_id) is not None
             or _wc.is_native_session_dir(session_id) is not None)
    ), \
        f"auto-name must not run for native session {session_id}"


async def _send_sdk_prompt(session_id: str, body: dict):
    """registry 路径的发送实现（claude/codex/kimi SDK）。"""
    return await _send_registry_prompt(session_id, body)


async def _send_registry_prompt(session_id: str, body: dict,
                                *, content: list | None = None,
                                legacy_kimi: bool = False):
    """Send through the registry after caller-owned prompt preparation."""
    session_id = _canon_sid(session_id)
    if content is None:
        content = await _prepare_prompt_content(body)
    if not content:
        return TurnResult(ok=False, code=40000, msg="empty content")
    from . import driver_router
    if driver_router.resolve_driver_id(session_id) == driver_router.KIMI_NATIVE:
        routed = await _route_native_prompt(session_id, content, body)
        if routed is not None:
            return _turn_result(routed)
        _assert_not_native_auto_name(session_id)
    if legacy_kimi or driver_router.resolve_driver_id(session_id) in (
            driver_router.KIMI_SDK_LEGACY, driver_router.KIMI_ACP_LEGACY):
        m = session_meta.get(session_id)
        _assert_not_native_auto_name(session_id)
        from . import kimi_sdk_backend as _ksb
        try:
            _carry = await asyncio.to_thread(_ksb.adopt_legacy, session_id)
        except OSError as e:
            return _turn_result(JSONResponse(
                status_code=500,
                content=envelope({"status": "error"}, code=50001,
                                 msg=f"旧会话档迁移失败：{e}")))
        _first_txt = next((b.get("text", "") for b in content
                           if b.get("type") == "text" and b.get("text")), "")
        if _carry:
            for _i, _b in enumerate(content):
                if _b.get("type") == "text":
                    content[_i] = {**_b, "text": _carry + _b.get("text", "")}
                    break
            else:
                content.insert(0, {"type": "text", "text": _carry})
        if not m.get("title") and not m.get("title_pinned"):
            first_txt = _first_txt
            if first_txt:
                session_meta.update(session_id, title=first_txt.split("\n")[0][:30])
    sess = _registry().get(session_id)
    _meta = session_meta.get(session_id)
    eff_mode = body.get("permission_mode") or (
        _meta["permission_mode"] if _meta.get("permission_mode_set") else "manual")
    eff_model = body.get("model") or ""
    deny = await _model_gate(eff_model)
    if deny is not None:
        return _turn_result(deny)
    from . import kimi_sdk_backend as _ksb
    try:
        status = await sess.send(
            content=content,
            model=eff_model,
            plan_mode=bool(body.get("plan_mode", False)),
            permission_mode=eff_mode,
        )
    except _ksb.NativeSessionBusyError as e:
        _native_busy_registry_cleanup(session_id)
        return _turn_result(JSONResponse(
            status_code=409,
            content=envelope({"status": "native_active"},
                             code=NATIVE_BUSY_CODE, msg=str(e))))
    except _ksb.SDKConfigInvalidError as e:
        return _turn_result(JSONResponse(
            status_code=400,
            content=envelope({"status": "error"}, code=40001,
                             msg=f"模型/凭证配置无效：{e}")))
    session_meta.update(session_id,
                        last_permission_mode=eff_mode,
                        last_model=eff_model)
    return TurnResult(data={"status": status})


def _turn_result(resp) -> "TurnResult":
    # 单一实现：委托 _compat.result_from_response，确保 JSONResponse.body
    # （Starlette 的 .body bytes，非 .content）与 envelope dict 的
    # code/msg/data/http_status/ok 完整透传，杜绝错误被吞成假成功信封。
    from .drivers._compat import result_from_response
    return result_from_response(resp)


def is_native_session(session_id: str) -> bool:
    """判定是否 native（kimi-code CLI 原生服务）会话。

    steer/abort 共用判定组件（2026-11-30 自 _route_native_steer 提取，
    避免复制漂移）：kimi_native_lock 探针 / origin=native / 档案目录或
    原生服务确认。
    """
    from . import kimi_native_lock, kimi_native_proxy
    from . import wire_canonical as _wc
    holder = kimi_native_lock.native_holder(session_id)
    if holder is not None:
        return True
    meta = session_meta.get(session_id)
    if meta.get("origin") == "bridge_native":
        # 桥经原生服务创建并确认 ID 的会话：身份已确证，原生暂时不可达
        # 也仍是 native（steer/abort/undo/fork/compact 均走原生代理）。
        return True
    from . import driver_router as _dr
    if meta.get("backend") == "claude" or meta.get("origin") == "bridge_owned":
        return False
    if (_dr.process_backend_name() != "kimi"
            and _dr._meta_dir_provider() != "kimi"
            and not meta.get("origin")):
        return False
    if _origin_of(meta, session_id) != "native":
        return False
    _d = _wc.is_native_session_dir(session_id)
    _has_native_wire = bool(
        _d and (_d / "agents" / "main" / "wire.jsonl").is_file())
    if (not meta.get("origin")
            and session_id in getattr(_registry(), "sessions", {})
            and not _has_native_wire):
        return False
    known = (any(n["id"] == session_id for n in kimi_native_listing.scan())
             or kimi_native_proxy.get_session(session_id) is not None
             or _wc.is_native_session_dir(session_id) is not None)
    return bool(known)


async def _route_native_steer(session_id: str, prompt_ids: list):
    """native 会话 steer → 代理转发原生服务；bridge/SDK 会话 → None。

    判定组件复用 is_native_session（自本函数提取，steer/abort 共用），
    失败不回落 SDK registry。
    """
    from . import kimi_native_proxy
    if not is_native_session(session_id):
        return None
    try:
        _status, parsed = await asyncio.to_thread(
            kimi_native_proxy.steer_prompts, session_id, prompt_ids)
    except kimi_native_proxy.NativeProxyError as e:
        log = logging.getLogger("uvicorn")
        if e.status is None:
            log.warning("native steer unreachable for %s: %s",
                        session_id, e.detail)
            return JSONResponse(
                status_code=503,
                content=envelope({"status": "native_unreachable"},
                                 code=50301,
                                 msg="原生 kimi 服务不可达，steer 暂时无法注入，"
                                     "请稍后重试"))
        if e.status >= 500:
            log.warning("native steer %s for %s: %s",
                        e.status, session_id, e.detail)
            return JSONResponse(
                status_code=e.status,
                content=envelope(
                    {"status": "native_error", "native_status": e.status},
                    code=50201,
                    msg=f"原生 kimi 服务错误（{e.status}）"))
        # 原生拒绝（4xx / 200 包错误码）：透传原生 msg，桥契约沿用 40001
        native_msg = getattr(e, "parsed", {}).get("msg") or e.detail
        return envelope(code=40001, msg=native_msg)
    # 原生已受理：桥契约映射 steered:true + prompt_ids 透传（原生 data 保留）
    data = parsed.get("data") if isinstance(parsed, dict) else None
    payload = data if isinstance(data, dict) else {}
    payload.setdefault("steered", True)
    payload["prompt_ids"] = list(prompt_ids)
    return envelope(payload)


@router.post("/sessions/{session_id}/prompts:steer")
async def steer_prompts(session_id: str, body: dict):
    prompt_ids = body.get("prompt_ids")
    if (not isinstance(prompt_ids, list) or not prompt_ids
            or not all(isinstance(pid, str) and pid for pid in prompt_ids)):
        return envelope(code=40001,
                        msg="prompt_ids must be a non-empty array of strings")
    session_id = _canon_sid(session_id)
    from . import driver_router
    try:
        driver = driver_router.get_driver(session_id)
    except LookupError as e:
        return envelope({}, code=40914, msg=str(e))
    try:
        result = await driver.steer(session_id, body)
    except session_meta.DriverConflictError as e:
        return envelope({}, code=40914, msg=str(e))
    if result.http_status != 200:
        return JSONResponse(status_code=result.http_status,
                            content=envelope(result.data, code=result.code,
                                             msg=result.msg))
    return envelope(result.data, code=result.code, msg=result.msg)


async def _steer_registry(session_id: str, prompt_ids: list,
                          queued_hint: bool):
    sess = _registry().sessions.get(session_id)
    if not sess:
        return TurnResult(ok=False, code=40001, msg="no active turn to steer")
    steered, msg = await sess.steer(prompt_ids)
    if msg:
        if queued_hint and steered:
            position = next(
                (i + 1 for i, q in enumerate(sess.queue)
                 if q.get("prompt_id") == steered[0]), 1)
            return TurnResult(data={"steered": True, "prompt_ids": steered,
                                    "status": "queued", "position": position,
                                    "note": msg})
        return TurnResult(ok=False, code=40001, msg=msg)
    return TurnResult(data={"steered": True, "prompt_ids": steered})


async def _native_action_call(session_id: str, what: str, fn):
    """native 会话动作统一转发 + 错误映射（:abort 模式，与
    api_interact.abort_session 同构，2026-12-07 提取供
    compact/fork/undo/archive/restore 共用）。

    fn：无参 callable，worker 线程执行（kimi_native_proxy 为同步 HTTP）。
    返回 (parsed, None) 成功；(None, 响应) 失败。映射：连接失败→503/50301；
    原生 5xx→HTTP e.status + 50201；4xx / 200 包业务错误码→透传原生
    code（int 时，如 compact 空历史 40910、undo 越界 40911）否则 40001，
    msg 透传——绝不假成功。
    """
    from . import kimi_native_proxy
    try:
        _status, parsed = await asyncio.to_thread(fn)
    except kimi_native_proxy.NativeProxyError as e:
        log = logging.getLogger("uvicorn")
        if e.status is None:
            log.warning("native %s unreachable for %s: %s",
                        what, session_id, e.detail)
            return None, JSONResponse(
                status_code=503,
                content=envelope({"status": "native_unreachable"},
                                 code=50301,
                                 msg=f"原生 kimi 服务不可达，{what} 暂时"
                                     "无法执行，请稍后重试"))
        if e.status >= 500:
            log.warning("native %s %s for %s: %s",
                        what, e.status, session_id, e.detail)
            return None, JSONResponse(
                status_code=e.status,
                content=envelope(
                    {"status": "native_error", "native_status": e.status},
                    code=50201,
                    msg=f"原生 kimi 服务错误（{e.status}）"))
        # 原生拒绝（4xx / 200 包业务错误码）：透传原生 code 与 msg
        parsed_err = getattr(e, "parsed", None) or {}
        native_msg = parsed_err.get("msg") or e.detail
        native_code = parsed_err.get("code")
        code = (native_code if isinstance(native_code, int) and native_code
                else 40001)
        return None, envelope(code=code, msg=native_msg)
    return parsed, None


@router.post("/sessions/{session_id}:undo")
async def undo_session(session_id: str, body: dict):
    from . import driver_router
    try:
        driver = driver_router.get_driver(session_id)
    except LookupError as e:
        return envelope({}, code=40914, msg=str(e))
    result = await driver.undo(session_id, body or {})
    if result.http_status != 200:
        return JSONResponse(status_code=result.http_status,
                            content=envelope(result.data, code=result.code,
                                             msg=result.msg))
    return envelope(result.data, code=result.code, msg=result.msg)


async def _undo_codex(session_id: str, body: dict) -> TurnResult:
    count = int((body or {}).get("count", 1))
    ok, msg = await backend.undo(session_id, count)
    return TurnResult(ok=ok, data={"msg": msg}, code=0 if ok else 40911,
                      msg="" if ok else msg)


async def _undo_claude(session_id: str, body: dict) -> TurnResult:
    count = int((body or {}).get("count", 1))
    sess = _registry().sessions.get(session_id)
    if sess:
        await sess.stop()
        _registry().sessions.pop(session_id, None)
    ok, msg = jsonl_store.truncate_undo(session_id, count)
    return TurnResult(ok=ok, data={"msg": msg}, code=0 if ok else 40911,
                      msg="" if ok else msg)


@router.post("/sessions/{session_id}:fork")
async def fork_session(session_id: str):
    from . import driver_router
    try:
        driver = driver_router.get_driver(session_id)
    except LookupError as e:
        return envelope({}, code=40914, msg=str(e))
    result = await driver.fork(session_id, {})
    if result.http_status != 200:
        return JSONResponse(status_code=result.http_status,
                            content=envelope(result.data, code=result.code,
                                             msg=result.msg))
    return envelope(result.data, code=result.code, msg=result.msg)


async def _fork_codex(session_id: str) -> TurnResult:
    new_id = await backend.fork(session_id)
    return TurnResult(ok=bool(new_id),
                      data={"id": new_id, "new_session_id": new_id},
                      code=0 if new_id else 40404,
                      msg="" if new_id else "fork 失败")


async def _fork_claude(session_id: str) -> TurnResult:
    sess = _registry().sessions.get(session_id)
    if sess and sess.busy:
        return TurnResult(ok=False, code=40912, msg="会话忙碌中，稍后再分叉")
    if sess:
        await sess.stop()
        _registry().sessions.pop(session_id, None)
    new_id = jsonl_store.fork_session(session_id)
    if not new_id:
        return TurnResult(ok=False, code=40404, msg="会话不存在")
    old = session_meta.get(session_id)
    session_meta.update(new_id, title=old["title"], model=old["model"],
                        plan_mode=old["plan_mode"],
                        permission_mode=old["permission_mode"],
                        workspace_id=old["workspace_id"], cwd=old["cwd"])
    return TurnResult(data={"id": new_id, "new_session_id": new_id})


async def _compact_prior_work(session_id: str) -> str:
    """compact 前是否有活跃工作；有则返回最近一条用户指令摘要（否则 ""）。

    只读判定（CMP-UX-20261208-2）：压缩是独立 turn，跑完即结束。若压缩前
    有进行中的工作（原生 activity=turn / 桥 registry busy），压缩后**不会**
    自动续跑——此前这条链是静默中断，用户以为压缩完会接着干。
    本函数只负责取证，产品语义取 B 档（显式提示，不注入隐式续跑 prompt）。
    """
    busy = False
    from . import driver_router
    if _process_driver_id(session_id) == driver_router.KIMI_NATIVE:
        from . import kimi_native_proxy
        try:
            st = await asyncio.to_thread(kimi_native_proxy.list_session_states)
            busy = ((st.get(session_id) or {}).get("activity") or "") == "turn"
        except Exception:
            busy = False
    else:
        sess = _registry().get(session_id)
        busy = bool(getattr(sess, "busy", False))
    if not busy:
        return ""
    try:
        items, _raw = await _read_all_messages(session_id)
        last = next((m for m in items if _is_real_user_msg(m)), None)
        text = delivery_report._text_of_content(
            (last or {}).get("content")).strip()
    except Exception:
        text = ""
    return text[:200]


def _compact_notice(session_id: str, prior: str) -> dict:
    """压缩完成后的显式提示（B 档语义）+ 审计留痕。"""
    notice = "压缩已完成，此前的工作未继续——请重新指示。"
    try:
        from . import audit
        audit.log_event(
            event="session_compact_prior_work_interrupted",
            actor="bridge", role="system",
            endpoint="POST /api/v1/sessions/{id}:compact",
            summary=notice, status=200,
            session_id=session_id, prior_instruction=prior)
    except Exception:
        pass
    return {"compact_done": True,
            "prior_work_interrupted": True,
            "prior_instruction": prior,
            "notice": notice}


# 旧客户端同步等待窗口（测试可 monkeypatch 缩短）
_COMPACT_SYNC_WAIT_S = 25.0

# P0 合同纠偏后：40910=空历史/无事可压；40912=会话忙碌/压缩冲突；
# 40911=Driver 不支持；40913=外部占用；40990=超时；40991=失败；40992=unknown
_COMPACT_CODE_UNSUPPORTED = 40911
_COMPACT_CODE_NO_WORK = 40910
_COMPACT_CODE_OCCUPIED = 40913
_COMPACT_CODE_CONFLICT = 40912
_COMPACT_CODE_PENDING = 40990
_COMPACT_CODE_FAILED = 40991
_COMPACT_CODE_UNKNOWN = 40992


def _compact_failed_code(error: dict | None) -> int:
    """CompactOutcome.error → 数字业务码（严格整数）。"""
    code = str((error or {}).get("code") or "")
    msg = str((error or {}).get("message") or "")
    low = msg.lower()
    if code == "driver.capability_unsupported":
        return _COMPACT_CODE_UNSUPPORTED
    if (code in ("compact.no_work", "compact.empty_history")
            or "no messages to compact" in low
            or "not enough messages to compact" in low):
        return _COMPACT_CODE_NO_WORK
    if (code in ("compact.conflict", "session.busy")
            or "a compaction is already running" in low):
        return _COMPACT_CODE_CONFLICT
    if code == "session.occupied" or "session.occupied" in low:
        return _COMPACT_CODE_OCCUPIED
    return _COMPACT_CODE_FAILED


def _compact_base_data(op: dict) -> dict:
    return {
        "operationId": op["operation_id"],
        "kind": op["kind"],
        "state": op["state"],
        "sessionId": op["session_id"],
    }


def _compact_success_data(op: dict, prior: str) -> dict:
    data = _compact_base_data(op)
    result = op.get("result") or {}
    for key in ("tokensBefore", "tokensAfter", "compactedCount"):
        if result.get(key) is not None:
            data[key] = result[key]
    if prior:
        data.update(_compact_notice(op["session_id"], prior))
    return data


def _compact_terminal_response(op: dict, prior: str) -> dict:
    state = op["state"]
    if state == "succeeded":
        return envelope(_compact_success_data(op, prior))
    if state == "cancelled":
        err_msg = ((op.get("error") or {}).get("message")
                   or "操作被取消，未产生压缩结果")
        return envelope(_compact_base_data(op), code=_COMPACT_CODE_FAILED,
                        msg="压缩已取消：" + err_msg)
    if state == "unknown":
        return envelope(_compact_base_data(op), code=_COMPACT_CODE_UNKNOWN,
                        msg="压缩结果暂无法确认，请检查会话状态")
    # failed（含兜底未知终态）
    error = op.get("error") or {}
    return envelope(_compact_base_data(op),
                    code=_compact_failed_code(error),
                    msg=str(error.get("message") or "压缩失败"))


async def _compact_sync_wait(op: dict) -> dict:
    """旧客户端：shield 等待终态；HTTP 超时绝不取消后台 compact task。

    等到的 Future 结果为“已终结”快照（终态或 unknown）；unknown 由
    `_compact_terminal_response` 映射 40992，不再二次等待。
    """
    from .operation_manager import op_manager
    fut = op_manager.get_terminal_future(op["operation_id"])
    final = op
    if fut is not None:
        if fut.done():
            try:
                final = await fut
            except Exception:
                final = op_manager.get_operation(op["operation_id"]) or op
        else:
            try:
                final = await asyncio.wait_for(asyncio.shield(fut),
                                               timeout=_COMPACT_SYNC_WAIT_S)
            except asyncio.TimeoutError:
                cur = op_manager.get_operation(op["operation_id"]) or op
                return envelope(
                    _compact_base_data(cur), code=_COMPACT_CODE_PENDING,
                    msg=(f"压缩已受理，正在后台执行，完成后请留意会话状态"
                         f"（操作ID: {cur['operation_id']}）"))
            except Exception as exc:  # noqa: BLE001
                log.exception("compact sync wait failed for %s",
                              op["operation_id"])
                cur = op_manager.get_operation(op["operation_id"]) or op
                return envelope(_compact_base_data(cur),
                                code=_COMPACT_CODE_FAILED,
                                msg=str(exc) or "压缩失败")
    # 以数据库最新状态为准（Future 可能携带旧 unknown → 终态改判）
    latest = op_manager.get_operation(final["operation_id"]) or final
    prior = ""
    if latest["state"] == "succeeded":
        try:
            prior = await _compact_prior_work(latest["session_id"])
        except Exception:
            prior = ""
    return _compact_terminal_response(latest, prior)


@router.post("/sessions/{session_id}:compact")
async def compact_session(session_id: str, request: Request = None,
                          body: dict = Body(default=None)):
    """压缩上下文（P0 Wave 1：OperationManager + CompactDriver）。

    - `Prefer: respond-async` 或 body `{"async": true}` → 立即返回 operationId
    - 旧客户端：25s 同步窗口 + asyncio.shield（超时返回 HTTP 200/40990）
    - 业务失败统一 HTTP 200 + 数字 code（40910/40911/40912/40913/40990/
      40991/40992），绝不假成功
    """
    if not isinstance(body, dict):
        body = {}
    prefer = ""
    if request is not None:
        prefer = request.headers.get("Prefer", "") or ""
    async_req = ("respond-async" in prefer.lower()) or (body.get("async") is True)
    idem = ""
    if request is not None:
        idem = (request.headers.get("Idempotency-Key", "") or "").strip()
    if not idem:
        idem = str(body.get("idempotencyKey") or "").strip()

    # 统一走 OperationManager → run_compact_for_session → driver.compact，
    # native 会话不得绕过同步/异步/幂等契约直调 compact_action。
    from .operation_manager import op_manager
    op = await op_manager.get_or_create_compact(
        session_id, kind="compact", idempotency_key=idem or None)

    if async_req:
        return envelope(_compact_base_data(op))

    if op["state"] in ("unknown", "succeeded", "failed", "cancelled"):
        prior = ""
        if op["state"] == "succeeded":
            try:
                prior = await _compact_prior_work(session_id)
            except Exception:
                prior = ""
        return _compact_terminal_response(op, prior)

    return await _compact_sync_wait(op)


@router.get("/sessions/{session_id}/operations/{operation_id}")
async def get_session_operation(session_id: str, operation_id: str):
    """Operation 查询（账本代理白名单内：/api/v1/sessions/...）。"""
    from .operation_manager import op_manager
    op = op_manager.get_operation(operation_id)
    if op is None or op["session_id"] != session_id:
        return envelope({}, code=40404, msg="操作不存在")
    data = _compact_base_data(op)
    data["error"] = op.get("error")
    data["result"] = op.get("result")
    data["createdAt"] = op.get("created_at")
    data["updatedAt"] = op.get("updated_at")
    return envelope(data)


@router.post("/sessions/{session_id}:archive")
async def archive_session(session_id: str):
    from . import driver_router
    driver_id = driver_router.resolve_driver_id(session_id)
    if driver_id == driver_router.CODEX_APP_SERVER:
        await backend.archive(session_id)
        return envelope({})
    if driver_id == driver_router.KIMI_NATIVE:
        # NATIVE-ACTIONS 2026-12-07：native 归档转发原生 :archive（修复前
        # 只写桥 meta——桥列表消失但原生/CLI 侧仍活跃，半生效）；meta 同步
        # 置位（桥列表以 meta 为驱动），两侧一致才报成功，原生失败即报错。
        from . import kimi_native_proxy
        _parsed, err = await _native_action_call(
            session_id, "archive",
            lambda: kimi_native_proxy.run_session_action(
                session_id, "archive"))
        if err is not None:
            return err
        session_meta.update(session_id, archived=True)
        return envelope({})
    session_meta.update(session_id, archived=True)
    return envelope({})


@router.post("/sessions/{session_id}:delete")
def delete_session(session_id: str):
    """bridge-only：软删除会话（session_meta.deleted 标志，幂等）；
    jsonl/线程数据不动，可经 :restore 恢复。官方 kimi 服务端无此端点。

    NATIVE-ACTIONS 2026-12-07：原生 :delete 实测为**硬删除**（会话立即
    40401，/sessions:restore 救不回），与桥软删除语义不同构——刻意不
    转发，native 会话删除仅落桥 meta（原生档案保留，:restore 可恢复）。"""
    from . import driver_router
    known = session_meta.exists(session_id)
    if (not known
            and driver_router.resolve_driver_id(session_id) != driver_router.CODEX_APP_SERVER):
        known = bool(jsonl_store.find_session_file(session_id))
    if not known:
        return envelope({}, code=40404, msg="会话不存在")
    session_meta.update(session_id, deleted=True, deleted_at=time.time())
    return envelope({})


@router.post("/sessions/{session_id}:restore")
async def restore_session(session_id: str):
    """bridge-only：恢复会话（清除 deleted 与 archived 标志）。

    NATIVE-ACTIONS 2026-12-07：native 会话的归档修复后双写（原生+meta），
    恢复需同步解除原生归档（/sessions:restore，实测幂等）；桥软删
    （meta.deleted）从未动过原生数据，仅清 meta 不转发。"""
    if not session_meta.exists(session_id):
        return envelope({}, code=40404, msg="会话不存在")
    m = session_meta.get(session_id)
    from . import driver_router
    if (driver_router.resolve_driver_id(session_id) == driver_router.KIMI_NATIVE
            and not m.get("deleted")):
        from . import kimi_native_proxy
        _parsed, err = await _native_action_call(
            session_id, "restore",
            lambda: kimi_native_proxy.restore_sessions([session_id]))
        if err is not None:
            return err
    session_meta.update(session_id, deleted=False, archived=False, deleted_at=0.0)
    return envelope({})


@router.get("/sessions/{session_id}/prompts")
def list_prompts(session_id: str, status: str = Query("")):
    if status != "queued":
        return envelope({"queued": [], "active": None})
    # FIX-PROMPTS-QUEUE-CANON（2026-12-07）：与 POST /prompts 同口径归一
    # 会话 id。POST 端 _canon_sid 把裸 uuid → session_ 前缀（原生真身），
    # 而 GET 端此前直接用 session_id 查 registry / 转发原生——裸 id 访问
    # native 会话时原生 GET 404 → 队列空/active null，客户端 reconcile 把
    # 实际已入原生队列的 prompt 误标"未送达（服务端已丢弃）"。归一同
    # _canon_sid 后与直连原生一致（原生 POST/GET 都认 session_ 前缀）。
    session_id = _canon_sid(session_id)
    sess = _registry().sessions.get(session_id)
    if sess:
        return envelope(sess.queue_state())
    # HOTFIX 2026-11-28：native 会话的 active/queued 由原生服务持有，桥
    # registry 查不到时必须回落原生——app 靠 active 字段发现"外部启动的
    # turn"（CLI/cron/他端发起）：active 恒 null 时 app 端 busy 永假，
    # 打开的对话按空闲间隔慢刷，回复"看不到、切对话回来才有"（owner 实证）；
    # 且 app 的 busy→闲判定会把列表带入的 busy 误清（徽章闪"空闲"）。
    from . import driver_router
    # 与 session_info NATIVE-BUSY 同口径：无 meta 的存量/裸 id 走进程级回落
    # （_process_driver_id），否则 kimi 桥下无 meta 会话会解析成 kimi-sdk-legacy
    # 而跳过原生回落，违反 HOTFIX 2026-11-28 的"registry 查不到回落原生"合同。
    if _process_driver_id(session_id) in (
            driver_router.KIMI_NATIVE,
            driver_router.KIMI_SDK_LEGACY,
            driver_router.KIMI_ACP_LEGACY):
        from . import kimi_native_proxy as _knp
        try:
            code, parsed = _knp.get_prompts(session_id)
            if code == 200 and isinstance(parsed, dict):
                data = parsed.get("data") or {}
                queued = data.get("queued") or []
                active = data.get("active")
                # NATIVE-TURN-ACTIVE 2026-12-07：原生队列只看得见经服务 API
                # 排队的 prompt——TUI/终端直接触发的 turn 执行期间 activity=turn
                # 但队列 active=null，app 对话页轮询不到"工作中"，且 app 的
                # busy→闲判定会把列表带入的 busy 误清（owner 实测主控会话
                # 列表"运行中"而对话页不亮，两信号分叉）。与列表 busy 同源
                # （原生 activity，见 session_info NATIVE-BUSY）：activity
                # != "idle" 且队列空时合成 active。与 ccfd6a1（claude/codex
                # registry busy 合成 active，见下）同构互引；真值优先——
                # 队列已有 active/queued 时原样透传不覆盖。
                # 合成 text 必须非空（安卓 Api.kt 空 text 等效 active=null）。
                if not active and not queued:
                    try:
                        _st = _knp.list_session_states().get(session_id) or {}
                    except Exception:
                        _st = {}  # 状态表不可达不拖垮端点，按 idle 处理
                    _act = _st.get("activity") or ""
                    if _act and _act != "idle":
                        active = {
                            "prompt_id": "native-turn",
                            "user_message_id": "native-turn",
                            "status": "running",
                            "content": [{"type": "text",
                                         "text": "（外部触发的执行中 turn）"}],
                        }
                return envelope({"queued": queued, "active": active})
        except Exception:
            pass  # 原生不可达不拖垮端点，回落空态
    # claude/codex 外部会话（registry 查不到）没有原生状态表可回落，与列表
    # busy 同源判定（列表对 claude/codex 只用 _registry().busy）：忙则合成
    # active，否则空态——app 靠 active 字段点亮"工作中"，不忙保持原空态。
    # 合成 active 的 content text 必须非空（安卓 Api.kt 解析 content 时 text
    # 为空等效 active=null），否则合成无效。
    # 同构互引：kimi native 分支 NATIVE-TURN-ACTIVE（上文）以原生 activity
    # 为源做同一合成；本段即 ccfd6a1。
    if _registry().busy(session_id):
        return envelope({
            "queued": [],
            "active": {
                "prompt_id": "external-turn",
                "user_message_id": "external-turn",
                "status": "running",
                "content": [{"type": "text",
                             "text": "（外部发起的执行中 turn）"}],
            },
        })
    return envelope({"queued": [], "active": None})


@router.get("/sessions/{session_id}/profile")
def get_profile(session_id: str):
    m = session_meta.get(_canon_sid(session_id))
    return envelope(
        {
            "agent_config": {
                "plan_mode": m["plan_mode"],
                "swarm_mode": False,
                # 未显式设置回 ""——app 显示"随服务端"且不随 prompt 代发，
                # 原生会话保持 CLI 侧所设（模式回退根治，见 _DEFAULTS 注释）
                "permission_mode": m["permission_mode"] if m.get("permission_mode_set") else "",
                "model": m["model"],
                "thinking": "",
                "goal_objective": "",
            },
            "title": m["title"],
        }
    )


# 兼容 shim：部分裸跑测试（stdlib unittest，无 fastapi）的 APIRouter
# 桩未实现 patch 方法（与既有 get/post/websocket 同法补齐）
if not hasattr(APIRouter, "patch"):
    APIRouter.patch = APIRouter.post


def _rename_session_common(session_id: str, raw_title) -> dict:
    """统一重命名：本地 meta 置 pin + 锁，再由 Driver hook 尽力同步原生标题。

    本地 title_pinned=True 已保证桥侧标题不被原生覆盖，原生同步失败只以
    native_synced=False + native_sync_error 如实回执，不报假失败。
    """
    from . import driver_router
    session_id = _canon_sid(session_id)
    title = str(raw_title or "").strip()
    m = session_meta.rename(session_id, title)
    if title:
        jsonl_store.title_lock_set(session_id, title)
    synced = None
    sync_err = None
    if title:
        try:
            driver_id = driver_router.resolve_driver_id(session_id)
            drv = driver_router.get_driver_by_id(driver_id)
            res = drv.rename_title(session_id, title)
            if res is not None:
                synced = bool(res.ok)
                if not res.ok:
                    sync_err = res.msg
        except LookupError:
            pass
        except Exception as exc:
            logging.getLogger("uvicorn").warning(
                "driver.rename_title error for %s: %s", session_id, exc)
            synced = False
            sync_err = str(exc)
    out = {"id": session_id, "title": m["title"],
           "title_pinned": m["title_pinned"]}
    if synced is not None:
        out["native_synced"] = synced
        if sync_err:
            out["native_sync_error"] = sync_err
    return out


@router.patch("/sessions/{session_id}/title")
def rename_session_title(session_id: str, body: dict):
    """用户显式重命名（最高优先级，任何自动路径不得覆盖）。

    body {"title": "..."}：写 meta.title 并置 title_pinned=true；
    空 title（缺失/空串/空白）= 解除锁定，回落自动（native 会话下次
    进列表时重新播种当时的 native 标题，桥自建会话走首条 prompt
    自动命名）。支持原生标题的驱动会尽力同步原生标题并回执 native_synced。
    """
    return envelope(_rename_session_common(session_id, (body or {}).get("title")))


@router.post("/sessions/{session_id}/profile")
def update_profile(session_id: str, body: dict):
    session_id = _canon_sid(session_id)
    fields = {}
    extra = {}
    m = None
    if "title" in body:  # v0.7.0 约定：rename 走顶层 title（与 PATCH /title 同语义）
        r = _rename_session_common(session_id, body.get("title"))
        m = session_meta.get(session_id)
        fields["title"] = m["title"]
        extra = {k: r[k] for k in ("native_synced", "native_sync_error") if k in r}
    ac = body.get("agent_config") or {}
    for k in ("plan_mode", "permission_mode", "model"):
        if k in ac:
            fields[k] = ac[k]
    if "permission_mode" in ac:
        fields["permission_mode_set"] = True  # 显式设置标记（见 _DEFAULTS 注释）
    if m is None or set(fields) != {"title"}:
        m = session_meta.update(session_id, **fields)
    return envelope(
        {
            "agent_config": {
                "plan_mode": m["plan_mode"],
                "swarm_mode": False,
                "permission_mode": m["permission_mode"] if m.get("permission_mode_set") else "",
                "model": m["model"],
                "thinking": "",
                "goal_objective": "",
            },
            "title": m["title"],
            **extra,
        }
    )
# ---------- RC-02（ADR-RECOVERY-v1 §3 第二层）：turn 交付报告提取 ----------

from . import delivery_report


def _is_real_user_msg(m: dict) -> bool:
    """turn 边界判定：真人/prompt user 行（排除 tool_result-only 的 user 行）。"""
    if (m or {}).get("role") != "user":
        return False
    content = m.get("content")
    blocks = content if isinstance(content, list) else []
    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
        return False
    return bool(delivery_report._text_of_content(content).strip())


async def _read_all_messages(session_id: str) -> tuple[list[dict], int]:
    """按会话 Driver 读取全量消息，保留统一 ``(items, raw_count)`` 形态。"""
    from . import driver_router
    try:
        driver = driver_router.get_driver(session_id)
        result = await driver.read_messages(session_id, {"page_size": 10 ** 6})
        items = list(result.data.get("items") or [])
        raw = result.data.get("raw_count", len(items))
        return items, int(raw or 0)
    except Exception:
        return await _read_all_messages_legacy(session_id)


async def _read_all_messages_legacy(session_id: str) -> tuple[list[dict], int]:
    from . import driver_router
    driver_id = _process_driver_id(session_id)
    if driver_id == driver_router.CODEX_APP_SERVER:
        from . import codex_backend
        return await codex_backend.read_messages(session_id, 10 ** 6, None)
    if driver_id in (driver_router.KIMI_NATIVE, driver_router.KIMI_SDK_LEGACY,
                     driver_router.KIMI_ACP_LEGACY):
        sess = _registry().get(session_id)
        if hasattr(sess, "read_messages"):
            return await sess.read_messages(10 ** 6, None)
        from . import kimi_messages
        return kimi_messages.read_messages(session_id, 10 ** 6, None)
    return jsonl_store.read_messages(session_id, 10 ** 6, None)


def _slice_turn(items: list[dict], turn_id: str) -> tuple[list[dict], str]:
    """最新在前 items 中切出 turn 消息。返回 (turn 消息按时间正序, 实际 turn_id)。

    turn_id：起始 user 消息 id；"latest" 取最后一个真实 user 行开头的 turn。
    找不到返回 ([], "")。
    """
    if turn_id == "latest":
        idx = next((i for i, m in enumerate(items) if _is_real_user_msg(m)), None)
        if idx is None:
            return [], ""
    else:
        idx = next((i for i, m in enumerate(items)
                    if (m or {}).get("id") == turn_id), None)
        if idx is None:
            return [], ""
    turn = items[:idx + 1]
    turn.reverse()  # 时间正序
    return turn, items[idx].get("id") or ""


@router.get("/sessions/{session_id}/turns/{turn_id}/delivery-report")
async def get_turn_delivery_report(session_id: str, turn_id: str):
    """整 turn 扫描提取 COTYK_DELIVERY_REPORT_V1（RC-02）。

    turn_id 支持具体 user 消息 id 或 "latest"。结果落桥侧存储
    （delivery_reports/{session}.{turn}.json），调度器（RC-03）可重复拉取。
    """
    items, raw_count = await _read_all_messages(session_id)
    if not items or not raw_count:
        result = delivery_report.extract(None)  # SOURCE_UNAVAILABLE
        turn = ""
    else:
        turn_msgs, turn = _slice_turn(items, turn_id)
        if not turn:
            return envelope({}, code=40404, msg="turn 不存在")
        result = delivery_report.extract(delivery_report.turn_text(turn_msgs))
    delivery_report.save_report(session_id, turn or "latest", result)
    return envelope({
        "session_id": session_id,
        "turn_id": turn or "latest",
        "cotyk_delivery_report": result,
    })
