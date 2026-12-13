"""[DEPRECATED] Kimi provider：ACP 协议（kimi acp 子进程）↔ Provider 接口适配。

DEPRECATED 2026-11-24：随 kimi_backend.py 一并保留为 acp 回退路径，新 provider
能力以 kimi_sdk_backend.py 为准；删除计划见 docs/kimi-sdk-bridge.md §4。

ACP = Agent Client Protocol（JSON-RPC over stdio）。kimi CLI 原生支持
`kimi acp`，无需代理层（此前 acpx 路线的 mac-kimi-acp-proxy 四层补丁
在此由 provider 直接消化：cwd 钉死/权限自动批准/会话生命周期）。

v1 边界：不做流式翻译（app 消息历史暂空，kimi 侧自存 transcript）；
manual 权限模式经 bridge 标准审批通道（pending_approvals）走 app。

协议事实（2026-11-18 主控实证 + 工人复核，kimi-code CLI 2.3.2 ACP 握手实测）：
1. mid-turn session/prompt 被拒：{"code":-32600, "message":"Invalid request:
   another turn is already in progress", "data":{"code":"turn.agent_busy"}}，
   无 queued/inject 语义；
2. 无 session/cancel：kimi 返回 "Method not found: session/cancel"
   （ACP 规范有此方法，kimi 未实现）→ "cancel+续跑" 降级方案不可行；
3. capabilities：loadSession:true，session list/resume/close/delete/fork；
   无 cancel / steer / inject；
4. session/load 跨进程重启可用（实验：new→terminate→respawn→load→prompt，
   两轮 prompt 落同一会话 wire.jsonl turnId 0/1，记忆连续）——
   为后续"立即执行"重启续跑留路（本轮不实现，无 API 面）。
→ steering 采用诚实排队语义（见 kimi_backend.KimiSession.steer）。
"""
from __future__ import annotations

import asyncio
import json
import uuid

from .base import Provider, ProviderCapabilities, register


@register
class KimiProvider(Provider):
    """v1 smoke passed 2026-11-13（ third backend live ）"""

    name = "kimi"
    capabilities = ProviderCapabilities(
        external_cwd=True,
        native_worktree=False,
        git_metadata_write="shell_available",
        steering=True,   # 排队注入：turn 结束自动续发（协议无 mid-turn/cancel）
        fork=False,
        undo=False,
        session_resume_requires_validation=True,   # --add-dir 持久化越界坑（E1c）
        additional_workspace_roots=False,
        cli_config=True,
    )

    def config_path(self):
        """kimi CLI 配置：kimi_sdk_config.native_config_file()
        （KIMI_CODE_CONFIG 优先，缺省 ~/.kimi-code/config.toml）。"""
        from .. import kimi_sdk_config
        return kimi_sdk_config.native_config_file()

    def config_supported(self) -> bool:
        return True

    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.acp_session_id: str = ""
        self._id: int = 0
        self._reader_task: asyncio.Task | None = None
        # 完成/权限等待用的 future（read loop 填充）
        self._turn_done: asyncio.Future | None = None
        self._perm_fut: asyncio.Future | None = None
        # 由 KimiSession 注入的回调（manual 审批走 bridge 标准通道）
        self.on_permission_request = None   # async fn(tool_name, input, rid) -> dict
        self.on_assistant_message = None    # fn(text: str) -> None（ACP 正文落盘）

    # ---------- ACP 基础 ----------
    def _next_id(self) -> int:
        self._id += 1
        return self._id

    async def _send_req(self, method: str, params: dict) -> dict:
        assert self.proc and self.proc.stdin
        rid = self._next_id()
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[rid] = fut
        self.proc.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": rid, "method": method,
             "params": params}, ensure_ascii=False).encode() + b"\n")
        await self.proc.stdin.drain()
        return await fut

    async def _send_resp(self, rid, result) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": rid, "result": result},
            ensure_ascii=False).encode() + b"\n")
        await self.proc.stdin.drain()

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            async for line in self.proc.stdout:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "id" in ev and ("result" in ev or "error" in ev):
                    fut = self._pending.pop(ev["id"], None)
                    if fut and not fut.done():
                        fut.set_result(ev)
                    continue
                method = ev.get("method") or ""
                params = ev.get("params") or {}
                if method == "session/request_permission":
                    asyncio.create_task(self._handle_permission(ev))
                elif method == "session/update":
                    upd = (ev.get("params") or {}).get("update") or {}
                    if upd.get("sessionUpdate") == "agent_message_chunk":
                        c = upd.get("content") or {}
                        if c.get("type") == "text" and c.get("text"):
                            self._assistant_parts.append(c["text"])
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            for f in self._pending.values():
                if not f.done():
                    f.set_exception(ConnectionError("kimi acp 进程退出"))
            if self._turn_done and not self._turn_done.done():
                self._turn_done.set_exception(
                    ConnectionError("kimi acp 进程退出"))

    async def _handle_permission(self, ev: dict) -> None:
        rid = ev.get("id")
        req = (ev.get("params") or {}).get("request") or {}
        if self.on_permission_request is not None:
            decision = await self.on_permission_request(
                req.get("tool_name", ""), req.get("input") or {}, rid)
            if decision is not None:          # None = 走默认放行
                await self._send_resp(rid, decision)
                return
        # 默认/放权：永远批准（格式经 acpx 实战验证）
        await self._send_resp(rid, {"outcome": {
            "outcome": "selected", "optionId": "approve_always"}})

    # ---------- Provider 接口 ----------
    async def spawn(self, session_id, cwd, model, permission_mode,
                    resume_id: str = "") -> None:
        self._pending: dict[int, asyncio.Future] = {}
        # FIX-9102C(2026-11-20)：ACP 模式 CLI 不把 assistant 落 wire.jsonl，
        # 正文只经 session/update 的 agent_message_chunk 流出——收集后回调落盘。
        self._assistant_parts: list[str] = []
        from ..ledger_token import scrub_credentials_env
        self.proc = await asyncio.create_subprocess_exec(
            "kimi", "acp", cwd=cwd, env=scrub_credentials_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
        self._reader_task = asyncio.create_task(self._read_loop())
        await self._send_req("initialize", {
            "protocolVersion": 1, "clientCapabilities": {}})
        self.proc.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "method": "notifications/initialized",
             "params": {}}).encode() + b"\n")
        await self.proc.stdin.drain()
        if resume_id:
            # FIX-9102R：kimi CLI 每 turn 后自退，bridge 重起进程必须经
            # session/load 接续旧 CLI 会话，否则上下文清零（Canary C5 实证）。
            r = await self._send_req(
                "session/load", {"sessionId": resume_id, "cwd": cwd})
            if not r.get("error"):
                self.acp_session_id = resume_id
            else:
                resume_id = ""
        if not resume_id:
            r = await self._send_req("session/new",
                                     {"cwd": cwd, "mcpServers": {}})
            self.acp_session_id = (r.get("result") or {}).get("sessionId") or ""
        # FIX-9102M：ACP 模式无视 config.toml/KIMI_MODEL，默认恒 k3（上游缺口）。
        # 官方自定义方法 session/set_model（实测 modelId 参数）显式选模型。
        if self.acp_session_id:
            m = (model or "").strip() or "kimi-code/kimi-for-coding"
            try:
                await self._send_req("session/set_model", {
                    "sessionId": self.acp_session_id, "modelId": m})
            except Exception:
                pass

    async def send(self, content) -> str:
        """content: [{"type":"text","text":...}] → running/queued。"""
        text = "\n".join(b.get("text", "") for b in content
                         if b.get("type") == "text")
        # FIX(2026-11-20 mac:9101 canary)：session/prompt 的响应对应 _pending[rid]
        # （read loop 第一分支按 id 分发），_turn_done 从不被置位 → 每个 turn
        # 永久挂起。prompt 响应即 turn 终态，直接 await _send_req。
        r = await self._send_req("session/prompt", {
            "sessionId": self.acp_session_id,
            "prompt": [{"type": "text", "text": text}]})
        body = "".join(self._assistant_parts).strip()
        self._assistant_parts = []
        if body and self.on_assistant_message is not None:
            try:
                self.on_assistant_message(body)
            except Exception:
                pass                       # 落盘失败不阻断 turn
        err = r.get("error")
        if err:
            raise RuntimeError(f"ACP turn failed: {err}")
        return (r.get("result") or {}).get("stopReason") or "end_turn"

    async def stop(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.proc = None
