"""kimi-agent-sdk 桥自有配置与 SDK share 目录治理（kimi-bridge-unify 段三，2026-11-27）。

背景（owner 2026-11-26 端到端实测三 blocker）：
1. SDK load_config 默认读 ~/.kimi/config.toml（旧 kimi-cli 遗留，[models] 空），
   pydantic 校验 "Default model kimi-code/kimi-for-coding not found in models" 直接炸；
2. KIMI_SHARE_DIR=桥目录隔离配置后 Session.resume 在桥目录 sessions 找不到
   native 会话 → 静默回落 Session.create 造影子空会话（KIMI_SHARE_DIR 耦合
   配置与会话存储）；
3. 指 ~/.kimi-code 同店后，native 配置（新版 CLI 写入）capabilities 枚举
   比 SDK pin（kimi-cli 1.45）新（tool_use/dynamically_loaded_tools），
   14 个校验错。

方案（本模块）：
- SDK share 目录固定为桥自有目录（默认 ~/.kimi-bridge/sdk-share，可用
  KIMI_SDK_SHARE_DIR 覆盖），启动时（ensure_sdk_share_dir）：
  a) sessions 目录准备：POSIX 符号链接 → ~/.kimi-code/sessions（同店：
     resume 命中 native 会话、新会话也落同店；kimi-cli
     WorkDirMeta.sessions_dir 走 get_share_dir()/sessions，无独立存储
     根参数）。Windows 下 symlink/junction 均被拒（symlink 需特权，
     junction 触发 WinError 448「路径不受信任」——SDK 在
     sessions_dir/<id> 下 mkdir/stat 全炸，turn 零产出根因，
     2026-12-01 X1 实证），故 Windows 用真实目录（SDK 会话转录落
     sdk-share，native 档案读径不受影响——wire_canonical/
     kimi_native_listing 直扫 ~/.kimi-code/sessions）；
  b) config.toml 由桥生成（不写用户 ~/.kimi、不读 native 原文件直接喂 SDK）：
     优先「净化 native 配置」——读 ~/.kimi-code/config.toml，capabilities
     白名单过滤（SDK 1.45 只认 image_in/video_in/thinking/always_thinking）
     + 剥 SDK 不认识的 model 级键（support_efforts/default_effort/protocol）
     + 强制 telemetry=false + default_yolo=false，保证桥 SDK 与 native CLI
     同模型同 provider（同店体验一致）；native 配置缺失/不可解析时回落
     「最小配置」——default_model=""（SDK 回落 LLMModel(provider="",...) +
     KIMI_* 环境变量覆盖路径， Kosong 侧再报缺配置，语义明确）。
- is_from_default_location=False（Config 对象直传 SDK）→ refresh_managed_models
  提前 return，桥 SDK 不会回写/刷新 managed 模型目录，桥配置只读使用。

依赖说明：本模块仅依赖标准库（toml_compat 只读解析 + 自写最小 TOML 生成），
桥 venv（py3.11）与 SDK venv（py3.12）均可 import；kimi_agent_sdk 相关
校验在 kimi_sdk_backend 层做（SDK 缺失时本模块仍可用于生成配置）。
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from . import config as _config
from .toml_compat import tomllib  # py<3.11 兼容（tomli 缺失时为报错桩）

# SDK 1.45（kimi-cli 1.45 pin）ModelCapability 枚举全集；native 新配置里的
# tool_use/dynamically_loaded_tools 等须过滤（blocker 3）。
SDK_MODEL_CAPABILITIES = {"image_in", "video_in", "thinking", "always_thinking"}

# SDK 1.45 LLMModel 未声明、native 配置可能携带的 model 级键（pydantic 默认
# ignore extra，但显式剥掉更稳——防未来 SDK 开 extra=forbid）。
_MODEL_EXTRA_KEYS = {"support_efforts", "default_effort", "protocol"}

# native 新版 CLI 的 provider.type 与 SDK 1.45 ProviderType 枚举对齐：
# native "openai" 在 SDK 1.45 拆成 openai_legacy/openai_responses 两种，
# 无 responses 语义信息时保守映射 openai_legacy（chat/completions 兼容面最大）。
_PROVIDER_TYPE_MAP = {"openai": "openai_legacy"}

DEFAULT_MODEL_KEY = "kimi-code/kimi-for-coding"


def sdk_share_dir() -> Path:
    """SDK 专用 share 目录（桥自有，非用户 ~/.kimi）。

    KIMI_SDK_SHARE_DIR 优先；缺省 ~/.kimi-bridge/sdk-share（与桥主目录
    ~/.kimi-bridge 同域，owner 实测已用过此路径）。"""
    override = os.environ.get("KIMI_SDK_SHARE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".kimi-bridge" / "sdk-share"


def native_sessions_root() -> Path:
    """native 会话真源根（kimi code 2.x 写入处）。"""
    override = os.environ.get("KIMI_NATIVE_SESSIONS_ROOT", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".kimi-code" / "sessions"


def kimi_cred_overlay_file() -> Path:
    """桥 kimi 凭证 overlay 清单路径（cred_sync 写，本模块读合并）。

    与 cred_sync.KIMI_OVERLAY_FILE 同源，落在桥 data 目录。"""
    return _config.DATA_DIR / "kimi_cred_overlay.json"


def kimi_cred_overlay() -> dict:
    """读 kimi 凭证 overlay（cred_sync 写，0600）；缺省空 dict。

    返回 {"providers": {...}, "models": {...}}；文件缺失/解析失败 = 空。
    只读，不落地任何 token 原文（providers.api_key 已在 build_sdk_config
    合并时被 SDK 消费；本函数只回 provider/model 结构）。"""
    path = kimi_cred_overlay_file()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {"providers": data.get("providers") or {},
            "models": data.get("models") or {}}


def _merge_overlay(data: dict) -> None:
    """就地合并 overlay 的 providers/models 到净化后 native 配置。

    overlay 的 provider/model **深合并**到 native 过滤结果（同 key 的字段
    覆盖，未提到的原生字段保留）：原生条目常带 display_name / adaptive_thinking /
    capabilities（image_in、video_in、always_thinking），整表覆盖会把它们丢掉
    （2026-12-16 实证：overlay 整表替换后原生 unwalled/* 的 display_name 与
    adaptive_thinking 消失、capabilities 退化为 [thinking]）。overlay 由
    cred_sync 写成 SDK 1.45 合法形状，无需再走 filter_capabilities。"""
    overlay = kimi_cred_overlay()
    if not overlay.get("providers") and not overlay.get("models"):
        return
    providers = data.setdefault("providers", {})
    if not isinstance(providers, dict):
        providers = {}
        data["providers"] = providers
    for key, entry in (overlay.get("providers") or {}).items():
        if isinstance(entry, dict) and isinstance(providers.get(key), dict):
            merged = dict(providers[key])
            merged.update(entry)          # 凭证的 type/base_url/api_key 优先
            providers[key] = merged
        else:
            providers[key] = entry
    models = data.setdefault("models", {})
    if not isinstance(models, dict):
        models = {}
        data["models"] = models
    for key, entry in (overlay.get("models") or {}).items():
        if isinstance(entry, dict) and isinstance(models.get(key), dict):
            # 模型元数据以 native 为准（display_name/capabilities/
            # adaptive_thinking/max_context_size 这些原生条目更完整），
            # 凭证条目只补 native 缺失的字段。
            merged = dict(entry)
            for k, v in models[key].items():
                if k in ("display_name", "capabilities", "adaptive_thinking",
                         "max_context_size", "provider", "model"):
                    merged[k] = v
            models[key] = merged
        else:
            models[key] = entry


def native_config_file() -> Path:
    """kimi-code native 配置定位（唯一事实来源）。

    KIMI_CODE_CONFIG 环境变量优先；缺省 ~/.kimi-code/config.toml。"""
    override = os.environ.get("KIMI_CODE_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".kimi-code" / "config.toml"


def canonical_model_key(model: str, declared: list[str] | None = None) -> str:
    """客户端 model_id → config.models 实际键（精确命中优先，补前缀兜底）。

    背景（2026-12-04 LLMNotSet 复发根治）：旧逻辑对「无 / 的名字」一律补
    kimi-code/ 前缀，把第三方 provider 别名 auto:kimi 改写成
    kimi-code/auto:kimi——config.models 无此键 → 空 LLMModel → LLMNotSet。
    正确顺序是先在声明键里精确查找，查不到再试官方命名空间补前缀。
    declared 为 None 时现取 native 配置；仍不可得则保留旧行为（裸名补
    kimi-code/），避免官方裸名（kimi-for-coding）回归。"""
    m = (model or "").strip()
    if not m:
        return m
    keys = declared if declared is not None else kimi_declared_model_keys()
    if not keys:
        return "kimi-code/" + m if "/" not in m else m
    if m in keys:
        return m
    if "/" not in m and ("kimi-code/" + m) in keys:
        return "kimi-code/" + m
    return m

def default_sdk_model(declared: list[str] | None = None) -> str:
    """返回 SDK 会话可解析的默认模型键（config.models 声明过）。

    背景（2026-12-07 LLMNotSet 复发，会话 85363469 实证）：客户端 model 传
    空串（安卓 1.1.25「跟随 CLI」）或传 CLI 别名（auto:kimi——native 配置
    default_model 被 build_sdk_config 净化为空）时，SDK 会话拿不到可用 LLM →
    turn 报「LLM not set」零产出。空/未知别名统一回落桥注册默认。
    优先 native 配置的 default_model（若为声明键）；否则回落 DEFAULT_MODEL_KEY
    （kimi-code/kimi-for-coding，官方命名空间必在声明内）。declared 为 None 时
    现取 native 配置；声明不可得返回空串（SDK 自行报明确错误）。"""
    keys = declared if declared is not None else effective_sdk_model_keys()
    if not keys:
        return ""
    cfg_default = ""
    try:
        data = tomllib.loads(native_config_file().read_bytes().decode("utf-8"))
        cfg_default = (data.get("default_model") or "").strip()
    except Exception:
        pass
    for cand in (cfg_default, DEFAULT_MODEL_KEY, *(keys or [])):
        if cand and cand in keys:
            return cand
    return ""


def kimi_declared_model_keys() -> list[str] | None:
    """native config.toml 的 [models] 键全量 + 桥 kimi 凭证 overlay 键。

    返回 None 表示都不可用（native 文件缺失/解析失败/无 models 表 且 overlay
    无 models），调用方据此回落；本函数自身不抛。"""
    path = native_config_file()
    native_keys: list[str] = []
    try:
        raw = path.read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
        models = data.get("models")
        if isinstance(models, dict):
            native_keys = [str(k) for k in models]
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
        pass
    overlay = kimi_cred_overlay()
    overlay_keys = [str(k) for k in (overlay.get("models") or {})]
    if not native_keys and not overlay_keys:
        return None
    merged = list(native_keys)
    for k in overlay_keys:
        if k not in merged:
            merged.append(k)
    return merged


_KIMI_DECLARED_MODEL_KEYS_ORIGINAL = kimi_declared_model_keys


def effective_sdk_model_keys() -> list[str]:
    """清洗后仍可在 SDK 配置中解析的模型键。

    优先取 build_sdk_config 的凭证净化结果；kimi_declared_model_keys 被测试
    monkeypatch 时以其为准，保持既有注入行为不回归。"""
    if kimi_declared_model_keys is not _KIMI_DECLARED_MODEL_KEYS_ORIGINAL:
        declared = kimi_declared_model_keys()
        return [str(k) for k in (declared or [])]
    try:
        cfg, _source = build_sdk_config()
    except Exception:
        return [str(k) for k in (kimi_declared_model_keys() or [])]
    return [str(k) for k in (cfg.get("models") or {})]


# ---------- TOML 最小生成（桥配置只需 string/bool/int/float/array/table） ----------

def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return _toml_str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"unsupported TOML value type: {type(value).__name__}")


def _toml_key(key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return _toml_str(key)


def dumps_toml(data: dict) -> str:
    """dict → TOML（两段式：先顶层标量，再逐 table；嵌套 table 用点键展开）。"""
    lines: list[str] = []
    tables: list[tuple[str, dict]] = []

    def emit_table(prefix: str, table: dict) -> None:
        scalars = {k: v for k, v in table.items() if not isinstance(v, dict)}
        subtables = {k: v for k, v in table.items() if isinstance(v, dict)}
        if prefix:
            lines.append(f"[{prefix}]")
        for k, v in scalars.items():
            lines.append(f"{_toml_key(k)} = {_toml_value(v)}")
        lines.append("")
        for k, v in subtables.items():
            emit_table(f"{prefix}.{_toml_key(k)}" if prefix else _toml_key(k), v)

    top_scalars = {k: v for k, v in data.items() if not isinstance(v, dict)}
    for k, v in top_scalars.items():
        lines.append(f"{_toml_key(k)} = {_toml_value(v)}")
    if top_scalars:
        lines.append("")
    for k, v in data.items():
        if isinstance(v, dict):
            emit_table(_toml_key(k), v)
    return "\n".join(lines).rstrip() + "\n"


# ---------- native 配置净化 ----------

def _oauth_non_empty(oauth) -> bool:
    """oauth 是否存在非空登录态（dict 任一非空值 / 非空串 / 真值）。"""
    if isinstance(oauth, dict):
        return any(
            (v.strip() if isinstance(v, str) else v) not in (None, "")
            for v in oauth.values())
    if isinstance(oauth, str):
        return bool(oauth.strip())
    return bool(oauth)


def _provider_has_creds(provider: dict) -> bool:
    """provider 是否有可用凭证：非空 api_key（strip 后非空）或非空 oauth。"""
    key = provider.get("api_key")
    return ((isinstance(key, str) and bool(key.strip()))
            or _oauth_non_empty(provider.get("oauth")))


def _sanitize_credentials(config_data: dict) -> dict:
    """净化 providers/models 凭证形状（纯函数，不修改入参）。

    - 有非空 oauth 但缺 api_key（缺键 / None / 空串）→ 补 api_key="" 保留
      （SDK 1.45 LLMProvider.api_key 必填，OAuth 登录态需保留其模型）。
    - 无可用凭证的 provider → 移除；其引用的 models 一并移除，防悬空
      引用致 KeyError。模型 provider 未在任何 providers 中出现（未知外部
      引用）时保留，避免破坏只声明 models 的旧配置。
    """
    out = dict(config_data)
    providers = out.get("providers") or {}
    models = out.get("models") or {}
    removed_providers: set[str] = set()
    new_providers: dict = {}
    for name, provider in providers.items():
        if not isinstance(provider, dict):
            new_providers[name] = provider
            continue
        entry = dict(provider)
        if _provider_has_creds(entry):
            key = entry.get("api_key")
            if _oauth_non_empty(entry.get("oauth")) and not (
                    isinstance(key, str) and key.strip()):
                entry["api_key"] = ""
            new_providers[name] = entry
        else:
            removed_providers.add(name)
    out["providers"] = new_providers
    new_models: dict = {}
    for name, model in models.items():
        if isinstance(model, dict):
            pname = model.get("provider")
            if pname in removed_providers:
                continue
        new_models[name] = model
    out["models"] = new_models
    return out


def filter_capabilities(config_data: dict) -> tuple[dict, list[str]]:
    """过滤 models.*.capabilities 到 SDK 1.45 枚举内，剥 SDK 不认识的键。

    返回 (净化后 dict, 被移除的 capability 列表)。不修改入参。"""
    removed: list[str] = []
    out = dict(config_data)
    models = dict(out.get("models") or {})
    new_models = {}
    for name, model in models.items():
        if not isinstance(model, dict):
            new_models[name] = model
            continue
        m = dict(model)
        caps = m.get("capabilities")
        if isinstance(caps, (list, tuple)):
            kept = []
            for c in caps:
                if c in SDK_MODEL_CAPABILITIES:
                    kept.append(c)
                else:
                    removed.append(f"{name}:{c}")
            m["capabilities"] = kept
        for k in list(m.keys()):
            if k in _MODEL_EXTRA_KEYS:
                m.pop(k)
        new_models[name] = m
    out["models"] = new_models
    providers = dict(out.get("providers") or {})
    new_providers = {}
    for name, provider in providers.items():
        if isinstance(provider, dict):
            p = dict(provider)
            t = p.get("type")
            if t in _PROVIDER_TYPE_MAP:
                p["type"] = _PROVIDER_TYPE_MAP[t]
            new_providers[name] = p
        else:
            new_providers[name] = provider
    out["providers"] = new_providers
    # 凭证净化：覆盖 minimal / native-filtered，纯函数不修改入参。
    out = _sanitize_credentials(out)
    out["default_model"] = (out.get("default_model") or "")
    if out["default_model"] not in (out.get("models") or {}):
        out["default_model"] = ""
    # hooks 桥不继承：native 的 SessionStart 等 hook 面向交互 CLI，SDK in-process
    # 再跑一遍会双写记忆/通知（owner 的 memos-sync 实证）。桥侧置空。
    out["hooks"] = []
    out["telemetry"] = False
    out["default_yolo"] = False
    return out, removed


def load_native_config_filtered() -> tuple[dict | None, list[str]]:
    """读 native config.toml 并净化；文件缺失/解析失败返回 (None, [])。"""
    path = native_config_file()
    try:
        raw = path.read_bytes()
    except OSError:
        return None, []
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None, []
    if not isinstance(data, dict):
        return None, []
    return filter_capabilities(data)


def minimal_config() -> dict:
    """桥最小合法配置：default_model 空 + 空 models/providers。

    SDK 侧行为：default_model="" 且 models 空 → model 回落
    LLMModel(provider="", model="", ...)（app.py:225），随后 Kosong
    create_llm 对 type=kimi + 空 base_url 报缺配置——语义明确，比
    "Default model not found in models" 的 pydantic 错更可诊断。"""
    return {
        "default_model": "",
        "default_thinking": True,
        "default_yolo": False,
        "telemetry": False,
        "models": {},
        "providers": {},
    }


def build_sdk_config() -> tuple[dict, str]:
    """生成桥 SDK 配置：native 净化优先，最小配置兜底，叠加凭证 overlay。

    返回 (dict, source)。overlay 存在时 providers/models 合并进结果
    （overlay 覆盖/追加 native），即使 native 无 models 也走 native+overlay
    （否则凭证新增模型会被 minimal 分支吞掉、share config 不落地）。"""
    data, _removed = load_native_config_filtered()
    if data is None:
        data = minimal_config()
    overlay = kimi_cred_overlay()
    has_overlay = bool(overlay.get("providers") or overlay.get("models"))
    if has_overlay:
        _merge_overlay(data)
    # overlay 合并后可能引入无凭证 provider（如手动预设），兜底再洗一遍。
    data = _sanitize_credentials(data)
    if data.get("models") or has_overlay:
        # 校验 default_model 指向存在的 model（native 配置漂移防御）
        dm = data.get("default_model") or ""
        if dm and dm not in (data.get("models") or {}):
            data["default_model"] = ""
        return data, "native+overlay" if has_overlay else "native-filtered"
    return minimal_config(), "minimal"


# ---------- SDK share 目录治理 ----------

def _link_sessions(share: Path, target: Path) -> str:
    """share/sessions 目录准备（幂等）。返回状态串。

    Windows：symlink 需特权、junction 触发 WinError 448（路径不受信任），
    一律用真实目录——SDK 会话转录落 sdk-share 自有 sessions，native 档案
    读径（wire_canonical/kimi_native_listing 直扫 ~/.kimi-code/sessions）
    不受影响；已有坏链接（历史 junction）先摘除再建真目录。
    POSIX：符号链接同店（resume 命中 native 会话、新会话落同店）。"""
    link = share / "sessions"
    if os.name == "nt":
        # is_junction 为 py3.12+ API（SDK venv 3.12 必有）；旧解释器 getattr 兜底
        is_junction = getattr(link, "is_junction", lambda: False)
        if link.is_symlink() or is_junction():
            # junction/symlink 对 pathlib mkdir/stat 均可能抛 WinError 448，
            # rmdir 只摘链接不删目标内容（junction 语义）
            try:
                link.rmdir()
            except OSError:
                pass
        if link.exists() and not link.is_dir():
            link.unlink()
        link.mkdir(parents=True, exist_ok=True)
        return "real-dir"
    if link.is_symlink():
        try:
            if link.resolve() == target.resolve():
                return "linked"
        except OSError:
            pass
        link.unlink()
    elif link.exists():
        # 已有真实目录（历史遗留/旧 SDK 影子会话）：备份后替换，绝不删除数据
        backup = share / "sessions.bak-bridge"
        if backup.exists():
            import shutil
            shutil.rmtree(backup)
        link.rename(backup)
    target.mkdir(parents=True, exist_ok=True)
    import sys as _sys
    if _sys.platform.startswith("win"):
        # Windows：symlink/junction 在非提升进程下被标记为「不受信挂载点」
        #（WinError 448，2026-12-01 X1 实证），SDK 遍历即炸。改为真实目录——
        # SDK 新会话直写此处；跨 native 会话共享在 Windows 上降级（后续以
        # 受信 junction 或复制同步补齐）。
        link.mkdir(parents=True, exist_ok=True)
        return "realdir-win"
    link.symlink_to(target, target_is_directory=True)
    return "linked"


def ensure_sdk_share_dir() -> Path:
    """确保 SDK share 目录就绪：sessions 符号链接同店 + 桥生成 config.toml。

    返回 share 目录路径。幂等；每次调用重写 config.toml（native 配置可能
    已更新，桥配置须跟随——但只在内容变化时写，避免 mtime 抖动）。"""
    share = sdk_share_dir()
    share.mkdir(parents=True, exist_ok=True)
    _link_sessions(share, native_sessions_root())
    cfg, source = build_sdk_config()
    text = dumps_toml(cfg)
    path = share / "config.toml"
    try:
        old = path.read_text(encoding="utf-8")
    except OSError:
        old = None
    if old != text:
        tmp = path.with_suffix(".toml.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    # kimi.json（SDK metadata：work_dirs 注册表）由 SDK 自管，桥只保证存在
    kimi_json = share / "kimi.json"
    if not kimi_json.exists():
        kimi_json.write_text('{\n  "work_dirs": []\n}\n', encoding="utf-8")
    return share


def sdk_share_status() -> dict:
    """诊断用：share 目录/链接/配置来源快照。"""
    share = sdk_share_dir()
    link = share / "sessions"
    cfg, source = build_sdk_config()
    return {
        "share_dir": str(share),
        "exists": share.is_dir(),
        "sessions_link": str(link.resolve()) if link.is_symlink() else "",
        "sessions_link_ok": link.is_symlink()
        and link.resolve() == native_sessions_root().resolve(),
        "config_source": source,
        "config_models": sorted((cfg.get("models") or {}).keys()),
        "default_model": cfg.get("default_model") or "",
    }
