"""运行时配置（bridge/config.json）：GET 脱敏、PATCH 白名单、锁+版本号。

与 config.py 的静态路径/常量分离：这里只管可热改的用户配置。
- 任何含 key/token/secret 的字段读取时掩码（只回形状不回明文）。
- PATCH 只接受白名单字段；写前备份 config.json → data/config.bak；
  文件锁（fcntl）+ version 递增，防并发写静默覆盖。
- 端口等需要重启的字段写入后由 launcher 侧读取；refresh_interval 等运行时
  字段热生效（读取方每次调 get() 拿最新值）。
"""
from __future__ import annotations

from . import filelock as _fl
import json
import os
import threading

from .config import CONFIG_BAK_FILE, CONFIG_FILE, LOCKS_DIR, ensure_dirs

# PATCH 白名单：可热改字段。port 属"写后重启生效"，仍允许修改并持久化。
EDITABLE_FIELDS = {
    "refresh_interval": 5,      # app 轮询间隔（秒）
    "port": None,               # None → 未显式配置时回退环境/默认
    "extra_hosts": [],          # Host 白名单追加域（如本机 tailscale 域名）
    "mdns_discovery": False,    # 联邦 P4：mDNS 局域网发现广播（写后重启生效，默认关）
    "worktree_base_ref": "origin/main",  # worktree 创建基点（防本地分叉；配 "HEAD" 回退旧行为）
    "kimi_cli_adapter": "sdk",  # kimi 灰度：sdk=官方 SDK（默认）/ acp=旧 ACP 子进程适配
    # wire 预热：startup 后台线程预扫最近 N 个 native 会话的解析缓存
    # （2026-11-26：冷启动首载 12s → <1s）。0=关；缺省 50。
    "wire_warmup_n": 50,
    # 用户登记的工作区根目录清单（POST /workspaces 写入；/workspaces 列表并入，session_count 可为 0）
    "workspaces": [],
    # NATIVE-FIRST-CREATE：用户手动新建 kimi 会话优先走原生服务（:58627），
    # 获得原生 fork/undo/compact/agents turns 等能力；派工/工作树仍走 SDK。
    # env KIMI_NATIVE_FIRST_CREATE=0/false/off/no 优先于 config.json（灰度回退）。
    "kimi_native_first_create": True,
    # 通用模型路由策略（productize v1.7.14）：默认空/关闭 = 不干预，完全跟随
    # CLI 自身 config.toml 默认模型。结构：
    #   {"default": "",
    #    "rules": [{"timezone": "Asia/Shanghai", "days": ["fri","sat","sun"],
    #               "start_hour": 23, "end_hour": 9, "model": "<模型名>"}]}
    # 纯通用机制（解析在 bridge/model_routing.py），源码不含任何私有模型名。
    "model_routing": {"default": "", "rules": []},
}
_SECRET_MARKERS = ("key", "token", "secret", "password")

_thread_lock = threading.Lock()


def _defaults() -> dict:
    return {"version": 0, **{k: v for k, v in EDITABLE_FIELDS.items()
                             if v is not None or k != "port"}}


def _load_unlocked() -> dict:
    if not CONFIG_FILE.exists():
        return _defaults()
    try:
        d = json.loads(CONFIG_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return _defaults()
    # 保留全部已知/未知键：未知键（含历史 secret 字段）仍要脱敏展示，
    # 只是 PATCH 时不允许改（白名单拦截）
    out = _defaults()
    out.update(d)
    return out


def _mask_value(key: str, value):
    if not isinstance(value, str):
        if isinstance(value, list):
            return [_mask_value(key, v) for v in value]
        return value
    if any(m in key.lower() for m in _SECRET_MARKERS) and value:
        # 掩码：保留前 2 后 2（太短全星号），形状可辨、明文不出
        if len(value) <= 4:
            return "*" * len(value)
        return value[:2] + "*" * (len(value) - 4) + value[-2:]
    return value


def get_masked() -> dict:
    with _thread_lock:
        d = _load_unlocked()
    return {k: _mask_value(k, v) for k, v in d.items()}


def extra_hosts() -> list[str]:
    """Host 白名单追加域（authz 中间件每次写请求实时取，热生效）。"""
    with _thread_lock:
        d = _load_unlocked()
    hosts = d.get("extra_hosts") or []
    return [h for h in hosts if isinstance(h, str) and h]


def mdns_discovery_enabled(default: bool = False) -> bool:
    """mDNS 发现广播开关（联邦 P4）。默认关：广播只在显式开启后进行。"""
    with _thread_lock:
        d = _load_unlocked()
    return bool(d.get("mdns_discovery", default))


def get_port(default: int) -> int:
    """显式配置的端口优先，否则回退环境/默认（mDNS 广播 endpoint 用）。"""
    with _thread_lock:
        d = _load_unlocked()
    v = d.get("port")
    if isinstance(v, int) and 1024 <= v <= 65535:
        return v
    return default


def worktree_base_ref() -> str:
    """worktree 创建基点（默认 origin/main；可配 "HEAD" 回退旧行为）。"""
    with _thread_lock:
        d = _load_unlocked()
    v = d.get("worktree_base_ref")
    return v if isinstance(v, str) and v else "origin/main"


def get() -> dict:
    """未脱敏的完整配置（内部调用：需读取 workspaces 等清单时用）。"""
    with _thread_lock:
        return _load_unlocked()


def kimi_native_first_create() -> bool:
    """用户手动新建 kimi 会话是否优先走原生服务（默认 True，env 开关优先）。"""
    env = os.environ.get("KIMI_NATIVE_FIRST_CREATE")
    if env is not None and env.strip():
        return env.strip().lower() not in ("0", "false", "off", "no")
    with _thread_lock:
        d = _load_unlocked()
    v = d.get("kimi_native_first_create", True)
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() not in ("0", "false", "off", "no")
    return bool(v)

def get_refresh_interval(default: int = 5) -> int:
    with _thread_lock:
        d = _load_unlocked()
    try:
        return max(1, int(d.get("refresh_interval") or default))
    except (TypeError, ValueError):
        return default


def patch(updates: dict) -> tuple[dict, str]:
    """应用白名单内更新。返回 (脱敏后的新配置, 错误消息)；错误时 err 非空且不落盘。

    流程：fcntl 文件锁（进程级）+ 线程锁 → 备份 → 校验白名单/类型 →
    version+1 → 原子写。version 冲突检测：调用方传 expected_version 不一致则拒绝。
    """
    expected = updates.pop("_expected_version", None)
    bad = [k for k in updates if k not in EDITABLE_FIELDS]
    if bad:
        return {}, f"字段不在白名单: {', '.join(sorted(bad))}"
    for k, v in updates.items():
        want = EDITABLE_FIELDS[k]
        if want is not None or k == "port":
            base_type = type(want) if want is not None else int
            if k == "port":
                if not isinstance(v, int) or not (1024 <= v <= 65535):
                    return {}, "port 必须是 1024-65535 的整数"
            elif not isinstance(v, base_type):
                return {}, f"{k} 类型应为 {base_type.__name__}"
    ensure_dirs()
    LOCKS_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = LOCKS_DIR / "config.lock"
    with _thread_lock, lock_path.open("w") as lockf:
        _fl.lock_exclusive(lockf)
        try:
            current = _load_unlocked()
            if expected is not None and expected != current["version"]:
                return {}, (f"版本冲突: 当前 version={current['version']}，"
                            f"请求基于 version={expected}")
            # 写前备份
            if CONFIG_FILE.exists():
                CONFIG_BAK_FILE.write_text(CONFIG_FILE.read_text())
                os.chmod(CONFIG_BAK_FILE, 0o600)
            current.update(updates)
            current["version"] = int(current.get("version", 0)) + 1
            tmp = CONFIG_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(current, ensure_ascii=False, indent=1))
            os.chmod(tmp, 0o600)
            os.replace(tmp, CONFIG_FILE)
            return {k: _mask_value(k, v) for k, v in current.items()}, ""
        finally:
            _fl.unlock(lockf)


def set_flag(key: str, value: bool) -> None:
    """内部状态位（如 restart_pending）：不走 PATCH 白名单，加锁直接落盘，
    GET /api/v1/config 可见。"""
    with _thread_lock:
        current = _load_unlocked()
        current[key] = value
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(current, ensure_ascii=False, indent=1))
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_FILE)


def any_busy_session() -> bool:
    """是否有 busy 会话（配置变更时决定是否标 restart_pending）。"""
    from . import backend
    registry = backend.registry()
    return any(s.busy for s in registry.sessions.values())


def reset() -> None:
    """测试用：清空运行时配置。"""
    with _thread_lock:
        CONFIG_FILE.unlink(missing_ok=True)
        CONFIG_BAK_FILE.unlink(missing_ok=True)
