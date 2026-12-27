"""canonical wire 解析器：native kimi CLI wire.jsonl → 桥消息记录（唯一格式出口）。

背景（2026-11-25 owner 拍板 A 正典版）：kimi 桥归一后全端走 9102 读消息，
SDK 方言粗提取（kimi_sdk_backend._wire_line_to_msg）把 system-reminder/工具
原始 JSON 全漏进显示流（Mac 端"乱七八糟"实证）。native kimi CLI 方言的成熟
解析语义在桌面端 WireHistory.kt（/Users/cherrot/kimi-desktop/.../WireHistory.kt，
安卓同款语义各自实现）。本模块把 WireHistory 的解析语义逐条移植为纯函数，
桥出 canonical 消息 API，现端+未来 iOS/Win 都吃这一个，消灭"每端一个解析器"。

输入：native wire.jsonl 的权威消息流（context.append_message 的 user 消息 +
context.append_loop_event 的 content.part/tool.call/tool.result 内容块 +
agent.message.appended 完整对话流），三源归一去重。
过滤：system-reminder/内部元数据/工具原始 JSON 不进显示流。
组装：assistant turn 的 think/text/tool 块按 WireHistory 折叠（工具调用压缩
为单行摘要、结果回填卡片）；swarm 子代理 wire 只读 agents/main 主线
（FIX-SUBAGENT-MIX 同款归组：子代理 wire 按时间归并会混入对话视图致混排）。
分页语义与现 /messages 对齐（最新在前，before_id 游标）。

SDK 方言行（user.message/assistant.message/event）继续兼容：native 会话走
本模块；纯 SDK 方言的 wire 经 looks_native 判定为 False，仍走旧提取器。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

# 搜索根：测试 monkeypatch 此变量指向临时目录（对齐 kimi_messages 约定）
SESSIONS_ROOT = Path.home() / ".kimi-code" / "sessions"

_TZ8 = timezone(timedelta(hours=8))  # 展示时间统一北京时间
TOOL_SUMMARY_MAX = 400  # 工具结果回填截断（WireHistory.TOOL_SUMMARY_MAX 同款）

# system-reminder 注入文本特征：context.append_message 的 user 行实测 594 条
# 以此前缀开头（swarm 模式说明/日期变更等内部指令）——桌面端 WireHistory 不收
# 这些行进显示流，桥侧同样过滤。判定锚定文本起始（trim 后）：用户正文引用
# 该字样（如讨论本功能）不算注入，不误伤。
_REMINDER_MARK = "<system-reminder>"


_HOOK_RESULT_OPEN = "<hook_result"
_HOOK_RESULT_CLOSE = "</hook_result>"
_SYSTEM_BLOCK_PREFIXES = (
    "<notification",
    "<skill-loaded",
    "<cron-fire",
)


def clean_user_display_text(text: str) -> str:
    """剥离 Kimi Code 注入到 user 消息开头的 <hook_result>…</hook_result>。

    返回空串表示整条均为系统注入（hook 块 / notification / skill-loaded），
    不应作为用户消息展示或参与回显确认；用户在正文中引用这些标签不受影响。
    """
    s = text.strip()
    while s.startswith(_HOOK_RESULT_OPEN):
        end = s.find(_HOOK_RESULT_CLOSE, len(_HOOK_RESULT_OPEN))
        if end < 0:
            break
        s = s[end + len(_HOOK_RESULT_CLOSE):].lstrip()
    if not s or s.startswith(_REMINDER_MARK):
        return ""
    if s.startswith(_SYSTEM_BLOCK_PREFIXES):
        return ""
    if "<skill-loaded" in s and s.startswith("Skill tool loaded instructions"):
        return ""
    return s

# looks_native 采样上限：扫前 N 个非空行即判定方言
_SNIFF_LINES = 400


def _iso(ms: object) -> str:
    """wire 行 time 为 epoch 毫秒；异常时返空串（调用方按序兜底）。"""
    try:
        return datetime.fromtimestamp(float(ms) / 1000, _TZ8).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _record(rid: str, role: str, blocks: list[dict], time_ms: object,
            **extra) -> dict:
    rec = {"id": rid, "role": role, "content": blocks,
           "created_at": _iso(time_ms)}
    rec.update(extra)
    return rec


def _text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def _texts_of(content: object) -> str:
    """content 块数组 → 文本（WireHistory.textBlocks 同款：text 块 \\n 拼接）。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for b in content:
        if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
            parts.append(str(b["text"]))
    return "\n".join(parts)


def _truncate(text: str, limit: int = TOOL_SUMMARY_MAX) -> str:
    return text[:limit]


def _tool_args_summary(call: dict) -> str:
    """toolCalls 项 → 参数摘要（WireHistory.toolSummary：arguments 原文截断）。"""
    args = call.get("arguments")
    if args is None:
        args = call.get("args")
    if args is None:
        return ""
    if isinstance(args, str):
        return _truncate(args)
    try:
        return _truncate(json.dumps(args, ensure_ascii=False))
    except (TypeError, ValueError):
        return _truncate(str(args))


class _Assembler:
    """单文件 wire 行 → canonical 记录序列（WireHistory.SessionReader 移植）。

    状态：out 记录列表 + pending_card_ids（挂起工具卡队列，tool 结果按序回填）。
    """

    def __init__(self) -> None:
        self.out: list[dict] = []
        self.pending_card_ids: list[str] = []
        # 批内回填原位替换标记：tool.result/role=tool 回填是替换式
        # （out[idx] = 新 dict），records 持旧 dict 引用无法同步。
        # 批级复位，增量缓存路径据此降级全量重扫（与全量解析严格等价）
        self.replaced_inplace = False

    def feed_line(self, lineno: int, d: dict) -> None:
        t = d.get("type", "")
        if t == "context.append_loop_event":
            self._feed_loop_event(lineno, d)
        elif t == "context.append_message":
            self._feed_append_message(lineno, d)
        elif t == "agent.message.appended":
            self._feed_appended(lineno, d)
        # 其余（usage/interaction/metadata…）全部忽略（WireHistory 同款）

    # ---------- context.append_message：部分 user 消息（含注入标记） ----------
    def _feed_append_message(self, lineno: int, d: dict) -> None:
        m = d.get("message") or {}
        if isinstance(m.get("message"), dict):  # 双层包裹兼容（WireHistory 同款）
            m = m["message"]
        if m.get("role") != "user":
            return  # assistant 不经此类型落盘（走 agent.message.appended）
        text = clean_user_display_text(_texts_of(m.get("content")))
        if not text:
            return
        origin = m.get("origin") or {}
        self.out.append(_record(
            str(m.get("id") or f"w{lineno}"), "user", [_text_block(text)],
            d.get("time"),
            muted=origin.get("kind") == "injection"))  # 注入弱化显示（同款）

    # ---------- agent.message.appended：完整对话流 ----------
    def _feed_appended(self, lineno: int, d: dict) -> None:
        wrap = d.get("message") or {}
        m = wrap.get("message") if isinstance(wrap.get("message"), dict) else wrap
        meta = wrap.get("meta") or {}
        role = m.get("role", "")
        time_ms = d.get("time")
        if role == "user":
            text = clean_user_display_text(_texts_of(m.get("content")))
            if not text:
                return
            self.out.append(_record(
                str(meta.get("promptId") or f"w{lineno}"), "user",
                [_text_block(text)], time_ms,
                # notify/injection 来源（调度器注入、通知触发）弱化显示（同款）
                muted=meta.get("source") not in ("input", "user", "")))
        elif role == "assistant":
            content = m.get("content") or []
            think_parts, text_parts = [], []
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "think" and b.get("think"):
                    think_parts.append(str(b["think"]))
                elif b.get("type") == "text" and b.get("text"):
                    text_parts.append(str(b["text"]))
            if think_parts:
                self.out.append(_record(f"w{lineno}t", "thinking",
                                        [_text_block("".join(think_parts))],
                                        time_ms))
            if text_parts:
                self.out.append(_record(f"w{lineno}", "assistant",
                                        [_text_block("".join(text_parts))],
                                        time_ms))
            for i, c in enumerate(m.get("toolCalls") or []):
                if not isinstance(c, dict):
                    continue
                call_id = str(c.get("id") or f"w{lineno}#c{i}")
                if call_id in self.pending_card_ids:
                    continue  # 同一调用双落盘（loop 事件先到），去重（同款）
                self.out.append(_record(
                    call_id, "tool", [_text_block(_tool_args_summary(c))],
                    time_ms,
                    tool_name=str(c.get("name") or "tool"), tool_done=False))
                self.pending_card_ids.append(call_id)
        elif role == "tool":
            result = _texts_of(m.get("content"))
            call_id = self.pending_card_ids.pop(0) if self.pending_card_ids else ""
            if call_id:
                idx = self._find(call_id)
                if idx >= 0:
                    blocks = ([_text_block(_truncate(result))]
                              if result else self.out[idx]["content"])
                    # 就地改值（不换新 dict）：records 缓存视图持同一引用
                    # 自动同步，免去整表重放重建——重建对全量 content 做
                    # json.dumps 去重键，103MB 主控会话 9.4s/次、turn 中
                    # 每次轮询都触发→事件循环冻结→prompts 30s 超时（2026-11-27
                    # 实证）。两键自建卡起恒存在，只改值不增键，迭代安全。
                    self.out[idx]["content"] = blocks
                    self.out[idx]["tool_done"] = True
            elif result:
                # 页头孤儿工具结果（配对 assistant 在上一页）→ 弱化工具卡（同款）
                self.out.append(_record(f"w{lineno}", "tool",
                                        [_text_block(_truncate(result))],
                                        time_ms, tool_name="tool",
                                        tool_done=True, muted=True))

    # ---------- context.append_loop_event：内容块事件流 ----------
    def _feed_loop_event(self, lineno: int, d: dict) -> None:
        ev = d.get("event") or {}
        et = ev.get("type", "")
        time_ms = d.get("time")
        if et == "content.part":
            part = ev.get("part") or {}
            uuid = str(ev.get("uuid") or f"w{lineno}")
            if part.get("type") == "text":
                t = str(part.get("text") or "")
                if t.strip():
                    self.out.append(_record(uuid, "assistant",
                                            [_text_block(t)], time_ms))
            elif part.get("type") == "think":
                t = str(part.get("think") or "")
                if t.strip():
                    self.out.append(_record(f"{uuid}t", "thinking",
                                            [_text_block(t)], time_ms))
        elif et == "tool.call":
            call_id = str(ev.get("toolCallId") or f"w{lineno}#c{len(self.out)}")
            if call_id in self.pending_card_ids:
                return  # 同一调用双落盘（toolCalls + loop 事件），去重（同款）
            args = ev.get("args")
            desc = ""
            if isinstance(args, dict):
                desc = str(args.get("description") or "")
            self.out.append(_record(
                call_id, "tool", [_text_block(_truncate(desc))], time_ms,
                tool_name=str(ev.get("name") or "tool"), tool_done=False))
            self.pending_card_ids.append(call_id)
        elif et == "tool.result":
            call_id = str(ev.get("toolCallId") or "")
            result = ev.get("result")
            if not isinstance(result, str):
                try:
                    result = json.dumps(result, ensure_ascii=False)
                except (TypeError, ValueError):
                    result = str(result or "")
            idx = self._find(call_id)
            if idx >= 0:
                blocks = ([_text_block(_truncate(result))]
                          if result else self.out[idx]["content"])
                # 就地改值（不换新 dict）：同上方 tool 角色回填注释——
                # records 视图自动同步，免整表重建（9.4s/次实证）。
                self.out[idx]["content"] = blocks
                self.out[idx]["tool_done"] = True
                # 按 id 回填成功后从挂起队列除名——否则队列无界积压
                # （6483 张实证），finalize 每轮全量遍历 10s/次。
                if call_id in self.pending_card_ids:
                    self.pending_card_ids.remove(call_id)
            elif call_id in self.pending_card_ids:
                # 卡片在本页之前：弱孤儿卡（同款）
                self.pending_card_ids.remove(call_id)
                self.out.append(_record(f"w{lineno}", "tool",
                                        [_text_block(_truncate(result))],
                                        time_ms, tool_name="tool",
                                        tool_done=True, muted=True))

    def _find(self, rid: str) -> int:
        for i in range(len(self.out) - 1, -1, -1):
            if self.out[i]["id"] == rid:
                return i
        return -1

    # 挂起卡必在表尾附近（工具调用产生后很快有后续行）；有界反查防 O(n²)
    _FIND_TAIL_WINDOW = 5000

    def _find_tail(self, rid: str) -> int:
        lo = max(0, len(self.out) - self._FIND_TAIL_WINDOW)
        for i in range(len(self.out) - 1, lo - 1, -1):
            if self.out[i]["id"] == rid:
                return i
        return self._find(rid)

    # ---------- 收尾 ----------
    _PENDING_KEEP = 500  # finalize 单次处理的挂起卡上限（防无界增长拖垮每轮刷新）

    def finalize(self) -> None:
        """收尾挂起工具卡（不污染 assembler 状态，增量续扫可继续回填）。"""
        # 挂起队列有界化（2026-11-28 实证：109MB 主控会话积压 6483 张卡，
        # finalize 逐卡 _find_tail 单次 10.4s——每次消息轮询都付一遍，
        # app 连接池被 6.5s 轮询占满→发送 POST 排队 30s 超时）。
        # 超帽裁剪：被裁的多是"结果早已按 id 回填但未除名"的陈旧卡，
        # 单次 O(out) 补标 tool_done 后移出队列。
        if len(self.pending_card_ids) > self._PENDING_KEEP:
            drop = set(self.pending_card_ids[:-self._PENDING_KEEP])
            self.pending_card_ids = self.pending_card_ids[-self._PENDING_KEEP:]
            for rec in self.out:
                if (rec.get("id") in drop and rec.get("role") == "tool"
                        and not rec.get("tool_done")):
                    rec["tool_done"] = True
        # 文件尾仍挂起（会话中断在工具调用上）→ 以参数摘要收尾，不再等结果（同款）
        for call_id in self.pending_card_ids:
            idx = self._find_tail(call_id)
            if idx >= 0:
                self.out[idx]["tool_done"] = True

    def snapshot(self) -> list[dict]:
        """最终化 + 去重快照（全量 parse 返回；缓存路径另行增量去重）。"""
        self.finalize()
        # 去重（WireHistory.readRange 同款）：按 id（append_message 与 appended
        # 双份落盘）+ 按 (role,text) 近邻（跨文件/跨 id 体系同文双份兜底）
        deduped: list[dict] = []
        seen_ids: set[str] = set()
        for m in self.out:
            dup_by_id = m["id"] in seen_ids
            seen_ids.add(m["id"])
            dup_by_text = (
                m["role"] in ("user", "assistant")
                and deduped
                and deduped[-1]["role"] == m["role"]
                and deduped[-1]["content"] == m["content"])
            if not (dup_by_id or dup_by_text):
                deduped.append(m)
        return deduped

    def finish(self) -> list[dict]:
        """一次性解析收尾（保持原语义：最终化 + 去重 + 清空挂起队列）。"""
        out = self.snapshot()
        self.pending_card_ids.clear()
        return out


# HOTFIX 2026-11-25 v2（增量缓存）：v1 key=(path,size,mtime_ns)
# 对活跃会话必然失效——wire 每次流式追加都改 mtime，主控会话 103MB 每请求
# 全量重扫 18.9s（app 进对话/翻页/切换卡死实证）。v2 按 path 存
# {records, offset, size, mtime_ns, lineno, fp, asm, 去重状态}：
# 追加只从 offset 续扫新行；size 变小（截断/轮转）或头 64 字节指纹变化
# （覆写）才丢弃全量重扫。
_PARSE_CACHE: dict[str, dict] = {}
_PARSE_CACHE_LOCK = threading.Lock()  # 桥单事件循环 + 多 worker 线程共用
_CACHE_MAX_SESSIONS = 64          # 会话数上限（超出整体清空重建）；须 >
                                  # 预热 50——32 时首个 miss 即清空全部预热成果
_RECORDS_MAX = 200_000            # 单会话 records 护栏（103MB×多会话防 OOM）
_RECORDS_TRIM = _RECORDS_MAX // 4  # 超限丢弃最旧 1/4
_FINGERPRINT_LEN = 64

# 观测指标（2026-11-26 预热配套）：hits=缓存直接复用/增量续扫，
# misses=全量冷扫（含磁盘持久化命中——免去重扫仍属冷启动命中）；
# persist_hits 单列供预热日志区分"内存冷扫"与"磁盘水合"。
_METRICS = {"hits": 0, "misses": 0, "persist_hits": 0,
            "rebuilds": 0}


def stats() -> dict:
    """解析缓存观测快照（wire_warmup.stats / healthz 用）。"""
    with _PARSE_CACHE_LOCK:
        return {"hits": _METRICS["hits"], "misses": _METRICS["misses"],
                "persist_hits": _METRICS["persist_hits"],
                "sessions": len(_PARSE_CACHE)}


def _metric(key: str) -> None:
    _METRICS[key] += 1


def _fingerprint(path: Path) -> bytes:
    """文件头 64 字节指纹：防同路径覆写/轮转后追加被误判为增量续扫。

    仅在"尺寸未变"时比对——追加会使头指纹之后的内容偏移变化，但头 64
    字节本身不变，故追加场景指纹稳定；同尺寸覆写（头变化）才被捕获。
    """
    try:
        with open(path, "rb") as f:
            return f.read(_FINGERPRINT_LEN)
    except OSError:
        return b""


_READ_CHUNK = 4 << 20  # 续扫/冷扫分块读大小


def _iter_lines_from(fd: int, offset: int):
    """从 fd 的 offset 起按行产出 (行字节, 行结束偏移)，无缓冲精确定位。

    不用 BufferedReader.seek——大文件上 Python 3.11 的 seek 会触发全缓冲
    重扫（实测 103MB 增量续扫 2.9s，seek 占 2.1s）。os.pread 按偏移直读，
    只扫新增字节。末尾无换行的残余半行不产出，由调用方记 offset 下轮重读。
    """
    buf = b""
    buf_start = offset  # buf[0] 在文件中的绝对偏移
    pos = offset
    while True:
        chunk = os.pread(fd, _READ_CHUNK, pos)
        if not chunk:
            break
        buf += chunk
        pos += len(chunk)
        start = 0
        while True:
            nl = buf.find(b"\n", start)
            if nl < 0:
                break
            end = buf_start + nl + 1  # 行结束（\n 之后）的绝对偏移
            yield buf[start:nl + 1], end
            start = nl + 1
        buf = buf[start:]
        buf_start += start


def _feed_stream(asm: _Assembler, fd: int, offset: int,
                 start_lineno: int) -> tuple[int, int]:
    """从 offset 起按行喂 assembler（坏行跳过），返回 (结束偏移, 结束行号)。

    offset/lineno 精确性：换行完整行才计入；末尾无换行的残余半行不喂、
    不计 lineno，offset 停在半行前——下次续扫重读拼接，保证行号 id
    （w<lineno>）与全量解析一致。
    """
    lineno = start_lineno
    pos = offset
    for raw, end in _iter_lines_from(fd, offset):
        pos = end
        lineno += 1
        try:
            d = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            asm.feed_line(lineno, d)
    return pos, lineno


def _id_key(rec: dict) -> tuple:
    return ("id", rec["id"])


def _text_key(rec: dict) -> tuple | None:
    """近邻去重 key（WireHistory (role,text) 同款）；非 user/assistant 不参与。"""
    if rec["role"] not in ("user", "assistant"):
        return None
    return ("text", rec["role"],
            json.dumps(rec["content"], ensure_ascii=False, sort_keys=True))


def _trim_records(entry: dict) -> None:
    """records 内存护栏：超限丢最旧 1/4，同步修剪去重状态并记 warn。"""
    recs = entry["records"]
    if len(recs) <= _RECORDS_MAX:
        return
    drop = recs[:_RECORDS_TRIM]
    del recs[:_RECORDS_TRIM]
    entry["seen_id"].subtract(_id_key(r) for r in drop)
    entry["seen_text"].subtract(
        k for r in drop if (k := _text_key(r)) is not None)
    log.warning("wire_canonical: %s records 超护栏 %d，丢弃最旧 %d 条",
                entry.get("path", "?"), _RECORDS_MAX, len(drop))


def parse_native_wire_cached(path: Path) -> list[dict]:
    """parse_native_wire 的增量缓存版：活跃会话追加只续扫新增行。

    命中：size 未变小且头 64 字节指纹一致 → 复用 assembler 从 offset 续扫；
    size 变小（截断/轮转）或指纹变化（覆写）→ 丢弃全量重扫。
    返回列表为缓存内部对象，调用方只读（read_page 不原地修改）。
    """
    key = str(path)
    with _PARSE_CACHE_LOCK:
        try:
            st = path.stat()
        except OSError:
            _PARSE_CACHE.pop(key, None)
            return []
        entry = _PARSE_CACHE.get(key)
        if entry is not None:
            if st.st_size < entry["size"]:
                # 截断/轮转 → 丢弃缓存全量重扫
                _PARSE_CACHE.pop(key, None)
            elif st.st_size == entry["size"]:
                if _fingerprint(path) == entry["fp"]:
                    _metric("hits")
                    return entry["records"]  # 未变：零 I/O 直接命中
                # 同尺寸覆写（头 64 字节变化）→ 丢弃全量重扫
                _PARSE_CACHE.pop(key, None)
            elif _fingerprint(path) != entry["fp"]:
                # size 变大但头指纹变了：先 append 撑大再整体覆写 → 全量重扫
                _PARSE_CACHE.pop(key, None)
            else:
                # size 变大且头指纹不变：追加场景，只从 offset 续扫新增行
                asm: _Assembler = entry["asm"]
                fd = os.open(path, os.O_RDONLY)
                try:
                    entry["offset"], entry["lineno"] = _feed_stream(
                        asm, fd, entry["offset"], entry["lineno"])
                finally:
                    os.close(fd)
                # tool.result 回填已改就地 mutation（见 _feed_* 注释），
                # records 视图随同一 dict 引用自动同步；finalize 与挂起卡
                # 收尾由 _refresh_tail 幂等完成——任何追加批次同一路径，
                # 不再有"整表重放重建"（其对全量 content json.dumps 求
                # 去重键，103MB 会话 9.4s/次，2026-11-27 实证废除）。
                entry["size"] = st.st_size
                entry["mtime_ns"] = st.st_mtime_ns
                _refresh_tail(entry)
                _metric("hits")
                return entry["records"]
        # 内存未命中 → 先试磁盘持久化水合（桥重启后免 12s 冷扫），
        # 四元组校验失败才全量重扫
        entry = _try_hydrate(path, key, st)
        if entry is None:
            _metric("misses")
            if len(_PARSE_CACHE) >= _CACHE_MAX_SESSIONS:
                _PARSE_CACHE.clear()  # 上限防膨胀（多会话轮换）
            entry = _full_parse_entry(path, key, st)
            _maybe_persist(entry)
        _PARSE_CACHE[key] = entry
        return entry["records"]


def _try_hydrate(path: Path, key: str, st) -> dict | None:
    """磁盘持久化命中 → 重建内存缓存项；任何不符返回 None 走冷扫。

    落盘的是 assembler 完整状态（out + pending 挂起卡），水合后走与
    全量解析相同的 _refresh_tail 去重收尾，records/去重计数/pending
    与"刚冷扫完同一文件"严格等价——后续活跃会话追加的增量续扫语义
    （含 tool.result 回填、挂起卡配对）因此与纯内存缓存路径一致。
    """
    from . import wire_warmup  # 延迟导入：避免模块级环
    raw = wire_warmup.try_load_persisted(path, st)
    if raw is None:
        return None
    asm = _Assembler()
    asm.out = raw["out"]
    asm.pending_card_ids = list(raw["pending"])
    entry = {"path": key, "asm": asm, "records": [], "processed": 0,
             "offset": raw["offset"], "size": st.st_size,
             "mtime_ns": st.st_mtime_ns, "fp": raw["fp"],
             "lineno": raw["lineno"],
             "seen_id": Counter(), "seen_text": Counter()}
    _refresh_tail(entry)  # finalize + 全量去重（asm.out 即已处理段）
    _metric("persist_hits")
    log.info("wire_canonical: %s 磁盘缓存命中（%d 条记录，免冷扫）",
             key, len(entry["records"]))
    return entry


def _maybe_persist(entry: dict) -> None:
    """全量冷扫完成后异步落盘（小文件同步也无感；失败不影响主链）。"""
    from . import wire_warmup  # 延迟导入：避免模块级环
    try:
        wire_warmup.save_persisted(entry)
    except Exception as e:
        log.warning("wire_canonical: 持久化落盘失败：%s", e)


def _full_parse_entry(path: Path, key: str, st) -> dict:
    """全量冷扫建缓存项：assembler 保持存活供增量续扫复用。"""
    asm = _Assembler()
    fd = os.open(path, os.O_RDONLY)
    try:
        offset, lineno = _feed_stream(asm, fd, 0, 0)
    finally:
        os.close(fd)
    entry = {"path": key, "asm": asm, "records": [], "offset": offset,
             "size": st.st_size, "mtime_ns": st.st_mtime_ns,
             "fp": _fingerprint(path), "lineno": lineno,
             "seen_id": Counter(), "seen_text": Counter()}
    _refresh_tail(entry)
    return entry


def _refresh_tail(entry: dict) -> None:
    """把 assembler 当前状态同步进 records：最终化 → 增量去重 → 护栏修剪。"""
    asm: _Assembler = entry["asm"]
    asm.finalize()  # 挂起卡以参数摘要收尾（不污染 pending，可继续回填）
    # asm.out 只增不减；records 是去重后视图，新增段 = out[已处理数:]
    processed = entry.get("processed", 0)
    new = asm.out[processed:]
    entry["processed"] = len(asm.out)
    seen_id: Counter = entry["seen_id"]
    seen_text: Counter = entry["seen_text"]
    for r in new:
        ik = _id_key(r)
        tk = _text_key(r)
        dup = seen_id[ik] > 0 or (tk is not None and seen_text[tk] > 0)
        seen_id[ik] += 1
        if tk is not None:
            seen_text[tk] += 1
        if not dup:
            entry["records"].append(r)
    _trim_records(entry)


def parse_native_wire(path: Path) -> list[dict]:
    """native wire.jsonl → canonical 记录（旧→新）。坏行跳过，不抛错。"""
    asm = _Assembler()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(d, dict):
                    asm.feed_line(lineno, d)
    except OSError:
        return []
    return asm.snapshot()


def looks_native(path: Path, sniff: int = _SNIFF_LINES) -> bool:
    """方言判定：前 sniff 个非空行内出现 native 三类型之一即 native wire。

    native kimi CLI 会话的 wire 以 context.append_message /
    context.append_loop_event / agent.message.appended 为权威流；SDK 方言
    wire 只有 user.message/assistant.message/event 行。判定失败（文件不可读/
    全坏行）按 False 回落旧提取器，行为与历史一致。
    """
    native_types = ("context.append_message", "context.append_loop_event",
                    "agent.message.appended")
    seen = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                seen += 1
                if seen > sniff:
                    break
                if any(f'"type": "{t}"' in line or f'"type":"{t}"' in line
                       for t in native_types):
                    return True
    except OSError:
        return False
    return False


def find_session_dir(session_id: str) -> Path | None:
    """按会话 id 定位 ~/.kimi-code 会话目录（session_<id> 或 ses_<id>）。"""
    sid = session_id.removeprefix("session_")
    wants = {sid, f"session_{sid}", f"ses_{sid}"}
    try:
        wd_dirs = [d for d in SESSIONS_ROOT.iterdir() if d.is_dir()]
    except OSError:
        return None
    for wd in wd_dirs:
        try:
            for sd in wd.iterdir():
                if sd.is_dir() and sd.name in wants:
                    return sd
        except OSError:
            continue
    return None


def is_native_session_dir(session_id: str) -> Path | None:
    """仅命中原生会话档案目录（不命中旧 SDK 布局裸 uuid 目录）。

    find_session_dir 是通用目录定位，同时被 SDK 侧（context.jsonl 布局、
    sdk-share 同店）调用，故只能按「目录名是否在候选集合」粗判。而
    _canon_sid / 原生路由需要的是「确凿的原生会话」证据：旧 SDK 布局
    sessions/<cwd 哈希>/<裸uuid>/context.jsonl 目录名是裸 uuid，既无
    session_/ses_ 前缀也无 state.json，绝不能当成原生目录返回（否则桥
    重启注册表为空时，_canon_sid 把裸 id 改写成 session_<uuid>，孪生 meta
    无 origin → 解析成 kimi-native → 转发原生 404 → 桥 50202 实证）。

    这里做三层收紧，只有全部通过才返回目录：
    1. 目录名确实带 session_/ses_ 前缀（原生/新 SDK 布局都是这个形态）；
    2. 目录名经 session_id 归一后与入参同会话；
    3. 目录里存在原生档案特征（state.json 或 agents/main/wire.jsonl）——
       裸 uuid + context.jsonl 的旧 SDK 目录没有这些，一律排除。
    """
    found = find_session_dir(session_id)
    if found is None:
        return None
    name = found.name
    if not name.startswith(("session_", "ses_")):
        return None
    if (name.removeprefix("session_").removeprefix("ses_")
            != session_id.removeprefix("session_")):
        return None
    if ((found / "state.json").is_file()
            or (found / "agents" / "main" / "wire.jsonl").is_file()):
        return found
    return None


def locate_main_wire(session_id: str) -> Path | None:
    """定位主线 wire：agents/main/wire.jsonl 优先（FIX-SUBAGENT-MIX 同款——
    子代理 wire 按时间归并会混入对话视图致混排，无 main 才回退全部按名排序首项）。"""
    sd = find_session_dir(session_id)
    if sd is None:
        return None
    agents = sd / "agents"
    main_wire = agents / "main" / "wire.jsonl"
    if main_wire.is_file():
        return main_wire
    try:
        wires = sorted(
            (w for w in agents.iterdir()
             if w.is_dir() and (w / "wire.jsonl").is_file()),
            key=lambda w: w.name)
    except OSError:
        return None
    return (wires[0] / "wire.jsonl") if wires else None


def read_page(records: list[dict], page_size: int = 100,
              before_id: str | None = None) -> tuple[list[dict], int]:
    """分页：返回 (最新在前的一页, 原始条数)，语义对齐 jsonl_store.read_messages。

    before_id 为记录 id：取它之前（更旧）的一页；缺省取最新一页。
    """
    items = records[::-1]
    if before_id:
        for i, m in enumerate(items):
            if m.get("id") == str(before_id):
                items = items[i + 1:]
                break
    return items[:page_size], len(records)
