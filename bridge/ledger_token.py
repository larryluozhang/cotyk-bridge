"""ADR-REALM-v1 M4 桥侧：bootstrap 凭证 → 短期 capability token 换发与自动轮换。

账本端点（p1-ledger 已落地）：POST {ledger}/api/v1/bridges/{route}/token:refresh
—— 桥持当前凭证（静态 token 或上一枚短 token）换 TTL≤900s 的 Ed25519 短
token；静态 token 在服务端并存窗口内持续有效，直到审计旧 token 调用归零后
管理台吊销。桥身份 route = bridge_registry.bridge_id（缺省 = load_bridge_id()，
env COTYK_LEDGER_BRIDGE_ROUTE 覆盖）。

行为契约：
- 桥启动/运行时持 bootstrap 凭证（config.json ledger_bootstrap_token → 回落
  ~/.claude-bridge/token 静态现状），首次对账本调用即经 token:refresh 换发；
- 之后对账本调用一律经 ledger_headers() 持短期 token（scope 白名单恒定
  BRIDGE_HOST_CAPABILITIES 四项，账本侧同样钉死）；
- 自动轮换：剩余寿命 < 1/3 TTL（按上次签发 expires_in 计）即主动刷新；
  刷新失败固定退避重试（默认 30s），期间旧 token 在并存窗口内继续可用
  （不断联），超过并存宽限（默认 10min）才回落 bootstrap 凭证；
- 兼容期：账本未开 M4（refresh 404）→ 回落 bootstrap 静态 token 现状，
  不炸；404 状态缓存 5min 后自动重探，账本升级无需重启桥。

凭证纪律：token 永不落日志/审计；宿主凭证文件（~/.claude-bridge/token 等）
0600 由 config.load_token / host_token._atomic_write_json 保证，本模块只读。
子进程（CLI agent）环境不继承桥凭证——scrub_credentials_env() 供所有 spawn
点调用（ChatGPT 供应链项）。
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import BRIDGE_ID_FILE, DATA_DIR, TOKEN_FILE
from . import audit

# 轮换/退避参数（模块常量，测试可 monkeypatch）
REFRESH_AHEAD_RATIO = 1.0 / 3.0   # 剩余寿命 < 1/3 TTL 主动刷新
DEFAULT_TTL_SECONDS = 900         # 账本上限 MAX_TTL_SECONDS=900
RETRY_BACKOFF_SECONDS = 30.0      # 刷新失败固定退避（不熔断、不炸调用方）
COEXIST_GRACE_SECONDS = 600.0     # 旧短 token 过期后并存窗口宽限（服务端并存）
UNSUPPORTED_CACHE_SECONDS = 300.0  # refresh 404（账本未开 M4）状态缓存后重探
REFRESH_TIMEOUT_SECONDS = 10.0

# 子进程 env scrub（ChatGPT 供应链项）：精确命中 + 片段命中
_SCRUB_EXACT = {"WIRE_ACTIVITY_WEBHOOK_URL", "COTYK_REALM_PUBKEY"}
_SCRUB_FRAGMENTS = ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL",
                    "PRIVATE_KEY", "API_KEY", "APIKEY")


def scrub_credentials_env(env: dict | None = None) -> dict:
    """剔除桥凭证类环境变量（CLI agent 子进程不得继承桥凭证）。

    覆盖：COTYK_* 全族（ledger/realm 桥侧配置）、CLAUDE_BRIDGE_TOKEN
    （静态凭证）、以及任何名字含 TOKEN/SECRET/PASSWORD/CREDENTIAL/
    PRIVATE_KEY/API_KEY/APIKEY 的变量。FREELLMAPI_API_KEY 等 CLI 自身
    依赖的 key 由 codex_env() 在 scrub 后重新注入（非桥凭证）。
    """
    env = dict(os.environ if env is None else env)
    out = {}
    for k, v in env.items():
        ku = k.upper()
        if ku in _SCRUB_EXACT or ku.startswith("COTYK_"):
            continue
        if any(f in ku for f in _SCRUB_FRAGMENTS):
            continue
        out[k] = v
    return out


def audit_credential_files_once() -> None:
    """启动时复核凭证文件 0600；偏宽即 chmod 收紧并审计（不记内容）。"""
    for path in (TOKEN_FILE, BRIDGE_ID_FILE,
                 DATA_DIR.parent / "host_ed25519.json"):
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            continue
        if mode != 0o600:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            audit.log_event(event="credential_file_perm_fixed",
                            summary=f"{path.name} mode {oct(mode)}->0o600",
                            status=0)


class LedgerTokenError(Exception):
    """token:refresh 调用失败（kind: http/unsupported/network/bad_payload）。"""

    def __init__(self, message: str, *, kind: str = "network",
                 status: int = 0):
        super().__init__(message)
        self.kind = kind
        self.status = status


def _bridge_route() -> str:
    """桥在账本 bridge_registry 的路由名（缺省 = bridge uuid）。"""
    route = os.environ.get("COTYK_LEDGER_BRIDGE_ROUTE", "").strip()
    if route:
        return route
    try:
        return BRIDGE_ID_FILE.read_text().strip() or "default"
    except OSError:
        return "default"


def _bootstrap_token() -> str:
    """bootstrap 凭证：config.json ledger_bootstrap_token → 静态 token 现状。"""
    try:
        from .runtime_config import _load_unlocked  # 内部读径：脱敏前的原文
        tok = str(_load_unlocked().get("ledger_bootstrap_token") or "").strip()
        if tok:
            return tok
    except Exception:
        pass
    try:
        return TOKEN_FILE.read_text().strip()
    except OSError:
        return ""


def refresh_short_token(ledger_url: str, *, route: str, credential: str,
                        ttl_seconds: int = DEFAULT_TTL_SECONDS,
                        timeout: float = REFRESH_TIMEOUT_SECONDS) -> dict:
    """POST /api/v1/bridges/{route}/token:refresh 换短期 capability token。

    返回 {token, expires_at, expires_in}；失败抛 LedgerTokenError。
    token 永不落日志。
    """
    url = (ledger_url.rstrip("/") + "/api/v1/bridges/"
           + urllib.parse.quote(route, safe="") + "/token:refresh")
    body = json.dumps({"ttl_seconds": int(ttl_seconds)}).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {credential}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        kind = "unsupported" if e.code == 404 else "http"
        raise LedgerTokenError(f"token:refresh HTTP {e.code}",
                               kind=kind, status=e.code) from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise LedgerTokenError(f"token:refresh 不可达: {type(e).__name__}",
                               kind="network") from e
    token = data.get("token") or ""
    if not token:
        raise LedgerTokenError("token:refresh 响应缺 token",
                               kind="bad_payload")
    try:
        expires_at = float(data["expires_at"])
    except (KeyError, TypeError, ValueError):
        expires_in = float(data.get("expires_in") or DEFAULT_TTL_SECONDS)
        expires_at = time.time() + expires_in
    return {"token": token, "expires_at": expires_at,
            "expires_in": float(data.get("expires_in")
                                or (expires_at - time.time()))}


class LedgerTokenManager:
    """桥→账本短期 token 管理器：换发 / 1-3-TTL 轮换 / 退避重试 / 404 回落。"""

    def __init__(self, *, ledger_url: str | None = None,
                 route: str | None = None,
                 bootstrap_provider=None,
                 now_fn=time.time):
        self.ledger_url = (ledger_url if ledger_url is not None
                           else os.environ.get("COTYK_LEDGER_URL", "")).strip()
        self.route = route or _bridge_route()
        self._bootstrap_provider = bootstrap_provider or _bootstrap_token
        self._now = now_fn
        self._lock = threading.Lock()
        self._token = ""
        self._expires_at = 0.0
        self._ttl = float(DEFAULT_TTL_SECONDS)
        self._next_retry_at = 0.0       # 刷新失败退避
        self._unsupported_until = 0.0   # 404 状态缓存（兼容期）

    # ---- 内部 ----
    def _fresh_enough(self, now: float) -> bool:
        if not self._token:
            return False
        return self._expires_at - now > self._ttl * REFRESH_AHEAD_RATIO

    def _do_refresh(self) -> None:
        info = refresh_short_token(
            self.ledger_url, route=self.route,
            credential=self._bootstrap_provider() or "")
        self._token = info["token"]
        self._expires_at = info["expires_at"]
        self._ttl = max(60.0, float(info["expires_in"]))

    # ---- 对外 ----
    def get_token(self) -> str:
        """有效短期 token；失败按协议回落（并存窗口内旧 token 优先）。

        返回 "" 表示应回落 bootstrap 凭证（ledger_headers 负责拼接）。
        """
        if not self.ledger_url:
            return ""
        now = self._now()
        with self._lock:
            if now < self._unsupported_until:
                return ""  # 兼容期：账本未开 M4，回落静态现状
            if self._fresh_enough(now):
                return self._token
            if now < self._next_retry_at:
                # 退避中：旧 token 未过并存宽限则继续用（不断联）
                if self._token and now < (self._expires_at
                                          + COEXIST_GRACE_SECONDS):
                    return self._token
                return ""
            try:
                self._do_refresh()
                return self._token
            except LedgerTokenError as e:
                if e.kind == "unsupported":
                    self._unsupported_until = now + UNSUPPORTED_CACHE_SECONDS
                    audit.log_event(
                        event="ledger_token_refresh_unsupported",
                        summary="账本未开 M4（404），回落静态 token",
                        status=404)
                    return ""
                self._next_retry_at = now + RETRY_BACKOFF_SECONDS
                audit.log_event(event="ledger_token_refresh_failed",
                                summary=str(e), status=e.status)
                if self._token and now < (self._expires_at
                                          + COEXIST_GRACE_SECONDS):
                    return self._token  # 并存窗口：旧 token 续命
                return ""

    def note_unsupported(self) -> None:
        """外部探测到账本未开 M4（如 host 注册 404）时同步兼容期状态。"""
        with self._lock:
            self._unsupported_until = self._now() + UNSUPPORTED_CACHE_SECONDS

    def ledger_headers(self) -> dict:
        """对账本调用的 Authorization 头：短期 token 优先，回落 bootstrap。"""
        token = self.get_token()
        if not token:
            token = self._bootstrap_provider() or ""
        return {"Authorization": f"Bearer {token}"} if token else {}

    def status(self) -> dict:
        """观测面（不含 token 本体）。"""
        now = self._now()
        with self._lock:
            return {
                "configured": bool(self.ledger_url),
                "route": self.route,
                "mode": ("unsupported_fallback"
                         if now < self._unsupported_until else
                         "capability" if self._token else "bootstrap"),
                "expires_in": (max(0.0, self._expires_at - now)
                               if self._token else 0.0),
                "retry_in": max(0.0, self._next_retry_at - now),
            }


_manager: LedgerTokenManager | None = None
_manager_lock = threading.Lock()


def get_ledger_token_manager() -> LedgerTokenManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = LedgerTokenManager()
        return _manager


def ledger_headers() -> dict:
    """模块级便捷入口：对账本调用一律走这里拿 Authorization。"""
    return get_ledger_token_manager().ledger_headers()
