"""codex app-server JSON-RPC stdio 客户端（NDJSON，异步）。"""
from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any, Awaitable, Callable


def codex_env() -> dict:
    """codex 需要 FREELLMAPI_API_KEY；从 ~/.zshrc 提取（用户的 codex 配置依赖它）。

    另：codex(rust/reqwest) 会读 macOS 系统代理（ClashX 127.0.0.1:7890），
    而 ClashX 不会路由 Tailscale 段（100.64.0.0/10）→ 502 Bad Gateway。
    必须用 NO_PROXY 把 Tailscale 段摘出代理（2026-09-11 实测）。
    """
    from .ledger_token import scrub_credentials_env
    env = scrub_credentials_env()  # 桥凭证不出桥（ChatGPT 供应链项）
    if "FREELLMAPI_API_KEY" not in env:
        try:
            for line in open(os.path.expanduser("~/.zshrc")):
                m = re.match(r"^export (FREELLMAPI_API_KEY)=(.+)$", line.strip())
                if m:
                    env[m.group(1)] = m.group(2).strip().strip('"').strip("'")
        except OSError:
            pass
    no_proxy = "100.64.0.0/10, 192.168.0.0/16, 127.0.0.1, localhost"
    env["NO_PROXY"] = no_proxy
    env["no_proxy"] = no_proxy
    return env


CODEX_BIN = os.environ.get("CODEX_BIN", "/usr/local/bin/codex")  # launchd 下 PATH 无 /usr/local/bin，必须绝对路径


class CodexRpc:
    """单长驻进程：codex app-server。call() 按 id 对答；通知派发给回调。"""

    def __init__(self):
        self.proc: asyncio.subprocess.Process | None = None
        self._id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self.on_notification: Callable[[str, dict], Awaitable[None]] | None = None
        # 服务器请求（method+id，需要 respond）：(rpc_id, method, params)
        self.on_server_request: Callable[[int, str, dict], Awaitable[None]] | None = None

    async def start(self) -> None:
        if self.proc and self.proc.returncode is None:
            return
        err = open("/tmp/codex-appserver-stderr.log", "ab")  # 排障期留 stderr
        self.proc = await asyncio.create_subprocess_exec(
            CODEX_BIN, "app-server",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=err, env=codex_env(),
            limit=16 * 1024 * 1024)  # 同 claude_proc：防单行超 64KB 默认上限炸读循环
        asyncio.create_task(self._reader())
        await self.call("initialize", {"clientInfo": {"name": "codex-bridge", "version": "0.1"}})

    async def call(self, method: str, params: dict | None = None) -> Any:
        assert self.proc and self.proc.stdin
        self._id += 1
        rid = self._id
        fut = asyncio.get_event_loop().create_future()
        self._pending[rid] = fut
        self.proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "id": rid, "method": method,
                         "params": params or {}}) + "\n").encode())
        await self.proc.stdin.drain()
        resp = await asyncio.wait_for(fut, 120)
        if "error" in resp:
            raise RuntimeError(f"{method}: {resp['error']}")
        return resp.get("result")

    async def respond(self, request_id: int, result: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n").encode())
        await self.proc.stdin.drain()

    async def _reader(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            async for line in self.proc.stdout:
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "method" in d:
                    if "id" in d and self.on_server_request:
                        asyncio.create_task(
                            self.on_server_request(d["id"], d["method"], d.get("params") or {}))
                    elif self.on_notification:
                        asyncio.create_task(
                            self.on_notification(d["method"], d.get("params") or {}))
                elif "id" in d:
                    fut = self._pending.pop(d["id"], None)
                    if fut and not fut.done():
                        fut.set_result(d)
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            leaked = self.proc
            self.proc = None
            if leaked and leaked.returncode is None:
                leaked.terminate()
                try:
                    await asyncio.wait_for(leaked.wait(), 5)
                except asyncio.TimeoutError:
                    leaked.kill()
