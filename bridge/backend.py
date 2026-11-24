"""后端分发：BRIDGE_BACKEND=claude（默认）| codex。

kimi 灰度：BRIDGE_BACKEND=kimi 时默认走 kimi-agent-sdk 官方 SDK 适配
（bridge/kimi_sdk_backend.py，in-process：steer=mid-turn、cancel=事件、
wire 直读历史）。KIMI_CLI_ADAPTER=acp（环境变量优先，其次
config.json 的 kimi_cli_adapter 字段）回落旧 ACP 子进程适配
（bridge/kimi_backend.py），防回退无路。

api_* 只调本模块；claude 走 jsonl_store+registry（自管进程），
codex 走 codex_backend（app-server JSON-RPC）。

E2 微内核化：后端事实来源收敛到 provider 注册表（provider.base），
is_codex() 变为注册表名的派生判定——接第三个 CLI 时只需新增
provider 文件+注册，api 层的端点级分支按 capabilities 逐端点消化。
"""
from __future__ import annotations

import logging
import os

BACKEND = os.environ.get("BRIDGE_BACKEND", "claude")

_log = logging.getLogger("uvicorn")

# 引擎明示（kimi-bridge-unify 段二，2026-11-25）：桥启动即打一条当前
# kimi 适配器引擎日志，杜绝"SDK import 失败静默回落 ACP 无人知"的
# 黑盒（2026-11-25 凌晨实证：mac 9102 因桥 venv=py3.11 静默回落 ACP，
# native 会话"能列不能聊"）。_ENGINE_LOGGED 防 registry() 高频调用
# 刷屏——每条引擎结论只打一次。
_ENGINE_LOGGED: set[str] = set()


def _log_engine(engine: str, detail: str = "") -> None:
    if engine in _ENGINE_LOGGED:
        return
    _ENGINE_LOGGED.add(engine)
    msg = f"[kimi] 适配器引擎={engine}"
    if detail:
        msg += f"（{detail}）"
    _log.warning(msg)

if BACKEND == "codex":
    from . import codex_backend as _b
else:
    _b = None  # claude 路径直接在 api 层用 jsonl_store/registry


def provider_cls():
    """当前后端的 Provider 类（E2：注册表为唯一事实来源）。

    provider 模块导入即完成 register；名称与 BRIDGE_BACKEND 对齐。
    此处显式导入两侧 provider 触发注册（不依赖调用方导入顺序）。
    """
    from .provider import claude as _pc  # noqa: F401  注册 'claude'
    from .provider import codex as _px  # noqa: F401  注册 'codex'
    from .provider import kimi as _pk  # noqa: F401  注册 'kimi'
    from .provider.base import get
    return get(BACKEND)


def capabilities():
    """当前后端的能力声明（api 层端点分支逐步按此消化）。"""
    return provider_cls().capabilities


def is_codex() -> bool:
    return provider_cls().name == "codex"


def is_kimi() -> bool:
    return provider_cls().name == "kimi"


def _kimi_adapter() -> str:
    """kimi 适配器选择：acp=旧 ACP 子进程；缺省=sdk（SDK 不可用时自动回落）。"""
    adapter = os.environ.get("KIMI_CLI_ADAPTER", "").strip().lower()
    if not adapter:
        try:
            from .runtime_config import get_masked as _rc_get
            adapter = str(_rc_get().get("kimi_cli_adapter", "") or "")
        except Exception:
            adapter = ""
    return adapter


def registry():
    """返回有 get/busy/sessions 的注册表对象。"""
    if BACKEND == "kimi":
        if _kimi_adapter() == "acp":
            _log_engine("ACP", "KIMI_CLI_ADAPTER=acp 显式指定")
            from .kimi_backend import registry as kr
            return kr
        from . import kimi_sdk_backend as _ks
        if _ks.SDK_AVAILABLE:
            _log_engine("SDK", "kimi-agent-sdk in-process")
            return _ks.registry
        _log_engine("ACP", f"SDK 不可用自动回落：{_ks._SDK_IMPORT_ERROR}")
        from .kimi_backend import registry as kr
        return kr
    if is_codex():
        return _b.registry
    from .registry import registry as r
    return r


# ---- 以下为 codex-only 的 async 接口（api 层按 is_codex 分支调用） ----
async def list_sessions(page_size: int = 50, include_archive: bool = False,
                        archived_only: bool = False, deleted_only: bool = False):
    return await _b.list_sessions(page_size, include_archive, archived_only, deleted_only)

async def create_session(cwd: str, workspace_id: str):
    return await _b.create_session(cwd, workspace_id)

async def read_messages(tid: str, page_size: int, before_id: str | None):
    return await _b.read_messages(tid, page_size, before_id)

async def session_usage(tid: str):
    return await _b.session_usage(tid)

async def list_models():
    return await _b.list_models()

async def list_workspaces():
    return await _b.list_workspaces()

async def undo(tid: str, count: int):
    if is_kimi():
        # kimi ACP 会话不落 claude jsonl，无从截断（对齐 kimi_backend docstring：v1 不支持）
        return False, "kimi 会话不支持 undo"
    return await _b.undo(tid, count)

async def fork(tid: str):
    return await _b.fork(tid)

async def compact(tid: str):
    return await _b.compact(tid)

async def archive(tid: str):
    if is_codex():
        await _b.archive(tid)

async def ensure_started():
    if is_codex():
        await _b.ensure_rpc()
