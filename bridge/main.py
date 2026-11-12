"""FastAPI 装配 + Bearer 鉴权。

启动：
    cd ~/kimi-mobile-app/bridge
    python3 -m venv .venv && .venv/bin/pip install -e .
    .venv/bin/uvicorn bridge.main:app --host 0.0.0.0 --port 9100
token 在 ~/.claude-bridge/token（首启自动生成，600）。
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import api_interact, api_misc, api_sessions, ws
from .config import ensure_dirs, load_token
from .registry import registry

app = FastAPI(title="claude-bridge")

TOKEN = load_token()
ensure_dirs()

_OPEN_PATHS = {"/api/v1/healthz"}


@app.on_event("startup")
async def _startup():
    registry.start_reaper()
    # 后台预热会话扫描缓存：首次启动/大量变更后，首个 /sessions /workspaces 请求
    # 不必等 16-31s 冷扫（app 侧 30s 超时直接报错）
    import asyncio
    from . import jsonl_store, worktree
    asyncio.create_task(asyncio.to_thread(jsonl_store.list_sessions))
    # E1：worktree 三方对账（meta × git × 文件系统），崩溃窗口恢复，报告进日志
    def _recover():
        report = worktree.recover()
        if report:
            import logging
            logging.getLogger("uvicorn").warning(
                "worktree recover: %s", "; ".join(report))
    asyncio.create_task(asyncio.to_thread(_recover))


@app.middleware("http")
async def bearer_auth(request: Request, call_next):
    path = request.url.path
    if path in _OPEN_PATHS or not path.startswith("/api/"):
        return await call_next(request)
    auth = request.headers.get("Authorization", "")
    if auth != f"Bearer {TOKEN}":
        # 调试 401：只记哈希和长度，不记 token 本体（排查手机端 token 不一致用）
        import hashlib, logging
        got = auth.removeprefix("Bearer ")
        logging.getLogger("uvicorn").warning(
            "401 auth mismatch: len=%d sha256=%s expect_len=%d expect_sha256=%s",
            len(got), hashlib.sha256(got.encode()).hexdigest()[:12],
            len(TOKEN), hashlib.sha256(TOKEN.encode()).hexdigest()[:12])
        return JSONResponse({"code": 40100, "msg": "unauthorized", "data": {}}, 401)
    return await call_next(request)


app.include_router(api_misc.router)
app.include_router(api_sessions.router)
app.include_router(api_interact.router)
app.include_router(ws.router)
