"""FastAPI 装配 + Bearer 鉴权。

启动：
    cd ~/kimi-mobile-app/bridge
    python3 -m venv .venv && .venv/bin/pip install -e .
    .venv/bin/uvicorn bridge.main:app --host 0.0.0.0 --port 9100
token 在 ~/.claude-bridge/token（首启自动生成，600）。
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware

from . import api_devices, api_executions, api_extensions, api_grants, api_interactions, api_interact, api_misc, api_native_events, api_sessions, authz, ws
from .config import ensure_dirs, load_token
from .mdns_discovery import advertiser
from .registry import registry

app = FastAPI(title="claude-bridge")
# 2026-11-29 手机端加载根治：turns 单页 2.9MB JSON，gzip 后 ~0.4MB——
# tailscale 中继下手机 30s 读超时的直接解法（OkHttp/浏览器透明解压）
app.add_middleware(GZipMiddleware, minimum_size=1024)

TOKEN = load_token()
ensure_dirs()


def _extra_hosts() -> set[str]:
    from . import runtime_config
    return set(runtime_config.extra_hosts())


# P0 安全地基：写方法 Host/Origin 校验（403 + 审计），后注册=外层先跑
app.middleware("http")(authz.host_origin_middleware(_extra_hosts))


@app.middleware("http")
async def write_audit(request: Request, call_next):
    """成功写操作落审计（actor/端点/状态码）；被 403 拒绝的写请求在 host_origin 中间件里记。"""
    response = await call_next(request)
    if (request.method in authz.WRITE_METHODS
            and request.url.path.startswith("/api/") and response.status_code < 400):
        from . import audit
        actor, role = authz.actor_from_request(request)
        audit.log_event(event="write", actor=actor, role=role.value,
                        endpoint=f"{request.method} {request.url.path}",
                        summary="", status=response.status_code)
    return response


@app.on_event("startup")
async def _startup():
    registry.start_reaper()
    # 凭证文件 0600 复核（M4 桥凭证纪律：偏宽即收紧并审计，不记内容）
    from . import ledger_token
    ledger_token.audit_credential_files_once()
    # Managed Exec：桥重启恢复（running → relink / lost）+ 无输出超时哨兵
    from . import execution_registry
    execution_registry.registry.recover()
    execution_registry.registry.start_reaper()
    # 联邦 P4：mDNS 局域网发现广播（默认关；config 显式开启才广播，纯发现零授权权力）
    advertiser.start()
    # 后台预热会话扫描缓存：首次启动/大量变更后，首个 /sessions /workspaces 请求
    # 不必等 16-31s 冷扫（app 侧 30s 超时直接报错）
    import asyncio
    from . import jsonl_store, worktree
    asyncio.create_task(asyncio.to_thread(jsonl_store.list_sessions))
    # native wire 解析缓存预热：后台线程按 wire mtime 倒序预扫最近 N 个
    # 会话（磁盘持久化命中则免冷扫），桥重启后首个 /messages 不再 12s 冷扫
    from . import wire_warmup
    wire_warmup.start_background()
    # E1：worktree 三方对账（meta × git × 文件系统），崩溃窗口恢复，报告进日志
    def _recover():
        report = worktree.recover()
        if report:
            import logging
            logging.getLogger("uvicorn").warning(
                "worktree recover: %s", "; ".join(report))
    asyncio.create_task(asyncio.to_thread(_recover))
    # kimi-native-watcher-01：native 会话忙闲 watcher——原生 activity 翻面
    # 合成与 claude 同款 WS work_changed 推送（app 目录徽章实时翻面）。
    # 仅 backend.is_kimi() 时启动，其余后端零行为变化。
    from . import kimi_native_watcher
    kimi_native_watcher.start()
    # native-turn-events-01（2026-12-24）：native 会话主 wire 的 turn 终态广播——
    # 原生 CLI 失败/重试期间 prompt 一直 running，客户端只能干转圈；本 watcher
    # 把 step.end error / turn.ended failed 翻成 llm.failed / turn.upsert 下发。
    from . import native_turn_events
    native_turn_events.start()
    # Wave 2A：Kimi 原生新协议 WS 常驻订阅（后台 task 异步连接，不阻塞 startup）
    from . import backend
    if backend.is_kimi():
        asyncio.create_task(_start_kimi_native_ws_safe())
    # 模型池缓存+runner 能力上报（pool-ledger）：配置了账本（COTYK_LEDGER_URL）
    # 才启动后台线程（60s 刷新 + 启动/每日能力上报）；未配置零行为变化
    from . import model_pool_cache
    model_pool_cache.start_background()
    # 凭证控制面 B 期：后台线程启动即 sync 拉取本桥授权凭证（codex/kimi
    # 配置落地 + claude spawn env），之后每 5 分钟一次；未配置账本零行为
    from . import cred_sync
    cred_sync.start_background()
    # compact-operation P0（Wave 1）：桥重启恢复未终结 compact operation。
    # 无可靠证据 → unknown（绝不假成功），accepted 未起跑 → failed(interrupted)。
    from . import operation_manager
    asyncio.create_task(_recover_operations())


async def _recover_operations():
    from . import operation_manager
    try:
        await operation_manager.op_manager.recover_on_startup(
            _recover_one_compact)
    except Exception:
        import logging
        logging.getLogger("uvicorn").exception("compact operation recovery failed")


async def _start_kimi_native_ws_safe():
    try:
        from . import kimi_native_ws
        kimi_native_ws.start()
    except Exception:
        import logging
        logging.getLogger("uvicorn").warning(
            "kimi native ws start failed; compact falls back to wire",
            exc_info=True)


def _recover_one_compact(record: dict):
    """桥启动恢复：native 结合 WS 缓存与 wire offset0 续读；其余无证据返回 None。"""
    meta = record.get("meta") or {}
    if meta.get("driver") == "kimi-native":
        from . import compact_drivers
        return compact_drivers.recover_kimi_native_compact(record)
    return None


@app.on_event("shutdown")
async def _shutdown():
    from . import operation_manager
    await operation_manager.op_manager.shutdown()
    from . import kimi_native_watcher
    await kimi_native_watcher.stop()
    from . import native_turn_events
    await native_turn_events.stop()
    try:
        from . import kimi_native_ws
        await kimi_native_ws.stop()
    except Exception:
        import logging
        logging.getLogger("uvicorn").warning(
            "kimi native ws stop failed", exc_info=True)
    advertiser.stop()


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """P1 三角色强制执行：X-Device-Key 设备 token 优先，Bearer 桥 token 兼容期视为 Owner。

    鉴权与角色检查统一在 authz.check_permission（401 未认证 / 403 角色不足），
    不在端点散写 if。
    """
    path = request.url.path
    if path.startswith("/api/"):
        denied = authz.check_permission(request)
        if denied is not None:
            if denied.status_code == 401:
                import hashlib, logging
                got = request.headers.get("X-Device-Key", "") or \
                    request.headers.get("Authorization", "").removeprefix("Bearer ")
                logging.getLogger("uvicorn").warning(
                    "401 auth mismatch: len=%d sha256=%s",
                    len(got), hashlib.sha256(got.encode()).hexdigest()[:12])
            return denied
    return await call_next(request)


app.include_router(api_executions.router)
app.include_router(api_misc.router)
app.include_router(api_devices.router)
app.include_router(api_grants.router)
app.include_router(api_sessions.router)
app.include_router(api_interact.router)
app.include_router(api_interactions.router)
app.include_router(api_native_events.router)
app.include_router(api_extensions.router)
app.include_router(ws.router)
