"""healthz / models / workspaces / meta 端点。"""
from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter, Request

from . import authz, backend, jsonl_store
from .config import CLAUDE_SETTINGS, envelope

router = APIRouter(prefix="/api/v1")


@router.get("/healthz")
def healthz():
    return {"ok": True}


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


def _settings_env() -> dict:
    try:
        return json.loads(Path(CLAUDE_SETTINGS).read_text()).get("env") or {}
    except (OSError, json.JSONDecodeError):
        return {}


@router.get("/models")
async def list_models():
    """从 settings.json env 还原模型列表（codex 时走 model/list）。"""
    if backend.is_codex():
        return envelope({"items": await backend.list_models()})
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
    return envelope({"items": list(seen.values())})


@router.get("/workspaces")
async def list_workspaces():
    """从会话 jsonl 聚合 distinct cwd（codex 时走 thread/list）。"""
    if backend.is_codex():
        return envelope({"items": await backend.list_workspaces()})
    from . import session_meta
    from .config import WORKTREE_DIR
    counter: Counter[str] = Counter()
    agent_n = 0
    jsonl_ids: set[str] = set()
    for s in jsonl_store.list_sessions():
        jsonl_ids.add(s["id"])
        # 调度器派生的机器会话（owner_agent_id 标记）聚合到虚拟工作区，
        # 不再按 worktree 路径散成一堆十六进制工作区
        if session_meta.get(s["id"]).get("owner_agent_id"):
            agent_n += 1
            continue
        if s["cwd"]:
            counter[s["cwd"]] += 1
    # meta 全扫兜底：kimi 等后端没有 jsonl，owner 会话只存在于 SESSIONS_META_DIR
    for f in session_meta.SESSIONS_META_DIR.glob("*.json"):
        if f.stem in jsonl_ids:
            continue
        if session_meta.get(f.stem).get("owner_agent_id"):
            agent_n += 1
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
