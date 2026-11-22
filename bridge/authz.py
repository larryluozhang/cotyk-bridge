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

    @property
    def rank(self) -> int:
        return {"viewer": 0, "operator": 1, "owner": 2}[self.value]


def actor_for_token(token: str) -> tuple[str, Role]:
    """桥 token → (actor, role)。兼容期保留：Bearer 桥 token 视为 Owner。"""
    import hashlib
    from .config import load_token
    if token and token == load_token():
        fp = hashlib.sha256(token.encode()).hexdigest()[:12]
        return f"token:{fp}", Role.OWNER
    return "anonymous", Role.VIEWER


def actor_for_device_token(token: str) -> tuple[str, Role] | None:
    """设备 token → (actor, role)；无效/已吊销返回 None（调用方给 401）。"""
    if not token:
        return None
    from . import devices
    dev = devices.find_device_by_token(token)
    if dev is None or dev.get("status") != "active":
        return None
    devices.touch_device(dev["device_id"])
    try:
        role = Role(dev.get("role", "viewer"))
    except ValueError:
        role = Role.VIEWER
    return f"device:{dev['device_id'][:12]}", role


def actor_from_request(request: Request) -> tuple[str, Role]:
    """解析请求身份：X-Device-Key → Bearer 设备 capability token → Bearer 桥 token。

    REALM-P1-6：capability token 验签优先（客户端不再维护桥 token），
    静态桥 token 过渡兼容双验（P1-1 档案收敛完成前原样保留）。
    """
    device_token = request.headers.get("X-Device-Key", "")
    result = actor_for_device_token(device_token)
    if result is not None:
        return result
    payload = capability_payload_from_request(request)
    if payload is not None:
        return actor_for_capability(payload)
    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
    return actor_for_token(token)


def capability_payload_from_request(request: Request) -> dict | None:
    """Bearer 设备 capability token 验签（REALM-P1-6）；失败/非该类 token 返回 None。

    结果缓存进 request.state（每请求只验一次）。校验链与失败语义见
    cap_token.verify——任何失败都回退静态 token 双验路径，不在此审计噪音。
    """
    cached = getattr(request.state, "_cap_payload_checked", False) \
        if hasattr(request, "state") else False
    if cached:
        return getattr(request.state, "_cap_payload", None)
    if hasattr(request, "state"):
        request.state._cap_payload_checked = True
        request.state._cap_payload = None
    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
    if token and token.count(".") == 2:
        from .config import load_token
        if token != load_token():  # 静态桥 token 不走验签（双验兼容期）
            from . import cap_token
            try:
                payload = cap_token.verify(token)
            except cap_token.CapabilityTokenError:
                payload = None
            if hasattr(request, "state"):
                request.state._cap_payload = payload
    if hasattr(request, "state"):
        return request.state._cap_payload
    return None


def actor_for_capability(payload: dict) -> tuple[str, Role]:
    """capability token payload → (actor, role)；role 由账本签发（D3 服务端真源）。"""
    from . import cap_token
    try:
        return f"device:{str(payload.get('sub', ''))[:12]}", Role(cap_token.role_of(payload))
    except ValueError:
        return f"device:{str(payload.get('sub', ''))[:12]}", Role.VIEWER


def request_authenticated(request: Request) -> bool:
    """是否携带有效凭证（设备 token 或 Bearer 桥 token）。"""
    actor, role = actor_from_request(request)
    return actor != "anonymous"


def device_from_request(request: Request) -> dict | None:
    """解析请求中的设备记录（X-Device-Key 有效时）；无效返回 None。"""
    token = request.headers.get("X-Device-Key", "")
    if not token:
        return None
    from . import devices
    dev = devices.find_device_by_token(token)
    if dev is None or dev.get("status") != "active":
        return None
    return dev


def current_backend() -> str:
    from . import backend
    return backend.BACKEND


# ---- 三角色 ACL：路径 → 最低角色（中间件统一执行，不在端点散写） ----

# 写方法打在这些前缀上要求 Owner：config 写 / secrets / 设备管理 / 发起配对
_OWNER_WRITE_PREFIXES = (
    "/api/v1/config", "/api/v1/cli-config",
    "/api/v1/devices", "/api/v1/pairing/start",
    "/api/v1/grants",  # P3：grant 管理本身不下放
)
# 无需凭证即可访问（一次性配对完成：设备此时还没有 token；healthz 探活）
_OPEN_AUTH_PATHS = {"/api/v1/healthz", "/api/v1/pairing/complete"}


def required_role(method: str, path: str) -> Role | None:
    """返回该请求需要的最低角色；None 表示无需鉴权（开放路径）。

    规则：会话创建/会话操作/文件上传等写 → Operator 及以上；
    config 写/secrets/设备管理/配对发起 → Owner；只读 → Viewer。
    """
    if path in _OPEN_AUTH_PATHS:
        return None
    if path.startswith("/api/v1/grants"):
        return Role.OWNER  # 读写均 Owner：grant 表不暴露给团队其他成员
    if method not in WRITE_METHODS:
        return Role.VIEWER
    if path.startswith(_OWNER_WRITE_PREFIXES):
        return Role.OWNER
    return Role.OPERATOR


# Owner 专属写前缀 → 设备可用显式 capability 换取放行（P3 grant 细粒度）
_OWNER_WRITE_CAPABILITIES = (
    ("/api/v1/cli-config/secrets", "secrets.write"),
    ("/api/v1/cli-config", "config.write"),
    ("/api/v1/config", "config.write"),
    ("/api/v1/devices", "devices.manage"),
    ("/api/v1/pairing/start", "devices.manage"),
    ("/api/v1/grants", None),  # grants 管理本身不可下放：仅 Owner（Bearer 桥 token）
)


def required_capability(method: str, path: str) -> str | None:
    """Owner 专属写端点对应的 capability 名；None 表示不可用 capability 放行。"""
    if method not in WRITE_METHODS:
        return None
    for prefix, cap in _OWNER_WRITE_CAPABILITIES:
        if path.startswith(prefix):
            return cap
    return None


def _deny(request: Request, actor: str, role: Role, reason: str) -> JSONResponse:
    from . import audit
    audit.log_event(event="acl_denied", actor=actor, role=role.value,
                    endpoint=f"{request.method} {request.url.path}",
                    summary=reason, status=403)
    return JSONResponse(envelope({}, code=40300, msg=f"forbidden: {reason}"), 403)


def check_permission(request: Request) -> JSONResponse | None:
    """角色 + grant 强制执行：未认证 401，不足 403（含审计）。通过返回 None。

    解析链：device → member → grant → capability。
    - Bearer 桥 token / Owner 设备：P1b 三角色判定（全权）；
    - 设备有 device 级 grant：由 grants 裁决——本后端内的 grant 角色 + 显式
      capability；未授权后端一律 403（跨 backend 隔离）；
    - 设备无 grant：回退 devices.json 三角色（P1b 兼容）。
    """
    need = required_role(request.method, request.url.path)
    if need is None:
        return None
    actor, role = actor_from_request(request)
    if actor == "anonymous":
        return JSONResponse({"code": 40100, "msg": "unauthorized", "data": {}}, 401)
    payload = capability_payload_from_request(request)
    if payload is not None:
        # REALM-P1-6：capability token actor——scopes 即账本签发授权真相（D3）
        if role is Role.OWNER:
            return None
        if request.url.path.startswith("/api/v1/grants"):
            # grant 表管理不下放：capability token 即便 owner 角色也不可读写
            return _deny(request, actor, role, "grants management is owner-only")
        cap = required_capability(request.method, request.url.path)
        if cap is not None:
            if cap in (payload.get("scopes") or []):
                return None
            return _deny(request, actor, role,
                         f"requires capability {cap!r} or owner")
        if role.rank >= need.rank:
            return None
        return _deny(request, actor, role, f"requires {need.value} role")
    if role is Role.OWNER:  # Bearer 桥 token 兼容期全权
        return None
    dev = device_from_request(request)
    if dev is None or dev.get("role") == "owner":
        if role.rank >= need.rank:
            return None
        return _deny(request, actor, role, f"requires {need.value} role")
    # REALM-P2 主机授权矩阵：非 Owner 设备 token 访问 allowed_hosts 清单外主机 → 403
    from . import devices as devices_mod
    hb = devices_mod.this_host_backend()
    if not devices_mod.host_allowed_for_device(dev, hb):
        return _deny(request, actor, role,
                     f"host {hb!r} not in device allowed_hosts")
    # 非 Owner 设备：走 grant 裁决
    from . import grants as grants_mod
    az = grants_mod.effective_authz(dev["device_id"], current_backend())
    if az is not None:
        if az["role"] is None:
            return _deny(request, actor, role,
                         f"no grant for backend {current_backend()!r}")
        if request.url.path.startswith("/api/v1/grants"):
            # grant 表管理不下放：grant 设备即便后端内 owner 角色也不可读写
            return _deny(request, actor, role, "grants management is owner-only")
        cap = required_capability(request.method, request.url.path)
        if cap is not None:
            if cap in az["capabilities"]:
                return None
            return _deny(request, actor, role, f"requires capability {cap!r} or owner")
        az_role = Role(az["role"])
        if az_role.rank >= need.rank:
            return None
        return _deny(request, actor, role, f"requires {need.value} role")
    # 无 grant：回退 P1b 三角色
    if role.rank >= need.rank:
        return None
    return _deny(request, actor, role, f"requires {need.value} role")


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
