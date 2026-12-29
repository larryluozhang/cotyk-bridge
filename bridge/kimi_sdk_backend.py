"""kimi 后端（SDK 版，灰度默认）：kimi-agent-sdk 官方 SDK in-process 适配。

背景：kimi_backend.py（ACP 子进程适配）受 kimi ACP 协议缺口所限——
无 mid-turn 注入、无 session/cancel、正文不落 wire.jsonl，历史只能
"正文回调落盘"降级。kimi-agent-sdk（MoonshotAI/kimi-agent-sdk，commit
ed4be6b，0.0.6）提供 in-process Session.create/resume + WireMessage 流：
- steer：kimi_cli.soul.KimiSoul.steer() 真实存在（step 边界注入 follow-up
  user 消息并发 SteerInput wire 事件）→ 桥 steer 从"排队注入"升级为真 mid-turn；
- cancel：Session.cancel() 置 cancel_event → 活动 prompt 抛 RunCancelled →
  :abort 端点对 kimi 会话真正生效（对齐 claude 桥）；
- wire：SDK 会话目录在 ~/.kimi-code/sessions/.../wire.jsonl，会话历史
  直读复用 kimi_messages.parse_wire（ACP 时代已实现的翻译器）。
- canonical（2026-11-25 A 正典版）：native 方言 wire 统一走
  bridge/wire_canonical（WireHistory.kt 语义移植），SDK 方言行继续走
  本模块旧提取器——方言由 wire_canonical.looks_native 嗅探分流。

灰度开关：KIMI_CLI_ADAPTER=acp 时 backend.registry() 回落旧 ACP 适配器
（bridge/kimi_backend.py），SDK 依赖未安装时自动回落并打日志。

依赖说明（钉版依据）：kimi-agent-sdk 0.0.6 未发 PyPI，由 spike venv 实测
（commit ed4be6b，requires kimi-cli>=1.45,<1.46、kosong>=0.53,<0.54、
Python>=3.12）。安装：python3.12 -m venv .venv-sdk &&
.venv-sdk/bin/pip install "git+https://github.com/MoonshotAI/kimi-agent-sdk.git@ed4be6be5280d02191da88bbafb3f828dcd33d72#subdirectory=python"
本模块 import 失败时回落 ACP 适配器，因此桥 venv 无需强装该依赖。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import config as _config
from . import session_meta
from . import wire_canonical
from .ws import hub

try:
    import kimi_agent_sdk as _sdk
    from kaos.path import KaosPath as _KaosPath
    _SDK_IMPORT_ERROR = None
except ImportError as e:                       # pragma: no cover - 环境相关
    _sdk = None
    _KaosPath = None
    _SDK_IMPORT_ERROR = e

SDK_AVAILABLE = _sdk is not None

log = logging.getLogger("uvicorn")

_MSG_DIR = _config.BRIDGE_DIR / "messages"
STEER_MARK = "【实时注入·已并入当前轮】"
QUEUE_LIMIT = 10


def turn_timeout_s() -> float:
    """单条 prompt 执行上限（秒）——**仅账本派工会话**（dispatch_id 非空）。

    2026-12-05 实证：单条 LEGACY_CARRY 恢复 prompt 从 05:18 跑到 13:00+
    （僵死/极慢），busy 恒 True 堵死整条队列——app 每条新消息只入队不执行，
    且会话被判"未送达"。现加看门狗：超时即标 failed + 取消 SDK 运行 +
    复位 busy（队列继续），并向 hub/账本广播超时事件。
    KIMI_SDK_TURN_TIMEOUT_S 可调；<=0 关闭看门狗（默认 600s）。

    2026-12-08 owner 裁定：看门狗只管账本工人。owner 手开的普通对话跑重活
    （整树重建/全量 pytest）单轮超 600s 属正常，昨夜被误杀 3 刀（审计
    6ff5c4a9×2、2559b361×1）。普通对话时限见 user_turn_timeout_s()。"""
    raw = os.environ.get("KIMI_SDK_TURN_TIMEOUT_S", "").strip()
    if not raw:
        return 600.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 600.0


def user_turn_timeout_s() -> float:
    """普通对话（非账本派工）单轮时限（秒），默认 0=不设限。

    owner 手开对话有人在旁盯着，僵死可手动取消/中断，不需要工人级看门狗；
    真要防长挂可设 KIMI_SDK_USER_TURN_TIMEOUT_S（<=0 关闭）。"""
    raw = os.environ.get("KIMI_SDK_USER_TURN_TIMEOUT_S", "").strip()
    if not raw:
        return 0.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0.0


def turn_timeout_for(dispatch_id: str) -> float:
    """按会话来源路由看门狗：派工→工人时限；普通对话→用户时限（默认关闭）。"""
    return turn_timeout_s() if (dispatch_id or "").strip() else user_turn_timeout_s()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            text = getattr(b, "text", None)
            if text:
                parts.append(str(text))
            else:
                d = b if isinstance(b, dict) else getattr(b, "model_dump", lambda: {})()
                if isinstance(d, dict) and d.get("type") == "text" and d.get("text"):
                    parts.append(str(d["text"]))
        return "\n".join(parts)
    return ""


def _blocks_from_parts(content) -> list[dict]:
    """kosong ContentPart 列表 → bridge 文本块（think 折叠标记）。"""
    blocks: list[dict] = []
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    for part in content or []:
        d = part if isinstance(part, dict) else part.model_dump()
        if not isinstance(d, dict):
            continue
        if d.get("type") == "text" and d.get("text"):
            blocks.append({"type": "text", "text": str(d["text"])})
        elif d.get("type") == "think" and d.get("think"):
            blocks.append({"type": "text",
                           "text": "[思考] " + str(d["think"])})
    return blocks


def _tool_summary(tc) -> str:
    fn = getattr(tc, "function", None)
    name = getattr(fn, "name", None) or getattr(tc, "name", None) or "?"
    args = getattr(fn, "arguments", None)
    if args is None:
        args = getattr(tc, "args", "")
    if not isinstance(args, str):
        try:
            args = json.dumps(args, ensure_ascii=False)
        except (TypeError, ValueError):
            args = str(args)
    return f"[工具] {name}: {args[:120]}"


def _wire_line_to_msg(lineno: int, d: dict) -> dict | None:
    """SDK wire 事件行 → bridge messages jsonl 记录（None=不可见事件）。"""
    rec = {"id": str(lineno), "created_at": ""}
    t = d.get("type", "")
    # HOTFIX 2026-11-25：native kimi CLI 自有 wire 方言（context.append_message
    # 为权威消息流）——归一化为 user.message/assistant.message 走原解析，
    # 修 9102 打开 native 活跃会话空内容（Mac app 实证；安卓直读 wire 正常）
    if t == "context.append_message":
        msg = d.get("message") or {}
        role = msg.get("role", "")
        if role in ("user", "assistant"):
            # 下游 _text_of/_blocks_from_parts 期望的是 content（字符串/块数组），
            # 不是整个 message dict——native 方言须剥到 content 层
            d = {"type": f"{role}.message", "message": msg.get("content")}
            t = d["type"]
    if t == "user.message":
        text = _text_of(d.get("message"))
        if not text:
            return None
        rec["role"] = "user"
        rec["content"] = [{"type": "text", "text": text}]
        return rec
    if t == "assistant.message":
        blocks = _blocks_from_parts(d.get("message"))
        if not blocks:
            return None
        rec["role"] = "assistant"
        rec["content"] = blocks
        return rec
    if t == "event" and isinstance(d.get("event"), dict):
        ev = d["event"]
        et = ev.get("type", "")
        if et == "steer.input":
            text = _text_of(ev.get("user_input"))
            rec["role"] = "user"
            rec["content"] = [{"type": "text",
                               "text": STEER_MARK + text}]
            return rec
        if et == "tool.call":
            name = ev.get("name", "?")
            args = ev.get("args") or ""
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            rec["role"] = "assistant"
            rec["content"] = [{"type": "text",
                               "text": f"[工具] {name}: {args[:120]}"}]
            return rec
        if et == "tool.result":
            out = ev.get("output") or ev.get("result") or ""
            if not isinstance(out, str):
                out = json.dumps(out, ensure_ascii=False)
            rec["role"] = "assistant"
            rec["content"] = [{"type": "text",
                               "text": f"[工具结果] {out[:120] or '（空）'}"}]
            return rec
    return None


def _sdk_wire_to_records(wire_path: Path) -> list[dict]:
    """SDK wire.jsonl → bridge 消息记录（旧→新，id=行号）。坏行跳过。"""
    records: list[dict] = []
    try:
        with open(wire_path, "r", encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(d, dict):
                    continue
                rec = _wire_line_to_msg(lineno, d)
                if rec is not None:
                    records.append(rec)
    except OSError:
        return []
    return records


def _sdk_sessions_root() -> Path:
    return Path.home() / ".kimi-code" / "sessions"


_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_valid_agent_id(agent_id: str) -> bool:
    """子代理 id 白名单（防路径穿越：拒绝 `..`、`/`、`\\` 与超长串）。"""
    return bool(agent_id and _AGENT_ID_RE.fullmatch(agent_id)
                and ".." not in agent_id)


def _safe_subdir(base: Path, name: str) -> Path | None:
    """解析 base/name 并要求 resolve 后仍在 base 内（防符号链接逃逸）。"""
    try:
        root = base.resolve()
        target = (root / name).resolve()
    except OSError:
        return None
    if target != root and root in target.parents:
        return target
    return None


def _wire_like_to_records(path: Path) -> list[dict]:
    """单文件转录 → canonical 记录（旧→新）。

    优先 wire_canonical（native 三类型嗅探 + 解析）；子代理 wire.jsonl
    （SDK/native CLI 的 `{"timestamp", "message": {"type", "payload"}}`
    协议帧）与 context.jsonl 兜底：
    - wire 帧带 TurnBegin/ContentPart/ToolCall/ToolResult 时逐帧转记录；
    - context.jsonl（OpenAI 消息行）复用 read_sdk_context 同款解析。
    """
    if wire_canonical.looks_native(path):
        return wire_canonical.parse_native_wire(path)
    records = _sdk_wire_to_records(path)
    if records:
        return records
    return _sdk_message_file_to_records(path)


def _sdk_message_file_to_records(path: Path) -> list[dict]:
    """SDK wire 协议帧 / context.jsonl 消息行 → canonical 记录（旧→新）。"""
    from datetime import timedelta, timezone as _tz
    tz8 = _tz(timedelta(hours=8))
    recs: list[dict] = []
    pending_tools: dict[str, int] = {}

    def _ts(d: dict) -> str:
        ts = d.get("timestamp") or d.get("time")
        if ts is None:
            return ""
        try:
            val = float(ts)
            if val > 1e12:
                val /= 1000.0
            return datetime.fromtimestamp(val, tz8).isoformat()
        except (TypeError, ValueError, OSError, OverflowError):
            return ""

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for lineno, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        created = _ts(d)
        # 1) SDK / kimi-cli wire 协议帧：{"timestamp":..., "message": {"type", "payload"}}
        msg = d.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("type"), str):
            mtype = msg["type"]
            payload = msg.get("payload")
            if isinstance(payload, dict):
                payload = {**payload, "type": payload.get("type") or mtype}
            else:
                payload = {"type": mtype}
            if mtype == "TurnBegin":
                text = _text_of(payload.get("user_input"))
                if text:
                    recs.append({"id": f"w{lineno}", "role": "user",
                                 "content": [{"type": "text", "text": text}],
                                 "created_at": created})
            elif mtype == "SteerInput":
                text = _text_of(payload.get("user_input"))
                if text:
                    recs.append({"id": f"w{lineno}", "role": "user",
                                 "content": [{"type": "text",
                                              "text": STEER_MARK + text}],
                                 "created_at": created})
            elif mtype in ("ContentPart", "TextPart", "ThinkPart"):
                ptype = payload.get("type")
                if ptype == "text" and payload.get("text"):
                    recs.append({"id": f"w{lineno}", "role": "assistant",
                                 "content": [{"type": "text",
                                              "text": str(payload["text"])}],
                                 "created_at": created})
                elif ptype == "think" and payload.get("think"):
                    recs.append({"id": f"w{lineno}", "role": "thinking",
                                 "content": [{"type": "text",
                                              "text": str(payload["think"])}],
                                 "created_at": created})
            elif mtype == "ToolCall":
                fn = payload.get("function") or {}
                name = fn.get("name") or payload.get("name") or "tool"
                args = fn.get("arguments")
                if args is None:
                    args = payload.get("args") or ""
                if not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False)
                cid = str(payload.get("id") or f"w{lineno}#c")
                recs.append({"id": cid, "role": "tool",
                             "content": [{"type": "text",
                                          "text": args[:400]}],
                             "created_at": created, "tool_name": str(name),
                             "tool_done": False})
                pending_tools[cid] = len(recs) - 1
            elif mtype == "ToolResult":
                rv = payload.get("return_value") or {}
                out = rv.get("output")
                if out is None:
                    out = rv.get("content") or payload.get("result") or ""
                if not isinstance(out, str):
                    out = _text_of(out) or json.dumps(out, ensure_ascii=False)
                cid = str(payload.get("tool_call_id") or "")
                idx = pending_tools.pop(cid, None) if cid else None
                if idx is not None and 0 <= idx < len(recs):
                    recs[idx]["content"] = [{"type": "text",
                                             "text": out[:400] or "（空）"}]
                    recs[idx]["tool_done"] = True
                elif out:
                    recs.append({"id": f"w{lineno}", "role": "tool",
                                 "content": [{"type": "text",
                                              "text": out[:400]}],
                                 "created_at": created, "tool_name": "tool",
                                 "tool_done": True})
            continue
        # 2) context.jsonl 消息行（{"role": "user"|"assistant"|"tool", ...}）
        role = d.get("role")
        if role == "user":
            text = _text_of(d.get("content"))
            if text:
                recs.append({"id": str(d.get("id") or f"c{lineno}"),
                             "role": "user",
                             "content": [{"type": "text", "text": text}],
                             "created_at": created})
        elif role == "assistant":
            content = d.get("content")
            texts: list[str] = []
            if isinstance(content, str):
                if content.strip():
                    texts.append(content)
            elif isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                        texts.append(str(b["text"]))
                    elif isinstance(b, dict) and b.get("type") == "think" and b.get("think"):
                        recs.append({"id": f"c{lineno}t", "role": "thinking",
                                     "content": [{"type": "text",
                                                  "text": str(b["think"])}],
                                     "created_at": created})
            if texts:
                recs.append({"id": str(d.get("id") or f"c{lineno}"),
                             "role": "assistant",
                             "content": [{"type": "text", "text": "\n".join(texts)}],
                             "created_at": created})
            for ti, tc in enumerate(d.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                name = fn.get("name") or tc.get("name") or "tool"
                args = fn.get("arguments")
                if args is None:
                    args = tc.get("args") or ""
                if not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False)
                cid = str(tc.get("id") or f"c{lineno}#c{ti}")
                recs.append({"id": cid, "role": "tool",
                             "content": [{"type": "text", "text": args[:400]}],
                             "created_at": created, "tool_name": str(name),
                             "tool_done": False})
                pending_tools[cid] = len(recs) - 1
        elif role == "tool":
            out = _text_of(d.get("content"))
            cid = str(d.get("tool_call_id") or "")
            idx = pending_tools.pop(cid, None) if cid else None
            if idx is not None and 0 <= idx < len(recs):
                if out:
                    recs[idx]["content"] = [{"type": "text",
                                             "text": out[:400]}]
                recs[idx]["tool_done"] = True
            elif out:
                recs.append({"id": f"c{lineno}", "role": "tool",
                             "content": [{"type": "text", "text": out[:400]}],
                             "created_at": created, "tool_name": "tool",
                             "tool_done": True})
    for idx in pending_tools.values():
        if 0 <= idx < len(recs):
            recs[idx]["tool_done"] = True
    return recs


def find_sdk_session_dir(session_id: str) -> Path | None:
    """定位会话目录（SDK context.jsonl 布局或 native agents/main 布局）。"""
    ctx = find_sdk_context(session_id)
    if ctx is not None:
        return ctx.parent
    from . import wire_canonical as _wc
    sd = _wc.find_session_dir(session_id)
    if sd is not None:
        return sd
    wire = _wc.locate_main_wire(session_id)
    if wire is not None:
        # native 布局 <session_dir>/agents/<agent>/wire.jsonl
        if wire.parent.parent.name == "agents":
            return wire.parent.parent.parent
        return wire.parent
    return None


def read_sdk_wire_records(path: Path) -> list[dict]:
    """公开只读解析入口（canonical 优先，SDK wire/context 兜底）。"""
    return _wire_like_to_records(path)


def read_subagent_turns(session_id: str, agent_id: str) -> tuple[Path, list[dict], dict] | None:
    """读取子代理只读转录：返回 (会话目录, 旧→新记录, meta)；不存在返 None。

    覆盖两种磁盘布局：
    - SDK 子代理：<session_dir>/subagents/<agent_id>/{wire.jsonl,context.jsonl,meta.json}
    - native 子代理：<session_dir>/agents/<agent_id>/wire.jsonl
    """
    if not is_valid_agent_id(agent_id) or agent_id == "main":
        return None
    sdir = find_sdk_session_dir(session_id)
    if sdir is None:
        return None
    for sub_name in ("subagents", "agents"):
        base = _safe_subdir(sdir, sub_name)
        if base is None:
            continue
        adir = _safe_subdir(base, agent_id)
        if adir is None or not adir.is_dir():
            continue
        wire = adir / "wire.jsonl"
        ctx = adir / "context.jsonl"
        target = wire if wire.is_file() else (ctx if ctx.is_file() else None)
        if target is None:
            continue
        if _safe_subdir(base, f"{agent_id}/{target.name}") is None:
            continue
        records = _wire_like_to_records(target)
        meta: dict = {}
        meta_path = adir / "meta.json"
        if meta_path.is_file() and _safe_subdir(base, f"{agent_id}/meta.json"):
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8",
                                                        errors="replace"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, json.JSONDecodeError):
                meta = {}
        return sdir, records, meta
    return None


def _fresh_cands(root: Path, pat: str) -> list[Path]:
    """glob 候选按 mtime 新→旧；根/权限异常回空（调用方继续下一模式）。"""
    try:
        return sorted(root.glob(pat), key=lambda p: p.stat().st_mtime,
                      reverse=True)
    except OSError:
        return []


def find_sdk_wire(session_id: str, work_dir: str = "") -> Path | None:
    """按 SDK 会话 id 定位 ~/.kimi-code 下的真源转录；多候选取 mtime 最新。

    canonical 归一（2026-11-25）：主线定位复用 wire_canonical
    （agents/main 优先的 swarm 归组同款语义 + ses_ 目录兼容）；旧 glob
    路径保留为兜底（测试 monkeypatch _sdk_sessions_root 的场景）。

    SDK 布局（2026-12-05 桥 SDK 会话 94e4a849 实证）：in-process SDK 自建
    会话只落 sessions/<cwd 哈希>/<sid>/context.jsonl，无 agents/main/
    wire.jsonl——旧口径恒 None 使 turns/history 读不到历史（app reconcile
    误标"未送达（服务端已丢弃）"）且 adopt_legacy 把已是 SDK 的会话误判
    旧档反复灌恢复 prompt。故补 context.jsonl 候选（含 share/sessions
    同店根，符号链接下等价）；读取端 _wire_to_records 按方言分流。"""
    wire = wire_canonical.locate_main_wire(session_id)
    if wire is not None:
        return wire
    sid = session_id.removeprefix("session_")
    pats = [f"*/session_{sid}/agents/main/wire.jsonl",
            f"*/session_{session_id}/agents/main/wire.jsonl"]
    for pat in pats:
        cands = _fresh_cands(_sdk_sessions_root(), pat)
        if cands:
            return cands[0]
    return find_sdk_context(session_id)


def find_sdk_context(session_id: str) -> Path | None:
    """SDK 会话转录定位：sessions/<cwd 哈希>/<sid>/context.jsonl。

    与 native 布局同层（*/session_<sid>/agents/main/wire.jsonl 的镜像），
    覆盖 in-process SDK 自建会话；~/.kimi-code/sessions 与
    sdk-share/sessions（POSIX 符号链接同店）两处都看，多候选取 mtime 最新。
    """
    from . import kimi_sdk_config as _ksc
    sid = session_id.removeprefix("session_")
    names = [sid, f"session_{sid}", f"session_{session_id}"]
    cands: list[Path] = []
    for root in (_sdk_sessions_root(), _ksc.native_sessions_root(),
                 _ksc.sdk_share_dir() / "sessions"):
        for name in names:
            for pat in (f"*/{name}/context.jsonl",
                        f"*/session_{name}/context.jsonl"):
                cands.extend(_fresh_cands(root, pat))
    fresh = [p for p in dict.fromkeys(cands) if p.is_file()]
    if not fresh:
        return None
    return max(fresh, key=lambda p: p.stat().st_mtime)


def _wire_to_records(path: Path) -> list[dict]:
    """wire 方言分流（canonical API 唯一出口）：

    native kimi CLI 方言 → wire_canonical.parse_native_wire（WireHistory.kt
    语义：system-reminder 过滤/工具卡折叠/swarm 主线归组）；
    SDK 方言 → 本模块旧粗提取（兼容保留，SDK 桥会话 wire 为 SDK 自写格式）。
    """
    if wire_canonical.looks_native(path):
        return wire_canonical.parse_native_wire(path)
    return _sdk_wire_to_records(path)


def sdk_history(session_id: str, page_size: int = 100,
                before_id: str = "") -> tuple[list[dict], int]:
    """SDK 会话 wire 直读历史：分页语义对齐 jsonl_store（最新在前）。"""
    path = find_sdk_wire(session_id)
    if path is None:
        return [], 0
    records = _wire_to_records(path)
    if not records:
        return [], 0
    items = records[::-1]
    if before_id:
        for i, m in enumerate(items):
            if m["id"] == before_id:
                items = items[i + 1:]
                break
    return items[:page_size], len(records)


def _write_messages_jsonl(session_id: str, records: list[dict]) -> int:
    """桥 messages 档重建：wire 直读 → 覆盖写桥 jsonl（SDK 会话的真源是 wire）。

    幂等（内容来自同一 wire 文件），覆盖写避免 ACP 时代 append 档与 wire
    并存导致 read_messages 双份返回。"""
    if not records:
        return 0
    _MSG_DIR.mkdir(parents=True, exist_ok=True)
    path = _MSG_DIR / f"{session_id}.jsonl"
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(path)
    return len(records)


# ---------- 旧档续聊（ACP 时代桥消息档，2026-12-05） ----------
# 背景（mac 9102 实证）：kimi 切 SDK 适配前桥自建的会话（ACP 子进程
# 时代）转录只在桥 messages/<sid>.jsonl，~/.kimi-code 无档案、原生服务
# 也不认。列表兜底标成 native → 发消息 500（auto-name 断言）；断言被
# 绕过则 SDK Session.create 同 id 建零历史空壳，且 read_messages 的档
# 重建会覆盖旧档——"能列不能聊、聊了丢历史"。处置：旧档迁出为
# .legacy.jsonl（防覆盖）+ 历史并入读取 + 首条 prompt 携带转录续上下文。
LEGACY_TRANSCRIPT_BUDGET = 60000
LEGACY_CARRY_HEAD = (
    "【会话历史迁入】本会话此前运行在旧版引擎上，原上下文无法原样恢复。"
    "下面是本会话已经发生过的完整对话记录，请把它当作你亲自参与的"
    "既有对话，在此基础上接着工作（不要复述、总结或评价它）：\n\n"
    "<历史记录>\n")
LEGACY_CARRY_TAIL = "\n</历史记录>\n\n以下是我的新消息：\n"


def _legacy_path(session_id: str) -> Path:
    return _MSG_DIR / f"{session_id}.legacy.jsonl"


def _parse_legacy_file(path: Path) -> list[dict]:
    """桥 messages 档（{role, content, created_at}）→ bridge 记录，旧→新，
    id=legacy-<行号>（与 wire 记录的行号 id 不撞）。坏行/非消息行跳过。"""
    records: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (not isinstance(d, dict)
                        or d.get("role") not in ("user", "assistant")):
                    continue
                text = _text_of(d.get("content"))
                if not text:
                    continue
                records.append({"id": f"legacy-{lineno}", "role": d["role"],
                                "content": [{"type": "text", "text": text}],
                                "created_at": d.get("created_at") or ""})
    except OSError:
        return []
    return records


def legacy_records(session_id: str) -> list[dict]:
    """会话的旧版桥消息档记录（旧→新）：已迁出的 .legacy.jsonl 优先；
    其次尚未迁出的 <sid>.jsonl——仅当会话还没有 wire 档时才看（有 wire
    时该文件是 read_messages 的重建缓存，不是旧档）。皆无回 []。"""
    recs = _parse_legacy_file(_legacy_path(session_id))
    if recs or find_sdk_wire(session_id) is not None:
        return recs
    return _parse_legacy_file(_MSG_DIR / f"{session_id}.jsonl")


def adopt_legacy(session_id: str) -> str:
    """旧档会话首次续聊：把 messages/<sid>.jsonl 迁出为 .legacy.jsonl
    （SDK 落档后 read_messages 重建会覆盖它），返回要前置进首条 prompt
    的转录前言；非旧档会话（已有真源转录 / 无旧档）回 "" 且不动任何文件。
    只在首条 prompt 携带一次——转录随该条消息落进 wire，后续 resume 自带。

    SDK 会话短路（2026-12-05 桥 SDK 会话 94e4a849 实证）：会话已是 SDK
    会话（find_sdk_wire 命中，或 sessions/*/<sid>/context.jsonl 存在）时
    一律不生成恢复 prompt——转录本就在 context.jsonl 里由 SDK 自带，重复
    前置 LEGACY_CARRY 曾使单条恢复 prompt 跑 8 小时堵死队列、且每条新消息
    反复触发【会话历史迁入】。旧档 ACP 会话（两处皆无转录）判定不变。"""
    if (find_sdk_wire(session_id) is not None
            or find_sdk_context(session_id) is not None):
        return ""
    plain = _MSG_DIR / f"{session_id}.jsonl"
    recs = _parse_legacy_file(plain)
    if not recs:
        return ""
    plain.replace(_legacy_path(session_id))
    transcript = "\n\n".join(
        f"[{r['role']}]\n{r['content'][0]['text']}" for r in recs)
    if len(transcript) > LEGACY_TRANSCRIPT_BUDGET:
        transcript = ("（更早的记录已省略）\n…"
                      + transcript[-LEGACY_TRANSCRIPT_BUDGET:])
    return LEGACY_CARRY_HEAD + transcript + LEGACY_CARRY_TAIL


class NativeSessionBusyError(RuntimeError):
    """native 会话正被原生服务（:58627）活跃占用——API 层据此回 40913
    （2026-12-05 owner 立项「native 会话活跃锁检测」）。

    与 _SdkHandle.ensure 内通用 RuntimeError 空壳防御区分：api_sessions
    send_prompt 对 busy 档必须 HTTP 层明确报错（绝不回落 SDK 建空壳），
    对普通防御断言维持原 500 语义不变。
    """

    def __init__(self, session_id: str, pid: int = 0):
        self.session_id = session_id
        self.pid = pid
        pid_txt = f"（pid {pid}）" if pid else ""
        super().__init__(
            f"会话在 Native 活跃中{pid_txt}，请关闭原生服务后再试")


class SDKConfigInvalidError(RuntimeError):
    """SDK 配置/会话初始化失败（脱敏消息），API 层回 HTTP 400 而非 500。"""


_SECRET_MASK_RE = re.compile(
    r"(?i)\b((?:sk|kimi|key|token|bearer)[-_a-z0-9]{12,}|"
    r"[a-f0-9]{32,})\b")


def _mask_secrets(text: object) -> str:
    """日志/异常文本脱敏：疑似 api_key/token/bearer 串以 *** 替换。"""
    return _SECRET_MASK_RE.sub("***", str(text or ""))


class _SdkHandle:
    """SDK 会话句柄：lazy 创建/恢复 + spawn 配置记账。

    独立于 KimiSdkSession 以便测试注入假 handle；run/steer/cancel 的
    SDK 细节全部收敛在此类，上层只面对同步方法与 async 生命周期。
    """

    def __init__(self) -> None:
        self.session = None          # kimi_agent_sdk.Session
        self.cfg: tuple | None = None
        self.spawn_pending = False
        self.error: str = ""
        self._ensure_args: tuple | None = None

    async def ensure(self, session_id: str, cwd: str, model: str,
                     permission_mode: str) -> None:
        """会话存续期只 spawn 一次（SDK 会话语义=常驻进程）；yolo 切换需重建。"""
        cfg = (model, permission_mode)
        self._ensure_args = (session_id, cwd, model, permission_mode)
        if self.session is not None:
            if self.cfg == cfg:
                return
            await self.close()
        # 空壳防御断言（kimi-native-proxy-01，2026-11-27 owner e2e 实证）：
        # native 会话（native_holder 命中或 ~/.kimi-code 档案存在但桥
        # meta 未标 bridge_owned）绝不允许走 SDK Session.create/resume——
        # SDK 布局下 resume 找不到 native 会话会静默建 7 行空壳（零历史）。
        # 正常路由下 native 会话在 api_sessions 已被代理分流，走到这里
        # 说明路由失效，必须 loud fail 而非静默空壳。
        from . import kimi_native_listing, kimi_native_lock
        _holder = kimi_native_lock.native_holder(session_id)
        if _holder is not None:
            raise NativeSessionBusyError(
                session_id, int(_holder.get("pid") or 0))
        meta = session_meta.get(session_id)
        if meta.get("origin") == "bridge_native":
            # NATIVE-FIRST-CREATE：桥经原生服务创建的会话，即使原生档案尚未
            # 落盘/原生服务暂时不可达，也绝不进 SDK 建空壳（路由失效时 loud fail）。
            raise NativeSessionBusyError(session_id)
        if meta.get("origin") != "bridge_owned":
            archived = any(n["id"] == session_id
                           for n in kimi_native_listing.scan())
            if not archived:
                # 扫描有 TTL 缓存且要求 state+wire 双全；直查目录兜底
                archived = wire_canonical.find_session_dir(session_id) is not None
            if archived:
                # 2026-12-05 锁检测扩展：档案在场但锁探针未命中（原生服务
                # 不持锁/未起）——同样明确报错，绝不静默建空壳。
                raise NativeSessionBusyError(session_id)
        self.spawn_pending = True
        try:
            # native-resume 接线（2026-11-27 owner 直修）：SDK 会话操作前
            # 就位桥自有 share 目录（POSIX sessions 符号链接同店 /
            # Windows 真实目录（junction/symlink 触发 WinError 448 致
            # turn 零产出，2026-12-01 X1 实证）+ 过滤版 config.toml），
            # 否则 SDK 读 ~/.kimi/config.toml 校验炸 / resume 落空壳。
            # kimi_cli.share.get_share_dir 每次调用时读 env，故此处设置
            # （幂等）即对后续 SDK 调用生效。工人交付了 kimi_sdk_config
            # 模块但未接线（死代码实证），此处补上调用点。
            # 容错：kimi_sdk_config 依赖 tomllib（py3.11+），旧解释器
            # （如测试环境 py3.9）导入失败时跳过接线——SDK 生产路径本就
            # 要求 py3.12 venv，不受影响。
            try:
                import os as _os
                from . import kimi_sdk_config as _ksc
                _os.environ["KIMI_SHARE_DIR"] = str(
                    _ksc.ensure_sdk_share_dir())
            except Exception:
                pass
            yolo = permission_mode in ("auto", "yolo")
            m = (model or "").strip() or None
            # 模型名正典化（2026-12-01 X1 LLMNotSet 初修 + 2026-12-04 复发根治）：
            # 池/客户端发的是裸 model_id（kimi-for-coding），SDK 按 config.models
            # 精确键查找（kimi-code/kimi-for-coding），裸名查不到 → 空 LLMModel →
            # LLMNotSet turn 零产出。初修一律补 kimi-code/ 前缀，但把第三方别名
            # auto:kimi 误写成 kimi-code/auto:kimi 同样查不到（2026-12-04 复发）。
            # 现改为精确命中优先、补前缀兜底（kimi_sdk_config.canonical_model_key）。
            from . import kimi_sdk_config as _ksc
            if m:
                m = _ksc.canonical_model_key(m) or None
            # 2026-12-07 LLMNotSet 复发（会话 85363469 实证）：客户端(1.1.25)
            # model 传空串（跟随 CLI）或传 CLI 别名 auto:kimi 时，m 为 None 或
            # 非 config.models 声明键 → SDK 无可用 LLM → turn 报「LLM not set」
            # 零产出（ac9ff16 兜底只覆盖非空且正典可命中的路径）。空/未知别名
            # 统一回落桥注册默认（声明过、SDK 可解析的键），保住首轮与续聊。
            if not m or m not in _ksc.effective_sdk_model_keys():
                m = _ksc.default_sdk_model() or None
            try:
                resumed = await _sdk.Session.resume(
                    _KaosPath(cwd), session_id=session_id, model=m, yolo=yolo)
                if resumed is None:
                    resumed = await _sdk.Session.create(
                        _KaosPath(cwd), session_id=session_id, model=m,
                        yolo=yolo)
            except (asyncio.CancelledError, NativeSessionBusyError):
                raise
            except Exception as e:
                await self.close()
                reason = _mask_secrets(str(e) or type(e).__name__)
                raise SDKConfigInvalidError(
                    f"SDK 配置/会话初始化失败：{reason}") from e
            self.session = resumed
            self.cfg = cfg
        finally:
            self.spawn_pending = False

    def sdk_id(self) -> str:
        return getattr(self.session, "id", "") or ""

    def session_unavailable(self) -> bool:
        """SDK 会话已关闭/不可用（进程内状态失同步）——send() 与 turn 自愈判断用。"""
        s = self.session
        return s is not None and bool(getattr(s, "_closed", False))

    def run(self, content: list):
        """SDK prompt 生成器（调用方需 async for 消费并自行处理 RunCancelled）。"""
        try:
            from kosong.message import TextPart
            parts = [TextPart(text=b["text"]) for b in content
                     if isinstance(b, dict) and b.get("type") == "text"
                     and b.get("text")]
        except ImportError:                      # 理论上 SDK 可用则 kosong 必在
            parts = []
        return self.session.prompt(parts or "")

    def steer(self, content: list) -> str:
        """mid-turn steer：注入 SDK  soul 队列，当前 step 结束并入上下文。"""
        try:
            from kosong.message import TextPart
            parts = [TextPart(text=b["text"]) for b in content
                     if isinstance(b, dict) and b.get("type") == "text"
                     and b.get("text")]
            text: object = parts or ""
        except ImportError:
            text = "\n".join(b.get("text", "") for b in content
                              if isinstance(b, dict) and b.get("type") == "text")
        soul = getattr(getattr(self.session, "_cli", None), "soul", None)
        steer_fn = getattr(soul, "steer", None)
        if steer_fn is None:
            return "sdk steer 不可用"
        steer_fn(text)
        return ""

    def cancel(self) -> None:
        self.session.cancel()

    async def close(self) -> None:
        s = self.session
        self.session = None
        self.cfg = None
        if s is not None:
            try:
                await s.close()
            except Exception:
                pass


def _is_sdk_context(path: Path) -> bool:
    """真源档案是 SDK 转录（context.jsonl）而非 SDK/native wire.jsonl。"""
    return path is not None and path.name == "context.jsonl"


def _strip_legacy_carry(session_id: str, recs: list[dict]) -> None:
    """就地剥掉首条 prompt 携带的旧档转录包裹（原地修改 recs）。

    adopt_legacy 把旧档转录前置进首条 prompt 时，旧档本身已并入读取，
    留着即整段重复；只剥 LEGACY_CARRY 包裹、保留用户当时真正发的原文。
    """
    if not (legacy_records(session_id) and recs
            and recs[0]["role"] == "user"
            and recs[0]["content"][0].get("text", "").startswith(
                LEGACY_CARRY_HEAD)):
        return
    txt = recs[0]["content"][0]["text"]
    user_txt = txt.split(LEGACY_CARRY_TAIL, 1)[-1] if LEGACY_CARRY_TAIL in txt else ""
    first = dict(recs[0])
    first["content"] = [dict(recs[0]["content"][0], text=user_txt)]
    recs[0] = first


def _context_records_from(session_id: str, path: Path) -> list[dict]:
    """context.jsonl → bridge 记录（旧→新）：优先 canonical 直读器
    （read_sdk_context，含 think/user 字符串归一），它只扫 sdk-share 根，
    find_sdk_wire 命中 ~/.kimi-code/sessions 直录时按同一语义回落本函数。"""
    recs = read_sdk_context(session_id)
    if recs:
        return recs
    out: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for i, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict) or d.get("role") not in ("user", "assistant"):
            continue        # _checkpoint/_usage 等簿记行跳过
        text = _text_of(d.get("content"))
        if not text:
            continue
        out.append({"id": str(d.get("id") or f"sdk{i}"), "role": d["role"],
                    "content": [{"type": "text", "text": text}],
                    "created_at": ""})
    return out


class KimiSdkSession:
    """与 KimiSession（ACP 版）同形：api 层（send/steer/interrupt/decide_*
    /read_messages/queue_state/pending_*）无感切换。"""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.hub = hub
        self.busy = False
        self.last_touch = time.time()
        self.queue: list[dict] = []
        self.active: dict | None = None
        self.pending_approvals: dict[str, dict] = {}
        self.pending_questions: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._handle = _SdkHandle()
        self._mode = "auto"
        self._task: asyncio.Task | None = None
        self._steer_seq = 0
        self._last_model = ""

    # ---------- 消息历史 ----------
    def _msg_path(self) -> Path:
        _MSG_DIR.mkdir(parents=True, exist_ok=True)
        return _MSG_DIR / f"{self.session_id}.jsonl"

    async def read_messages(self, page_size: int = 100,
                            before_id: str = "") -> tuple[list, int]:
        """SDK wire 直读分页（真源在 ~/.kimi-code，无需经桥 messages 档）。
        顺带幂等重建桥 messages 档：桥重启后 WS transcript.reset 快照读档，
        保持历史可见（档内容与 wire 一致，覆盖写不重复）。"""
        # 旧档续聊（2026-12-05）：ACP 时代的桥消息档并入——旧档在前、
        # 新档在后。尚无 wire 的旧会话此前恒空。
        legacy = legacy_records(self.session_id)
        path = find_sdk_wire(self.session_id)
        if path is None or _is_sdk_context(path):
            # 无 wire（in-process SDK 只落 context.jsonl）：旧档 + context。
            # 非空旧档曾在此直接返回、挡住调用方的 context.jsonl 兜底，
            # 续聊后的新轮次从读径消失（mac 9102 实证）。
            # context.jsonl 走 _context_records：read_sdk_context 只认
            # sdk-share 根，find_sdk_wire 现已能命中 ~/.kimi-code/sessions
            # 下的 SDK 布局——两条根都要覆盖（2026-12-05）。
            records = legacy + self._context_records()
            items = records[::-1]
            if before_id:
                for i, m in enumerate(items):
                    if m.get("id") == before_id:
                        items = items[i + 1:]
                        break
            return items[:page_size], len(records)
        records = _wire_to_records(path)
        if not records:
            return legacy[::-1][:page_size], len(legacy)
        records = legacy + records
        try:
            _write_messages_jsonl(self.session_id, records)
        except OSError:
            pass
        items = records[::-1]
        if before_id:
            for i, m in enumerate(items):
                if m.get("id") == before_id:
                    items = items[i + 1:]
                    break
        return items[:page_size], len(records)

    def _context_records(self) -> list[dict]:
        """SDK context.jsonl 记录（旧→新）。首条 prompt 携带的旧档转录
        （adopt_legacy 前置文本——旧档本身已并入，留着即整段重复）只剥
        包裹、保留用户当时真正发的原文。"""
        path = find_sdk_wire(self.session_id)
        if _is_sdk_context(path):
            recs = _context_records_from(self.session_id, path)
            _strip_legacy_carry(self.session_id, recs)
        else:
            recs = list(read_sdk_context(self.session_id) or [])
            _strip_legacy_carry(self.session_id, recs)
        return recs

    # ---------- 生命周期 ----------
    async def ensure_proc(self, model: str = "", permission_mode: str = "auto",
                          plan_mode: bool = False) -> None:
        self._mode = permission_mode
        self._last_model = model or ""
        meta = session_meta.get(self.session_id)
        wt = meta["worktree_path"] if meta["worktree_state"] == "ready" else ""
        cwd = wt or meta["cwd"] or str(Path.home())
        await self._handle.ensure(self.session_id, cwd, model, permission_mode)
        # 桥 meta 记录 SDK 会话 id 与能力标注（调度器对账/灰度排查用）
        sid = self._handle.sdk_id()
        meta_update = {}
        if sid and sid != meta.get("kimi_sdk_session_id"):
            meta_update["kimi_sdk_session_id"] = sid
        adapter = "kimi-agent-sdk"
        if meta.get("kimi_adapter") != adapter:
            meta_update["kimi_adapter"] = adapter
        cap = "steer=midturn,cancel=event"
        if meta.get("kimi_capabilities") != cap:
            meta_update["kimi_capabilities"] = cap
        if meta_update:
            session_meta.update(self.session_id, **meta_update)

    async def send(self, content: list, model: str, plan_mode: bool,
                   permission_mode: str) -> str:
        self.last_touch = time.time()
        async with self._lock:
            if self.busy:
                # 进程内状态失同步自愈：busy=True 但活动任务已结束/不存在
                # （SDK 已 closed 或 turn 中途崩而状态未复位）→ 复位直接起新轮，
                # 不把 prompt 排进永远没人消费的 queue。
                if self._task is None or self._task.done():
                    self.busy = False
                    self._task = None
                else:
                    if len(self.queue) >= QUEUE_LIMIT:
                        return "queue_full"
                    self.queue.append({"prompt_id": uuid.uuid4().hex,
                                       "content": content, "model": model,
                                       "created_at": _utc_now(),
                                       "plan_mode": plan_mode,
                                       "permission_mode": permission_mode})
                    return "queued"
            await self.ensure_proc(model, permission_mode, plan_mode)
            await self._run(content)
            return "running"

    async def _run(self, content: list) -> None:
        self.active = {"content": content, "created_at": _utc_now()}
        self.busy = True
        await self.hub.work_changed(self.session_id, True)
        self._task = asyncio.create_task(self._turn(content))

    async def _turn(self, content: list) -> None:
        aggregator = _MessageAggregator(self)
        cancelled = False
        timed_out = False
        # 看门狗按会话来源分流（2026-12-08 owner 裁定）：账本派工（dispatch_id
        # 非空）保留 600s 工人时限；owner 手开普通对话默认不设限，跑重活不被砍。
        try:
            from . import session_meta as _sm
            _disp = ((_sm.get(self.session_id) or {}).get("dispatch_id")
                     or "")
        except Exception:
            _disp = ""
        kind = "worker" if (_disp or "").strip() else "user"
        limit = turn_timeout_for(_disp)
        try:
            if limit > 0:
                await asyncio.wait_for(self._consume(aggregator, content),
                                       limit)
            else:
                await self._consume(aggregator, content)
        except asyncio.TimeoutError:
            timed_out = True
            await self._on_turn_timeout(limit, kind, _disp)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            cancelled = _is_cancelled(e)
            if not cancelled:
                # busy 一致性：本 _turn 即将结束（唯一收尾路径），再 broadcast
                # 时 GET /sessions/{id} 读到的 busy 必须已复位，不得出现
                # 「failed 已广播但 busy 仍 True」的失同步窗口（A3）。
                self.busy = False
                self._task = None
                # LLM 级失败可见（A4 兜底）：provider 错误/429/超时等 SDK 未发
                # StepRetry 的终态异常，以 llm.failed op 体现（SDK 有 StepRetry
                # 重试信号时走 _MessageAggregator 的 llm.retry，两者不重复）。
                await self.hub.broadcast_ops(self.session_id, [
                    _llm_failed_ops(e),
                    {"op": "turn.upsert", "turn": {
                        "state": "failed",
                        "error": f"kimi turn 失败: {e}"}}])
                # 失败可观测（会话 9557653c 实证：三次 prompt 200 但零日志零
                # audit）：写 uvicorn 日志 + 落 kimi_turn_failed 审计事件。
                log.exception("kimi turn failed sid=%s", self.session_id)
                await self._audit_turn_failed(e)
        if cancelled:
            await self.hub.broadcast_ops(self.session_id, [
                {"op": "turn.upsert", "turn": {"state": "cancelled"}}])
        async with self._lock:
            self.active = None
            # 子代理收尾（A5）：SDK wire 的 TurnEnd 无负载、无法区分主/子
            # 轮次，未收到子代理 TurnEnd 的实例在此统一补 subagent.finished。
            try:
                fin_ops = aggregator.flush_subagents()
                if fin_ops:
                    await self.hub.broadcast_ops(self.session_id, fin_ops)
            except Exception:
                pass
            if not cancelled and not timed_out and self.queue:
                nxt = self.queue.pop(0)
                content = nxt["content"]
                if nxt.pop("steered", False):
                    content = _inject_prefix(content)
                try:
                    await self.ensure_proc(nxt["model"], nxt["permission_mode"],
                                           nxt["plan_mode"])
                    await self._run(content)
                    return
                except Exception as e:
                    self.busy = False
                    self._task = None
                    await self.hub.broadcast_ops(self.session_id, [
                        _llm_failed_ops(e),
                        {"op": "turn.upsert", "turn": {
                            "state": "failed",
                            "error": f"kimi turn 失败: {e}"}}])
                    log.exception("kimi queued turn failed sid=%s",
                                  self.session_id)
            self.busy = False
            self._task = None
            # Managed Exec：turn 收尾检查未完成 awaited executions（同 claude 路径）
            try:
                from . import execution_registry
                verdict = await execution_registry.registry.on_turn_done(
                    self.session_id)
                if verdict.get("awaited"):
                    self._awaiting_exec = verdict["awaited"]
            except Exception:
                pass
            # Turn-end 审计钩子：交付声明三对照（声称交付+零提交→自动追投）
            try:
                from . import turn_end_audit
                await turn_end_audit.audit_turn_end(self.session_id)
            except Exception:
                pass
            await self.hub.work_changed(self.session_id, False)

    async def _consume(self, aggregator: "_MessageAggregator",
                       content: list) -> None:
        """SDK wire 流消费（单条 prompt 的执行体，受 turn 看门狗计时）。

        SDK 状态自愈（会话 9557653c 实证）：SessionStateError（already
        running / closed）或 session 已 _closed 时关闭旧 Session 重建并重试
        一次；重试仍失败才向上抛（走 _turn 失败可观测路径）。"""
        for attempt in range(2):
            try:
                async for msg in self._handle.run(content):
                    await aggregator.feed_async(msg)
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                unavailable = getattr(self._handle, "session_unavailable",
                                      lambda: False)
                retryable = (attempt == 0 and
                             (unavailable() or _is_sdk_state_error(e)))
                if not retryable:
                    raise
                # 自愈：关闭旧 Session 重建后重试一次（失败走失败可观测路径）
                try:
                    await self._handle.close()
                    await self.ensure_proc(self._last_model or "", self._mode)
                except Exception:
                    pass

    async def _on_turn_timeout(self, limit: float, kind: str = "worker",
                               dispatch_id: str = "") -> None:
        """turn 超时处置：广播 failed、取消 SDK 运行、落审计事件（队列续跑）。"""
        env_name = ("KIMI_SDK_TURN_TIMEOUT_S" if kind == "worker"
                    else "KIMI_SDK_USER_TURN_TIMEOUT_S")
        await self.hub.broadcast_ops(self.session_id, [
            {"op": "turn.upsert", "turn": {
                "state": "failed",
                "error": (f"kimi turn 超时（>{int(limit)}s，"
                          f"{env_name} 可调）——已取消本轮，"
                          "队列继续；长任务请拆分或调大阈值")}}])
        try:
            self._handle.cancel()
        except Exception:
            pass
        try:
            from . import audit
            audit.log_event(event="kimi_turn_timeout",
                            endpoint="kimi_sdk_backend",
                            summary=(f"turn timeout sid={self.session_id[:8]} "
                                     f"kind={kind} "
                                     f"dispatch_id={dispatch_id or '-'} "
                                     f"limit={int(limit)}s"),
                            session_id=self.session_id,
                            timeout_s=int(limit))
        except Exception:
            pass
        try:
            from . import execution_registry
            await execution_registry.registry._emit(
                {"session_id": self.session_id}, "turn_timeout",
                {"session_id": self.session_id, "timeout_s": int(limit),
                 "note": "单条 prompt 执行超过阈值，已标 failed 并取消，"
                         "队列不堵"})
        except Exception:
            pass

    async def _audit_turn_failed(self, e: BaseException) -> None:
        """turn 失败可观测性：落 kimi_turn_failed 审计事件（异常全 try/except，
        不得阻断 turn 收尾）。异常路径同样由 _turn 收尾执行 turn_end_audit。"""
        try:
            from . import audit
            audit.log_event(
                event="kimi_turn_failed",
                endpoint="kimi_sdk_backend",
                summary=(f"kimi turn failed sid={self.session_id[:8]}: "
                         f"{type(e).__name__}: {e}")[:300],
                session_id=self.session_id,
                error=str(e)[:200],
                error_type=type(e).__name__)
        except Exception:
            pass

    # ---------- 审批：manual 出 app 审批卡；放权（yolo）SDK 自动 approve ----------
    async def _handle_approval(self, req) -> None:
        if self._mode in ("auto", "yolo"):
            try:
                req.resolve("approve_for_session")
            except Exception:
                req.resolve("approve")
            return
        entry_id = uuid.uuid4().hex[:12]
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self.pending_approvals[entry_id] = {
            "fut": fut, "tool_input": {}, "approval_id": entry_id,
            "tool_name": getattr(req, "sender", "") or "kimi",
            "action": getattr(req, "action", "") or "execute",
            "tool_input_display": {"summary": getattr(req, "description", "")[:120]},
            "created_at": _utc_now(),
        }
        await self.hub.broadcast_ops(self.session_id, [])
        try:
            decision = await asyncio.wait_for(fut, 600)
        except asyncio.TimeoutError:
            decision = {"behavior": "deny", "message": "审批超时"}
        finally:
            self.pending_approvals.pop(entry_id, None)
        behavior = (decision or {}).get("behavior")
        try:
            if behavior == "allow":
                req.resolve("approve_always")
            else:
                req.resolve("reject", (decision or {}).get("message", ""))
        except Exception:
            try:
                req.resolve("approve" if behavior == "allow" else "reject")
            except Exception:
                pass

    def decide_approval(self, approval_id: str, approved: bool) -> bool:
        entry = self.pending_approvals.get(approval_id)
        if not entry or entry["fut"].done():
            return False
        entry["fut"].set_result(
            {"behavior": "allow" if approved else "deny",
             "message": "" if approved else "用户拒绝"})
        return True

    def decide_question(self, question_id: str, answers: dict) -> bool:
        entry = self.pending_questions.get(question_id)
        if not entry or entry["fut"].done():
            return False
        entry["fut"].set_result(answers or {})
        return True

    # ---------- steer/cancel ----------
    async def steer(self, prompt_ids: list[str]) -> tuple[list[str], str]:
        """mid-turn steer：消息注入 SDK soul steer 队列，当前 step 结束
        后并入上下文（SteerInput wire 事件 + STEER_MARK 前缀落 jsonl）。
        SDK soul 无 steer 时降级排队注入（当前轮结束后自动续发）。"""
        async with self._lock:
            if not self.busy or self.active is None:
                return [], "no active turn to steer"
            by_id = {q["prompt_id"]: q for q in self.queue}
            requested_ids = list(dict.fromkeys(prompt_ids))
            missing = [pid for pid in requested_ids if pid not in by_id]
            if missing:
                return [], "queued prompt(s) not found: " + ", ".join(missing)
            steered_now: list[str] = []
            for pid in requested_ids:
                entry = by_id[pid]
                if entry.get("steered"):
                    continue
                err = self._handle.steer(entry["content"])
                if err:
                    # SDK soul 无 steer：降级排队注入（steered 提到队首，
                    # 当前轮结束后 _turn flush 自动续发，ACP 时代语义）
                    entry["steered"] = True
                    self.queue.remove(entry)
                    self.queue.insert(0, entry)
                    steered_now.append(pid)
                    continue
                entry["steered"] = True
                self.queue.remove(entry)
                steered_now.append(pid)
            self._steer_seq += 1
            try:
                await self.hub.broadcast_ops(self.session_id, [
                    {"op": "steer.injected", "prompt_ids": steered_now,
                     "position": self._steer_seq}])
            except Exception:
                pass
            return steered_now, ""

    async def interrupt(self) -> None:
        self._handle.cancel()
        await self.stop()
        self.busy = False
        self.active = None
        self.queue.clear()
        await self.hub.broadcast_ops(
            self.session_id,
            [{"op": "turn.upsert", "turn": {"state": "cancelled"}}])
        await self.hub.work_changed(self.session_id, False)

    async def stop(self) -> None:
        await self._handle.close()

    def queue_state(self) -> dict:
        return {"queued": [{"prompt_id": q["prompt_id"], "content": q["content"],
                            "created_at": q.get("created_at", "")}
                           for q in self.queue],
                "active": self.active}


class _MessageAggregator:
    """SDK WireMessage 流 → app 可见 op + messages jsonl 记录（帧级）。

    状态型事件直接译 op；text/think/toolCall 累计成帧，TurnEnd 时 flush
    全量帧 + 追加 jsonl 记录（历史可见的根因修复：ACP 时代只落正文回调，
    工具调用/steer 全丢）。
    """

    def __init__(self, sess: "KimiSdkSession") -> None:
        self._sess = sess
        self._text: list[str] = []
        self._think: list[str] = []
        self._tools: list[str] = []
        # 子代理生命周期状态（agent_id → {"type", "usage", "finished"}），
        # subagent.started/event/finished 结构化 op 与 token 窗口累积用。
        self._subagent_state: dict[str, dict] = {}

    async def feed_async(self, msg) -> None:
        """SDK WireMessage 分派：审批走桥标准通道，其余译 op 广播 + 落 jsonl。"""
        if _is_approval_request(msg):
            await self._sess._handle_approval(msg)
            return
        ops = self.feed(msg)
        if not ops:
            return
        await self._sess.hub.broadcast_ops(self._sess.session_id, ops)
        wrote = False
        try:
            with self._sess._msg_path().open("a", encoding="utf-8") as f:
                for op in ops:
                    if op.get("role"):      # 消息记录行
                        f.write(json.dumps(op, ensure_ascii=False) + "\n")
                        wrote = True
        except OSError:
            pass
        # 活性信号：每帧 wire 事件都上报（节流 5s 在 wire_activity），写档
        # 成功则以档为 wire 真源携带 mtime/size；CLI 自管 wire 时档缺省。
        try:
            from . import wire_activity
            wire_activity.notify(
                self._sess.session_id,
                self._sess._msg_path() if wrote else None,
                turn_hint="running")
        except Exception:
            pass

    def feed(self, msg) -> list[dict]:
        name = type(msg).__name__
        if name == "TurnBegin":
            self._reset()
            return [{"op": "turn.upsert", "turn": {"state": "running"}}]
        if name == "TurnEnd":
            try:
                from . import wire_activity
                wire_activity.notify(self._sess.session_id, None,
                                     turn_hint="completed")
            except Exception:
                pass
            return self._flush()
        if name == "SteerInput":
            text = STEER_MARK + _text_of(getattr(msg, "user_input", ""))
            rec = {"id": "", "role": "user", "created_at": _utc_now(),
                   "content": [{"type": "text", "text": text}]}
            return [{"op": "steer.injected", "prompt_ids": []}, rec]
        if name == "StepBegin":
            return [{"op": "step.begin", "n": getattr(msg, "n", 0)}]
        if name == "StepInterrupted":
            return [{"op": "step.interrupted"}]
        if name == "StepRetry":
            # LLM 重试信号（kimi_cli/wire/types.py StepRetry：step 尝试失败
            # 将重试）——广播结构化 llm.retry，客户端可见重试进度与原因。
            # 字段 dump 优先（真实 pydantic wire 模型）、getattr 兜底。
            d = _dump(msg)

            def _f(key, default):
                v = d.get(key)
                return default if v is None else v

            return [{"op": "llm.retry",
                     "attempt": _f("next_attempt", 0),
                     "max": _f("max_attempts", 0),
                     "step": _f("n", 0),
                     "wait_s": _f("wait_s", 0.0),
                     "reason": _f("error_type", "") or "",
                     "status_code": _f("status_code", None)}]
        if name in ("CompactionBegin", "CompactionEnd"):
            return [{"op": "compaction." +
                     ("begin" if name == "CompactionBegin" else "end")}]
        if name == "StatusUpdate":
            return [{"op": "status", "snapshot": _dump(msg)}]
        if name == "SubagentEvent":
            return self._subagent_ops(msg)
        if name == "ToolCall":
            self._tools.append(_tool_summary(msg))
            return []
        if name == "ToolCallPart":
            return []
        if name == "ToolResult":
            rec = self._tool_result(msg)
            if rec is not None:
                return [rec]
            return []
        # kosong ContentPart：TextPart/ThinkPart（StepBegin 时 flush）
        if isinstance(msg, dict):
            d = msg
        else:
            d = msg if not hasattr(msg, "model_dump") else msg.model_dump()
        if isinstance(d, dict):
            if d.get("type") == "text" and d.get("text"):
                self._text.append(str(d["text"]))
                return []
            if d.get("type") == "think" and d.get("think"):
                self._think.append(str(d["think"]))
                return []
        return []

    def _resolve_subagent_model_fallback(self, agent_id: str) -> tuple[str, str]:
        """一次性磁盘/父会话模型兜底（Kimi legacy SDK 事件流不带 model）。"""
        from .api_sessions import _resolve_kimi_subagent_model
        sid = getattr(self._sess, "session_id", "")
        meta: dict = {}
        try:
            sdir = find_sdk_session_dir(sid)
        except Exception:
            sdir = None
        if sdir is not None:
            for sub_name in ("subagents", "agents"):
                mp = sdir / sub_name / agent_id / "meta.json"
                if not mp.is_file():
                    continue
                try:
                    loaded = json.loads(mp.read_text(
                        encoding="utf-8", errors="replace"))
                    if isinstance(loaded, dict):
                        meta = loaded
                except (OSError, json.JSONDecodeError):
                    meta = {}
                break
        try:
            return _resolve_kimi_subagent_model(meta, None, sid)
        except Exception:
            return "", ""

    def _subagent_ops(self, msg) -> list[dict]:
        """SubagentEvent → 结构化 subagent.* op（A5）。

        wire 形状（kimi_cli/wire/types.py SubagentEvent）：
        parent_tool_call_id / agent_id / subagent_type / event（完整 Event
        联合）。子代理的 token 窗口用量在 wire 里可见——其嵌套事件流含
        StatusUpdate（context_usage/context_tokens/max_context_tokens/
        token_usage），随 subagent.event 逐条带出并按 agent_id 累积，
        客户端可据此显示每个子代理的"分窗口"。
        保留原 {"op":"subagent","event":全量 dump} 转发（兼容旧客户端）。
        """
        d = _dump(msg)
        # 字段兜底直读：_dump 优先 model_dump，但测试假消息/旧 SDK 形态
        # 可能只有属性——agent_id 等关键字段 getattr 兜底，缺失不得丢。
        def _fld(key, default=""):
            v = d.get(key)
            if v is None:
                v = getattr(msg, key, None)
            return default if v is None else v

        agent_id = str(_fld("agent_id") or _fld("parent_tool_call_id"))
        sub_type = str(_fld("subagent_type"))
        parent = str(_fld("parent_tool_call_id"))
        model = ""
        for _cand in (d, getattr(msg, "event", None)):
            _m = _cand.get("model") if isinstance(_cand, dict) else (
                getattr(_cand, "model", "") if _cand is not None else "")
            if isinstance(_m, str) and _m.strip():
                model = _m.strip()
                break
        # 兼容旧客户端：原样全量转发仍在；结构化 op 追加在后。
        ops: list[dict] = [{"op": "subagent", "event": d}]
        st = self._subagent_state.setdefault(agent_id, {})
        if model:
            st["model"] = model
        elif not st.get("model") and not st.get("model_resolved_tried"):
            # 每个 agent_id 最多查一次磁盘/父会话（避免逐条 StatusUpdate 读盘）。
            st["model_resolved_tried"] = True
            resolved, _src = self._resolve_subagent_model_fallback(agent_id)
            if resolved:
                st["model"] = resolved
        if sub_type:
            st["type"] = sub_type
        raw_ev = getattr(msg, "event", None)
        # 内层事件类型优先取原生对象类名：kimi-agent-sdk 0.0.6 的
        # SubagentEvent._serialize_event 用 model_dump()（非 mode="json"），
        # dump 出的 event 是无 type 的裸 payload（如 StatusUpdate 只有
        # context_usage 等键），仅凭 inner.get("type") 会恒空。
        raw_name = type(raw_ev).__name__ if raw_ev is not None else ""
        inner_ev = d.get("event")
        if not isinstance(inner_ev, dict):
            inner_ev = _dump(raw_ev) if raw_ev is not None else {}
        inner = dict(inner_ev) if isinstance(inner_ev, dict) else {}
        inner_type = ""
        if raw_ev is None or isinstance(raw_ev, dict) or not raw_name:
            inner_type = str(inner.get("type") or "")
        else:
            inner_type = raw_name
        if inner_type and not inner.get("type"):
            inner["type"] = inner_type
            if isinstance(d.get("event"), dict):
                d["event"] = {**d["event"], "type": inner_type}
        if inner_type == "StatusUpdate":
            # 子代理 token 窗口快照（kimi_cli StatusUpdate 字段）
            for k in ("context_usage", "context_tokens",
                      "max_context_tokens"):
                v = inner.get(k)
                if v is not None:
                    st[k] = v
            usage = inner.get("token_usage")
            if isinstance(usage, dict):
                st["token_usage"] = {
                    "input": usage.get("input", usage.get("input_other", 0)),
                    "output": usage.get("output", 0)}
        if inner_type == "TurnEnd":
            # 嵌套事件流里显式的子代理轮次结束（SDK 透传子代理 TurnEnd 时）。
            if not st.get("started"):
                st["started"] = True
                ops.insert(0, {"op": "subagent.started", "agent_id": agent_id,
                               "subagent_type": sub_type,
                               "parent_tool_call_id": parent,
                               "model": st.get("model", ""),
                               "usage": _subagent_usage(st)})
            st["finished"] = True
            ops.append({"op": "subagent.finished", "agent_id": agent_id,
                        "subagent_type": sub_type,
                        "parent_tool_call_id": parent,
                        "model": st.get("model", ""),
                        "usage": _subagent_usage(st)})
            return ops
        if not st.get("started"):
            # 首次见到该 agent_id → started 事件（子代理启动可见）；
            # 不提前 return——首条事件的 subagent.event 与 usage 同样要发。
            st["started"] = True
            ops.insert(0, {"op": "subagent.started", "agent_id": agent_id,
                           "subagent_type": sub_type,
                           "parent_tool_call_id": parent,
                           "model": st.get("model", ""),
                           "usage": _subagent_usage(st)})
        ops.append({"op": "subagent.event", "agent_id": agent_id,
                    "subagent_type": sub_type, "parent_tool_call_id": parent,
                    "model": st.get("model", ""),
                    "event_type": inner_type, "event": inner,
                    "usage": _subagent_usage(st)})
        return ops

    def flush_subagents(self) -> list[dict]:
        """turn 收尾：为未收到 TurnEnd 的子代理补 subagent.finished op。

        TurnEnd wire 无负载、无法区分主/子代理轮次，故子代理 finished 在
        _turn 收尾统一补发（SDK wire 数据源限制，见交付报告）。"""
        ops = []
        for agent_id, st in self._subagent_state.items():
            if st.get("finished"):
                continue
            st["finished"] = True
            ops.append({"op": "subagent.finished", "agent_id": agent_id,
                        "subagent_type": st.get("type", ""),
                        "model": st.get("model", ""),
                        "usage": _subagent_usage(st)})
        return ops

    def _tool_result(self, msg) -> dict | None:
        rv = getattr(msg, "return_value", None)
        content = getattr(rv, "content", None)
        text = ""
        is_error = False
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts = []
            for part in content:
                t = getattr(part, "text", None)
                if t:
                    parts.append(str(t))
            text = "\n".join(parts)
        if not text and rv is not None:
            d = getattr(rv, "model_dump", None)
            if callable(d):
                try:
                    text = json.dumps(d(), ensure_ascii=False)[:200]
                except (TypeError, ValueError):
                    text = ""
        err = getattr(rv, "error", None)
        if err:
            is_error = True
            text = (text + " " if text else "") + str(err)
        return {"id": "", "role": "assistant", "created_at": _utc_now(),
                "content": [{"type": "text",
                             "text": f"[工具结果{'·错误' if is_error else ''}] "
                                     f"{text[:120] or '（空）'}"}]}

    def _flush(self) -> list[dict]:
        ops: list[dict] = []
        if self._think:
            think = "\n".join(self._think).strip()
            if think:
                ops.append({"op": "frame.upsert", "frame": {
                    "kind": "think", "text": think}})
        if self._text:
            text = "".join(self._text).strip()
            if text:
                ops.append({"op": "frame.upsert", "frame": {
                    "kind": "text", "text": text}})
        for tool in self._tools:
            ops.append({"op": "frame.upsert", "frame": {"kind": "tool",
                                                        "text": tool}})
        body = "\n".join(o["frame"]["text"] for o in ops
                         if o.get("op") == "frame.upsert")
        if body:
            rec = {"id": "", "role": "assistant", "created_at": _utc_now(),
                   "content": [{"type": "text", "text": body}]}
            ops.append(rec)
        ops.append({"op": "turn.upsert", "turn": {"state": "completed"}})
        self._reset()
        return ops

    def _reset(self) -> None:
        self._text = []
        self._think = []
        self._tools = []


def _dump(msg) -> dict:
    try:
        return msg.model_dump()
    except Exception:
        return {"type": type(msg).__name__}


def _is_cancelled(e: BaseException) -> bool:
    if type(e).__name__ == "RunCancelled":
        return True
    return isinstance(e, asyncio.CancelledError)


def _is_sdk_state_error(e: BaseException) -> bool:
    """SDK 会话状态错误（SessionStateError: already running / closed）→ 可自愈重建。"""
    if type(e).__name__ != "SessionStateError":
        return False
    msg = str(e)
    return "already running" in msg or "closed" in msg


def _llm_failed_ops(e: BaseException) -> dict:
    """turn 级 LLM 失败 op（A4 兜底）：SDK 未发 StepRetry 的终态异常
    （provider 错误/429/超时/LLMNotSet 等）以 llm.failed op 广播。"""
    return {"op": "llm.failed",
            "reason": type(e).__name__,
            "error": str(e)[:300]}


def _subagent_usage(st: dict) -> dict:
    """子代理 token 窗口快照（wire 可见字段直取；无则空 dict）。"""
    usage = {k: st[k] for k in ("context_usage", "context_tokens",
                                "max_context_tokens", "token_usage")
             if k in st}
    return usage


def _is_approval_request(msg) -> bool:
    return type(msg).__name__ == "ApprovalRequest" or hasattr(msg, "resolve") \
        and hasattr(msg, "tool_call_id")


def _inject_prefix(content: list) -> list:
    """给注入消息加前导标记（取首个 text 块前置，无 text 块则插入）。"""
    out = list(content)
    for i, block in enumerate(out):
        if isinstance(block, dict) and block.get("type") == "text":
            out[i] = {**block, "text": STEER_MARK + block.get("text", "")}
            return out
    out.insert(0, {"type": "text", "text": STEER_MARK})
    return out


class KimiSdkRegistry:
    """与 KimiRegistry/Registry 同形：get/busy/sessions/pending_interaction。"""

    def __init__(self):
        self.sessions: dict[str, KimiSdkSession] = {}

    def get(self, session_id: str) -> KimiSdkSession:
        s = self.sessions.get(session_id)
        if not s:
            s = KimiSdkSession(session_id)
            self.sessions[session_id] = s
        return s

    def busy(self, session_id: str) -> bool:
        s = self.sessions.get(session_id)
        return bool(s and s.busy)

    def pending_interaction(self, session_id: str) -> str:
        s = self.sessions.get(session_id)
        if not s:
            return "none"
        if s.pending_approvals:
            return "approval"
        if s.pending_questions:
            return "question"
        return "none"


registry = KimiSdkRegistry()


def _sdk_context_path(session_id: str) -> Path | None:
    """SDK 会话转录 context.jsonl 定位：sdk-share/sessions/*/<sid>/。"""
    from .kimi_sdk_config import sdk_share_dir
    root = sdk_share_dir() / "sessions"
    if not root.is_dir():
        return None
    for sid in dict.fromkeys((session_id,
                              session_id.removeprefix("session_"))):
        hits = sorted(root.glob(f"*/{sid}/context.jsonl"))
        if hits:
            return hits[0]
    return None


def sdk_context_usage(session_id: str) -> tuple[int, int]:
    """SDK 会话 context_tokens：context.jsonl 最后一条 _usage.token_count。

    GET /sessions/{id} 的 usage 对 kimi SDK 会话曾恒 0（jsonl_store 读的是
    claude 转录，SDK 会话不落该档）——调度器/客户端据此判"零产出"。真源
    是 SDK 转录的 _usage 簿记行（2026-12-01 X1 实证 token_count 字段）。
    无档/无簿记返回 (0, 0)；limit 沿用 claude context_limit 兜底链。"""
    path = _sdk_context_path(session_id)
    if path is None:
        return 0, 0
    import json as _json
    tokens = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or '"_usage"' not in line:
                    continue
                try:
                    d = _json.loads(line)
                except _json.JSONDecodeError:
                    continue
                if d.get("role") == "_usage" and d.get("token_count"):
                    try:
                        tokens = int(d["token_count"])
                    except (TypeError, ValueError):
                        pass
    except OSError:
        return 0, 0
    if not tokens:
        return 0, 0
    from . import jsonl_store
    return tokens, jsonl_store.context_limit()


def read_sdk_context(session_id: str) -> list[dict] | None:
    """SDK 会话转录直读：sdk-share/sessions/*/<sid>/context.jsonl。

    桥重启后 registry 失档，turns/messages 读径全空——但 SDK 转录一直在
    context.jsonl（beelink 实证：回复 pong 在档而 API 返 0）。返回
    canonical 记录（旧→新，wire_canonical 同款 {id, role, content,
    created_at}）；无档返回 None（调用方继续回落）。
    """
    import json as _json
    path = _sdk_context_path(session_id)
    if path is None:
        return None
    recs: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for i, line in enumerate(lines):
        try:
            d = _json.loads(line)
        except _json.JSONDecodeError:
            continue
        role = d.get("role")
        if role not in ("user", "assistant"):
            continue  # _checkpoint/_usage 等簿记行跳过
        content = d.get("content")
        if isinstance(content, str):
            # SDK 转录 user 行为纯字符串（assistant 为块列表），曾整体丢弃
            # 致 user 消息从读径消失（X1 端到端实证）
            content = [{"type": "text", "text": content}]
        blocks = content or []
        texts, thinks = [], []
        for b in blocks if isinstance(blocks, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and b.get("text"):
                texts.append({"type": "text", "text": str(b["text"])})
            elif b.get("type") == "think" and b.get("think"):
                thinks.append({"type": "text", "text": str(b["think"])})
        rid = str(d.get("id") or f"sdk{i}")
        if thinks:
            recs.append({"id": f"{rid}t", "role": "thinking",
                         "content": thinks, "created_at": ""})
        if texts:
            recs.append({"id": rid, "role": role,
                         "content": texts, "created_at": ""})
    return recs
