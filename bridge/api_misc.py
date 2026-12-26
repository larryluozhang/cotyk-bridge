"""healthz / models / workspaces / meta 端点。"""
from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from . import authz, backend, jsonl_store
from .config import CLAUDE_SETTINGS, envelope

router = APIRouter(prefix="/api/v1")


@router.get("/healthz")
def healthz():
    """探活 + wire 解析缓存观测（预热状态与 hit_ratio）。

    wire_warmup.stats() 聚合 wire_canonical 的 hits/misses/persist_hits；
    全进程只读 dict 无锁竞态，探活路径保持零 I/O。指标常驻 healthz
    （/metrics 端点不存在，不新增路由）。"""
    from . import gateway_guard, wire_warmup
    return {"ok": True, "wire": wire_warmup.stats(),
            "gateway_guard": gateway_guard.stats()}


@router.get("/version")
def version():
    """RFC-001：桥独立版本端点（v1 Minor 新增，向后兼容）。"""
    from . import __version__
    from .config import load_bridge_id
    return envelope({
        "version": __version__,
        "api_version": "v1",
        "bridge_id": load_bridge_id(),
    })


@router.get("/server-info")
def server_info(request: Request):
    """ADR-REALM-v1 D1/M1（REALM-P1-6 扩展）：桥实例信息 + 能力广播。

    capability_auth 告知 app：设备 capability token 鉴权可用（audience=本桥），
    静态桥 token 过渡兼容期仍被接受（P1-1 档案收敛完成后关闭）。
    REALM-P2：附带本桥 host:backend 标识；设备请求另返回该设备可见主机清单。
    """
    from . import __version__, cap_token, devices
    from .config import load_bridge_id
    data = {
        "bridge_id": load_bridge_id(),
        "version": __version__,
        "api_version": "v1",
        "host_backend": devices.this_host_backend(),
        "capability_auth": {
            "supported": True,
            "audience": cap_token.audience(),
            "static_token_accepted": True,
        },
    }
    dev = authz.device_from_request(request)
    if dev is not None:
        data["visible_hosts"] = devices.visible_hosts(dev)
    return envelope(data)


@router.get("/meta")
def meta():
    return envelope({"server": "claude-bridge", "version": "0.1.0"})


@router.get("/info")
def info():
    """桥独立身份（P0）：bridge_id + backend + 版本。"""
    from .config import load_bridge_id
    return envelope({
        "bridge_id": load_bridge_id(),
        "backend": os.environ.get("BRIDGE_BACKEND", "claude"),
        "version": "0.1.0",
    })


@router.get("/audit")
def audit_query(limit: int = 50):
    """审计查询：最近 N 条（倒序）。"""
    from . import audit
    return envelope({"items": audit.recent(max(1, min(limit, 500)))})


@router.get("/config")
def get_config():
    """运行时配置（脱敏：key/token/secret 字段只回掩码）。"""
    from . import runtime_config
    return envelope(runtime_config.get_masked())


@router.patch("/config")
def patch_config(body: dict, request: Request):
    """白名单字段更新；文件锁+版本号防并发覆盖；写前备份 config.bak。"""
    from . import audit, runtime_config
    updates = dict(body or {})
    expected = request.query_params.get("expected_version")
    if expected is not None:
        try:
            updates["_expected_version"] = int(expected)
        except ValueError:
            return envelope({}, code=40001, msg="expected_version 必须是整数")
    new_cfg, err = runtime_config.patch(updates)
    actor, role = authz.actor_from_request(request)
    if err:
        audit.log_event(event="config_patch_rejected", actor=actor,
                        role=role.value, endpoint="PATCH /api/v1/config",
                        summary=err, status=403)
        return envelope({}, code=40300, msg=err)
    changed = ", ".join(k for k in updates if not k.startswith("_"))
    audit.log_event(event="config_patch", actor=actor, role=role.value,
                    endpoint="PATCH /api/v1/config",
                    summary=f"updated: {changed}", status=200)
    return envelope(new_cfg)


# ---- 联邦 P1：CLI 配置图形化（codex 先行）----

def _cli_config_write_guard(request: Request, endpoint: str):
    """写端点公共守卫：非写角色 → (响应, None)；通过 → (None, actor)。"""
    actor, role = authz.actor_from_request(request)
    if not role.allows_write():
        from . import audit
        audit.log_event(event="cli_config_write_rejected", actor=actor,
                        role=role.value, endpoint=endpoint,
                        summary="role not allowed to write", status=403)
        return JSONResponse(envelope({}, code=40300, msg="forbidden: read-only role"), 403), None
    return None, actor


def _mark_restart_pending():
    """配置已变更：busy 会话不杀，标 restart_pending 等空闲生效。"""
    from . import runtime_config
    if runtime_config.any_busy_session():
        runtime_config.set_flag("restart_pending", True)


@router.get("/cli-config")
def get_cli_config(
    backend: str | None = Query(None, description="后端名（推荐）"),
    backend_name: str | None = Query(None, description="后端名别名"),
):
    """CLI 配置字段树（脱敏）。Operator/Viewer 只读放行。

    E2-B1：按后端分派（codex / kimi / claude），并同时认 `backend` 与
    `backend_name`——此前只声明 `backend_name`，桌面端传 `backend` 被
    FastAPI 静默忽略，恒回落 codex（选 mac:kimi 看到 codex 的字段与取值）。
    """
    from . import cli_config
    name, err = cli_config.resolve_backend(backend, backend_name)
    if err:
        return JSONResponse(envelope({}, code=40001, msg=err), 400)
    if not cli_config.supported(name):
        return envelope({}, code=40001,
                        msg=f"unsupported backend: {name} "
                            f"(bridge backend={backend_build()})")
    # 本桥只服务自己那条后端：146:claude 桥读 ~/.codex/config.toml 是跨后端
    # 串台（9100 实测 ?backend=codex 返回了 codex 配置）。请求方与桥实际
    # 后端不一致时明确报错，由客户端按主机档案改派，绝不返回别人的配置。
    if name != backend_build():
        return envelope({}, code=40001,
                        msg=f"backend mismatch: requested={name} "
                            f"bridge backend={backend_build()}")
    return envelope({"backend": name, "config": cli_config.get_masked(name)})


def backend_build() -> str:
    from .backend import BACKEND
    return BACKEND


@router.patch("/cli-config")
def patch_cli_config(
    body: dict,
    request: Request,
    backend: str | None = Query(None, description="后端名（推荐）"),
    backend_name: str | None = Query(None, description="后端名别名"),
):
    """白名单 PATCH：含 key/token/secret 的路径 403；写前备份、原子替换、记审计。"""
    endpoint = "PATCH /api/v1/cli-config"
    from . import cli_config
    name, err = cli_config.resolve_backend(backend, backend_name)
    if err:
        return JSONResponse(envelope({}, code=40001, msg=err), 400)
    if not cli_config.supported(name):
        return envelope({}, code=40001,
                        msg=f"unsupported backend: {name} "
                            f"(bridge backend={backend_build()})")
    if name != backend_build():
        return envelope({}, code=40001,
                        msg=f"backend mismatch: requested={name} "
                            f"bridge backend={backend_build()}")
    deny, actor = _cli_config_write_guard(request, endpoint)
    if deny:
        return deny
    from . import audit
    new_cfg, err = cli_config.patch(dict(body or {}), name)
    if err.startswith("sensitive:") or err.startswith("not_allowed:"):
        audit.log_event(event="cli_config_patch_rejected", actor=actor,
                        role="owner", endpoint=endpoint, summary=err, status=403)
        return JSONResponse(envelope({}, code=40300, msg=err), 403)
    if err:
        return JSONResponse(envelope({}, code=40001, msg=err), 400)
    changed = ", ".join(sorted(body or {}))
    audit.log_event(event="cli_config_patch", actor=actor, role="owner",
                    endpoint=endpoint, summary=f"updated: {changed}", status=200)
    _mark_restart_pending()
    return envelope({"backend": name, "config": new_cfg})


@router.put("/cli-config/secrets/{key}")
async def put_cli_config_secret(key: str, request: Request):
    """密钥独立端点：body {value} → env/配置，只回 {configured:true}，永不回读明文。"""
    endpoint = f"PUT /api/v1/cli-config/secrets/{key}"
    deny, actor = _cli_config_write_guard(request, endpoint)
    if deny:
        return deny
    from . import audit, cli_config
    body = await request.json() if request.headers.get("content-length", "0") != "0" else {}
    value = body.get("value")
    if not isinstance(value, str) or not value:
        return JSONResponse(envelope({}, code=40001, msg="value must be non-empty string"), 400)
    try:
        cli_config.set_secret(key, value)
    except ValueError as e:
        audit.log_event(event="cli_config_secret_rejected", actor=actor,
                        role="owner", endpoint=endpoint, summary=str(e), status=400)
        return JSONResponse(envelope({}, code=40001, msg=str(e)), 400)
    audit.log_event(event="cli_config_secret_set", actor=actor, role="owner",
                    endpoint=endpoint, summary="configured (value not logged)",
                    status=200, key=key)
    _mark_restart_pending()
    return envelope({"configured": True})


def _settings_env() -> dict:
    try:
        return json.loads(Path(CLAUDE_SETTINGS).read_text()).get("env") or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _cli_native_models() -> list[dict]:
    """claude 后端 CLI 原生回落清单：从 settings.json env 还原（ANTHROPIC_*）。

    返回空列表代表「配置里没有可还原的模型」——对 claude 而言这是
    **清单为空但合法**（settings 可读只是没配模型键），不是后端不可用。"""
    env = _settings_env()
    base = urlparse(env.get("ANTHROPIC_BASE_URL", "")).hostname or "anthropic"
    provider = base.split(".")[1] if base.count(".") >= 2 else base  # api.kimi.com → kimi
    limit = jsonl_store.context_limit()
    seen: dict[str, dict] = {}

    def add(model: str, display: str = ""):
        if model and model not in seen:
            seen[model] = {
                "provider": provider,
                "model": model,
                "display_name": display or model,
                "max_context_size": limit,
            }

    # 主模型置顶：CLAUDE_BRIDGE_MAIN_MODEL（launchd 环境变量，各主机自配；
    # 如本机 wrapper 的 auto:cc-main）——env 里查不到 CLI 模型别名，不显式置顶的话
    # 列表会被 SUBAGENT/SMALL_FAST 占据，新会话默认落到错误模型
    main_model = os.environ.get("CLAUDE_BRIDGE_MAIN_MODEL", "")
    if main_model:
        add(main_model, "默认")
    add(env.get("ANTHROPIC_MODEL", ""), "默认")
    for k in ("ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
              "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL",
              "ANTHROPIC_SMALL_FAST_MODEL"):
        add(env.get(k, ""))
    # CLAUDE_CODE_SUBAGENT_MODEL 有意排除：subagent 专用模型，不应作为主对话选项
    return list(seen.values())


def _kimi_native_models() -> list[dict]:
    """kimi 后端 CLI 原生回落清单：kimi-code config.toml 的 [models] 键全量。

    键原文即 CLI 原生 model_id（含 kimi-code/ 前缀，如 kimi-code/k3、第三方
    unwalled/auto:kimi）——**不做裸名归一化**（与 CLI 原生字符串一致是产品
    硬要求，见 canonical_model_key 同源口径）。

    provider 取 model_id 的 `前缀/`（斜杠前段），无斜杠回落 `kimi`；
    max_context_size 用 jsonl_store.context_limit()；附 display_name。
    default_model 若在清单内置顶并标 display_name=「默认」（与 claude 主模型
    置顶口径一致）。清单为空但 [models] 表存在 → 空但合法。"""
    from . import kimi_sdk_config
    keys = kimi_sdk_config.kimi_declared_model_keys()
    if keys is None:
        # 不可用（文件缺失/解析失败/无 models 表）→ 后端没有原生清单能力
        return []
    limit = jsonl_store.context_limit()
    items: list[dict] = []
    seen: set[str] = set()

    def add(model: str, display: str = ""):
        if model and model not in seen:
            provider = model.partition("/")[0] if "/" in model else "kimi"
            seen.add(model)
            items.append({
                "provider": provider,
                "model": model,
                "display_name": display or model,
                "max_context_size": limit,
            })

    # 默认模型置顶（native config default_model；仅当它在声明键内才有意义）
    default = kimi_sdk_config.default_sdk_model(keys)
    if default:
        add(default, "默认")
    for k in keys:
        add(k)
    return items


async def _native_models_for(backend_name: str) -> list[dict]:
    """按当前后端分派 CLI 原生回落清单。list_models() 只调本函数。

    codex 走 async model/list；kimi 走 config.toml [models]；claude 及其他
    走 settings.json env 还原。

    空清单是合法结果，不代表「后端不可用」：kimi 配置缺失、claude 未配模型键
    都会得到空列表。**只在确实拿到清单且值不在其中时**才提示不可用——响应结构
    维持 `{"items": [...]}` 不变，判定交给消费方（客户端已按此口径处理）。"""
    if backend_name == "codex":
        return await backend.list_models()
    if backend_name == "kimi":
        return _kimi_native_models()
    return _cli_native_models()


@router.get("/models")
async def list_models():
    """合并清单（v1.6.0）：池（policy_mode 标注）+ 桥自报能力 + CLI 原生回落。

    - 池不可得（账本未配置/不可达）或空池/OPEN 未配置：以 CLI 原生
      清单为主（codex 走 model/list，claude/kimi 走 settings env）；
    - ALLOWLIST：池内 enabled allow 集优先展示并标 policy_mode；
      CLI 原生项仅在已通过策略校验（非 Deny 且在 allow 集）时并入；
    - OPEN 有 grants：Deny 项不下发，allow 与 CLI 原生项合并标注。
    池拉取失败静默回落原生清单——池策略拦执行前校验，不阻断模型发现。
    """
    import asyncio
    from . import model_pool_cache
    pol = await asyncio.to_thread(model_pool_cache.pool_policy)
    native = await _native_models_for(backend.provider_cls().name)

    if pol is None:
        # 池不可得：纯 CLI 原生清单（v1.5.1 之前现状）
        return envelope({"items": native})

    mode = pol["policy_mode"]
    allowed_set = set(pol["allowed"])
    denied_set = set(pol["denied"])
    limit = jsonl_store.context_limit()
    # 池条目展示名（catalog display_name；为空则回落模型名）。此前一律用
    # 模型名，账本里「Auto Kimi」这类人工别名到不了客户端下拉。
    names = {m.get("model_id"): m.get("display_name") or m.get("model_id")
             for m in (pol.get("models") or []) if isinstance(m, dict)}
    items: list[dict] = []
    seen: set[str] = set()
    # 1) 池 allow 清单（policy_mode 标注；Deny 名单不下发——app 无可选项）
    for model in pol["allowed"]:
        seen.add(model)
        items.append({"provider": backend.BACKEND, "model": model,
                      "display_name": names.get(model) or model,
                      "max_context_size": limit,
                      "policy_mode": mode, "pool": "allow"})
    # 2) 桥自报能力 + CLI 原生回落：OPEN 全并入（除 Deny）；
    #    ALLOWLIST 只并入已在 allow 集内的（池外模型不显示为可选项）。
    #    空池/OPEN 未配置时 allowed 为空 → 本循环即"以 CLI 原生清单为主"。
    for it in native:
        m = it.get("model") or ""
        if not m or m in seen or m in denied_set:
            continue
        if mode == "ALLOWLIST" and m not in allowed_set:
            continue
        seen.add(m)
        items.append(dict(it, policy_mode=mode, pool="cli_native"))
    return envelope({"items": items, "policy_mode": mode,
                     "policy_version": pol["policy_version"]})


@router.post("/workspaces")
async def create_workspace(request: Request):
    """登记一个新工作区（按主机目录）：把 cwd 写进桥配置 workspaces 清单，
    /workspaces 列表即包含它（session_count 可为 0）。客户端「新建到」选择器
    因此可以选到尚未有会话的目录，首次在此建会话时自动归入。
    body: {"path": "/abs/path"}（必须为绝对路径且目录已存在）"""
    from . import runtime_config
    from .config import SESSIONS_META_DIR
    try:
        body = await request.json()
    except Exception:
        body = {}
    path = (body or {}).get("path") or (body or {}).get("cwd") or ""
    path = str(path).strip()
    if not path.startswith("/") or not os.path.isdir(path):
        return envelope({}, code=40000, msg="路径必须是已存在的绝对路径")
    root = os.path.realpath(path)
    try:
        wss = list(runtime_config.get().get("workspaces") or [])
    except Exception:
        wss = []
    if root not in wss:
        wss.append(root)
        runtime_config.patch({"workspaces": wss})
    return envelope({"id": jsonl_store.workspace_id_of(root),
                     "name": os.path.basename(root.rstrip("/")) or root,
                     "root": root, "session_count": 0})

@router.get("/workspaces")
async def list_workspaces():
    """从会话 jsonl 聚合 distinct cwd（codex 时走 thread/list）。"""
    if backend.is_codex():
        return envelope({"items": await backend.list_workspaces()})
    from . import session_meta, workspace_scope
    from .config import WORKTREE_DIR
    counter: Counter[str] = Counter()
    agent_n = 0
    jsonl_ids: set[str] = set()
    for s in jsonl_store.list_sessions():
        jsonl_ids.add(s["id"])
        # 调度器派生的机器会话（owner_agent_id 标记）聚合到虚拟工作区，
        # 不再按 worktree 路径散成一堆十六进制工作区。meta 按桥目录分区，
        # 跨桥会话在本桥查不到 meta（2026-12-27 实测：9102 扫到 30 个
        # claude worktree 会话而 meta 全缺失）——再按路径形状兜底。
        if session_meta.get(s["id"]).get("owner_agent_id"):
            agent_n += 1
            continue
        if s["cwd"]:
            if workspace_scope.is_task_worktree(s["cwd"]):
                agent_n += 1
            else:
                counter[s["cwd"]] += 1
    # meta 全扫兜底：kimi 等后端没有 jsonl，owner 会话聚合到调度虚拟区；
    # FIX-20261121-8：非 owner 的 meta 会话（kimi 无 jsonl）cwd 也计入聚合，
    # 否则 kimi 桥 /workspaces 永远空列表（此前只扫 claude jsonl 的 cwd）
    for f in session_meta.SESSIONS_META_DIR.glob("*.json"):
        if f.stem in jsonl_ids:
            continue
        m = session_meta.get(f.stem)
        if m.get("owner_agent_id"):
            agent_n += 1
        elif m.get("cwd"):
            if workspace_scope.is_task_worktree(m["cwd"]):
                agent_n += 1
            else:
                counter[m["cwd"]] += 1
    try:
        from . import runtime_config as _rc
        for _w in (_rc.get().get("workspaces") or []):
            if isinstance(_w, str) and _w and _w not in counter:
                counter[_w] = 0
    except Exception:
        pass
    items = [
        {
            "id": jsonl_store.workspace_id_of(cwd),
            "name": Path(cwd).name or cwd,
            "root": cwd,
            "session_count": n,
        }
        for cwd, n in counter.most_common()
    ]
    if agent_n:
        items.insert(0, {"id": "__agent_dispatch__", "name": "🤖 调度任务",
                         "root": str(WORKTREE_DIR), "session_count": agent_n})
    return envelope({"items": items})


@router.post("/files")
async def upload_file(request: Request):
    """multipart 上传 → file_id。"""
    from . import filecache
    form = await request.form()
    f = form.get("file")
    if f is None:
        return envelope({}, code=40000, msg="missing file")
    data = await f.read()
    fid = filecache.save(data, getattr(f, "content_type", "") or "application/octet-stream")
    return envelope({"id": fid})


@router.get("/files/{file_id}")
def fetch_file(file_id: str):
    """原始二进制下载（app 直读 bytes，不走信封）。"""
    from fastapi.responses import Response
    from . import filecache
    try:
        data, mime = filecache.load(file_id)
    except FileNotFoundError:
        return Response(status_code=404)
    return Response(content=data, media_type=mime)
