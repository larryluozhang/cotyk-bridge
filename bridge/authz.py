"""P0 权限中间件框架：角色三档 + Host/Origin 校验。

联邦模型：Realm 决定归属、Device 决定身份、Bridge 决定执行边界、Grant 决定授权。
本模块第一版只落两件事：
1. 角色框架（Owner/Operator/Viewer）与判定入口——当前映射层为"token 即 Owner"，
   P1 引入 ACL/Grant 时只需替换 actor_for_token，端点侧接口不变。
2. Host/Origin 校验：防浏览器跨域（CSRF）与 DNS rebinding。CLI 客户端
  （curl/httpx）无 Origin，不得以缺 Origin 拒绝；有 Origin 时其 host 必须
   落在 Host 白名单内。
"""
from __future__ import annotations

import logging
from enum import Enum
from urllib.parse import urlparse

from fastapi import Request
from fastapi.responses import JSONResponse

from .config import envelope

log = logging.getLogger("uvicorn")

# 默认 Host 白名单：本机回环 + tailscale 域（各主机可在 config.json 里追加 extra_hosts）
_DEFAULT_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
_TS_SUFFIX = ".ts.net"

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class Role(str, Enum):
    OWNER = "owner"      # 全权（当前 token 唯一档）
    OPERATOR = "operator"  # 可执行会话操作（P1 ACL）
    VIEWER = "viewer"    # 只读（P1 ACL）

    def allows_write(self) -> bool:
        return self in (Role.OWNER, Role.OPERATOR)


def actor_for_token(token: str) -> tuple[str, Role]:
    """token → (actor, role) 映射层。P1：换成 Grant/ACL 查表。

    现在只有桥 token 一把钥匙：匹配即 Owner，actor 标识 token 指纹（不落明文）。
    """
    import hashlib
    from .config import load_token
    if token and token == load_token():
        fp = hashlib.sha256(token.encode()).hexdigest()[:12]
        return f"token:{fp}", Role.OWNER
    return "anonymous", Role.VIEWER


def actor_from_request(request: Request) -> tuple[str, Role]:
    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
    return actor_for_token(token)


def host_allowed(host_header: str, extra: set[str] = frozenset()) -> bool:
    """校验 Host 头（含端口号，剥掉端口比对域名）。"""
    host = (host_header or "").strip().lower()
    if not host:
        return False
    if host.startswith("["):  # IPv6 字面量 [::1]:9100 → 括号内 + 可选尾端口
        host = host[1:].split("]", 1)[0]
    elif ":" in host:
        host = host.rsplit(":", 1)[0]
    if host in _DEFAULT_HOSTS or host in extra:
        return True
    return host.endswith(_TS_SUFFIX) and len(host) > len(_TS_SUFFIX)


def check_host_origin(request: Request, extra: set[str] = frozenset()) -> str:
    """返回空串表示通过；否则返回拒绝原因（供 403 与审计）。"""
    host_header = request.headers.get("host", "")
    if not host_allowed(host_header, extra):
        return f"host not allowed: {host_header!r}"
    origin = request.headers.get("origin", "")
    if origin:
        # 有 Origin 必须匹配 Host 白名单——防跨域 CSRF 与 DNS rebinding；
        # 无 Origin（CLI）直接放行
        origin_host = urlparse(origin).hostname or ""
        if not host_allowed(origin_host, extra):
            return f"origin not allowed: {origin!r}"
    return ""


def host_origin_middleware(extra_hosts_provider=None):
    """FastAPI http 中间件工厂：写方法（POST/PUT/PATCH/DELETE）做 Host/Origin 校验。

    extra_hosts_provider：返回额外白名单 host 集合的可调用（读 runtime config），
    异常时退回空集。
    """
    async def middleware(request: Request, call_next):
        if request.method in WRITE_METHODS and request.url.path.startswith("/api/"):
            extra = frozenset()
            if extra_hosts_provider:
                try:
                    extra = frozenset(extra_hosts_provider())
                except Exception:
                    extra = frozenset()
            reason = check_host_origin(request, extra)
            if reason:
                actor, role = actor_from_request(request)
                from . import audit
                audit.log_event(
                    event="host_origin_rejected", actor=actor, role=role.value,
                    endpoint=f"{request.method} {request.url.path}",
                    summary=reason, status=403)
                log.warning("403 host/origin rejected: %s %s (%s)",
                            request.method, request.url.path, reason)
                return JSONResponse(
                    envelope({}, code=40300, msg=f"forbidden: {reason}"), 403)
        return await call_next(request)
    return middleware
