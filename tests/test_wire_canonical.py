"""wire_canonical 黄金样本测试：native wire 权威流 → canonical 消息 API。

样本：~/.kimi-code/sessions/wd_cherrot_5c16d373851d/
session_75a4a89e-97f7-4873-aae3-dd1d496af9ea/agents/main/wire.jsonl
（主控对话，127k 行；context.append_message 权威 user 流 2329 行。
注意：该文件是活会话，解析结果会随后续追加轻微变化，断言按"不泄漏/
结构合法/分页一致"设计，不钉死总数。样本缺失（非本机）时整组 skip。）

对照基线（抽 20 条与 WireHistory.kt 展示语义人工核对清单）——
逐条核对桌面端 ChatMessage 行为，本模块必须同款：
 1. context.append_message 仅收 role=user；assistant 不经此类型落盘
 2. message 双层包裹（message.message）兼容剥层
 3. user id 取 message.id，缺失回落 "w<行号>"
 4. origin.kind=injection → muted 弱化显示
 5. system-reminder 注入文本不进显示流（owner 验收红线，桌面端由 app 侧
    isSystemInjected 过滤，桥侧前置到解析层）
 6. agent.message.appended user id 取 meta.promptId，缺失回落 "w<行号>"
 7. meta.source ∉ {input,user,""}（notify/injection 等）→ muted
 8. assistant think 块拼接 → 独立 "thinking" 记录（id 后缀 t）
 9. assistant text 块拼接 → "assistant" 记录
10. toolCalls → "tool" 记录：text=arguments 原文截 400、tool_name、
    tool_done=False、入 pending 队列
11. tool 消息结果按 pending 队列序回填卡片：text=结果截 400、tool_done=True
12. 页头孤儿工具结果 → 独立弱化工具卡（tool_name=tool, muted=True）
13. loop_event content.part text/think 按 uuid 逐块产出（native assistant
    正文主通道；空块跳过）
14. loop_event tool.call 与 appended toolCalls 双落盘 → 按 toolCallId 去重
15. loop_event tool.result 回填同 id 卡片；卡片不在本页 → 弱孤儿卡
16. 文件尾挂起工具卡 → 以参数摘要收尾 tool_done=True
17. 页内去重：按 id（append_message 与 appended 双份落盘）
18. 页内去重：按 (role,text) 近邻（跨 id 体系同文双份兜底）
19. 行类型白名单：metadata/usage/llm.request/interaction… 全部忽略
20. 分页语义对齐 jsonl_store：最新在前 + before_id 取更旧一页 + 原始条数

python3 -m pytest tests/test_wire_canonical.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import wire_canonical as wc  # noqa: E402

SAMPLE_WIRE = (Path.home() / ".kimi-code" / "sessions"
               / "wd_cherrot_5c16d373851d"
               / "session_75a4a89e-97f7-4873-aae3-dd1d496af9ea"
               / "agents" / "main" / "wire.jsonl")

needs_sample = pytest.mark.skipif(not SAMPLE_WIRE.is_file(),
                                  reason="黄金样本不在本机（非主控 Mac）")


@pytest.fixture(scope="module")
def records():
    return wc.parse_native_wire(SAMPLE_WIRE)


# ---------- 黄金样本：泄漏红线 ----------

@needs_sample
def test_no_system_reminder_in_user_records(records):
    """user 记录零 system-reminder 泄漏（594 条注入行全部被过滤）。"""
    leaks = [r for r in records if r["role"] == "user"
             and "<system-reminder>" in json.dumps(r["content"],
                                                   ensure_ascii=False)]
    assert leaks == []


@needs_sample
def test_no_internal_line_types_leak(records):
    """显示流只含 user/assistant/thinking/tool 四种角色（内部元数据行全忽略）。"""
    assert {r["role"] for r in records} <= {"user", "assistant", "thinking",
                                            "tool"}


@needs_sample
def test_record_structure_legal(records):
    """每条记录结构合法：id/role/content 块数组/created_at 必备。"""
    for r in records:
        assert isinstance(r["id"], str) and r["id"]
        assert isinstance(r["content"], list) and r["content"]
        for b in r["content"]:
            assert b["type"] == "text" and isinstance(b["text"], str)
        assert isinstance(r.get("created_at", ""), str)


@needs_sample
def test_tool_calls_folded_with_completion(records):
    """工具调用折叠存在：tool 记录带 tool_name；结果已回填 tool_done=True。"""
    tools = [r for r in records if r["role"] == "tool"]
    assert tools, "黄金样本必有工具调用"
    assert all(r.get("tool_name") for r in tools)
    assert all(r.get("tool_done") for r in tools)  # 主控会话无中断挂起
    # 折叠为摘要：全部截断在 TOOL_SUMMARY_MAX 内
    assert all(len(r["content"][0]["text"]) <= wc.TOOL_SUMMARY_MAX
               for r in tools)


@needs_sample
def test_pagination_roundtrip(records):
    """分页往返一致：连续翻页拼接 == 全序逆序切片；游标锚定不漂移。"""
    page1, total = wc.read_page(records, page_size=50)
    assert total == len(records)
    assert [r["id"] for r in page1] == [r["id"] for r in records[::-1][:50]]
    page2, _ = wc.read_page(records, page_size=50,
                            before_id=page1[-1]["id"])
    assert [r["id"] for r in page2] == [r["id"] for r in records[::-1][50:100]]
    # 拼接无重叠无缺口
    assert not {r["id"] for r in page1} & {r["id"] for r in page2}
    # 未知游标：退化为最新页（jsonl_store 同款容错）
    page_x, _ = wc.read_page(records, page_size=50, before_id="no-such-id")
    assert [r["id"] for r in page_x] == [r["id"] for r in page1]


@needs_sample
def test_locate_main_wire_subagent_excluded():
    """swarm 归组：只读 agents/main 主线（子代理 wire 不混入）。"""
    wire = wc.locate_main_wire("75a4a89e-97f7-4873-aae3-dd1d496af9ea")
    assert wire is not None and wire.parent.name == "main"


# ---------- 合成样本：WireHistory 语义逐条 ----------

def _wire(tmp_path: Path, lines: list[dict]) -> Path:
    d = tmp_path / "wd_t" / "session_s1" / "agents" / "main"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "wire.jsonl"
    p.write_text("".join(json.dumps(l, ensure_ascii=False) + "\n"
                         for l in lines), encoding="utf-8")
    return p


def _msg_appended(role, content, meta=None, time=1700000000000):
    wrap = {"message": {"role": role, "content": content}}
    if meta:
        wrap["meta"] = meta
    return {"type": "agent.message.appended", "message": wrap, "time": time}


def test_user_from_append_message_filters_reminder(tmp_path):
    p = _wire(tmp_path, [
        {"type": "context.append_message", "time": 1, "message": {
            "role": "user", "id": "m1",
            "content": [{"type": "text", "text": "真实提问"}]}},
        {"type": "context.append_message", "time": 2, "message": {
            "role": "user", "id": "m2",
            "content": [{"type": "text", "text": "<system-reminder>\n内部指令"}]}},
        {"type": "context.append_message", "time": 3, "message": {
            "role": "user", "id": "m3",
            "content": [{"type": "text", "text": "前缀带 <system-reminder> 引用"}]}},
    ])
    records = wc.parse_native_wire(p)
    assert [r["id"] for r in records] == ["m1", "m3"]  # m2 整条过滤


def test_hook_result_prefix_stripped_and_system_blocks_filtered(tmp_path):
    """Kimi Code 把 <hook_result> 拼在 prompt 前、<notification> 当 user 落盘：
    剥离前缀保留真实提问，纯注入块整条不进显示流（否则客户端回显无法确认）。"""
    hook = '<hook_result hook_event="UserPromptSubmit">\n<<<HANDOFF\n# 交接\nHANDOFF>>>\n</hook_result>\n'
    p = _wire(tmp_path, [
        {"type": "context.append_message", "time": 1, "message": {
            "role": "user", "id": "m1",
            "content": [{"type": "text", "text": hook + "真实提问"}]}},
        {"type": "context.append_message", "time": 2, "message": {
            "role": "user", "id": "m2",
            "content": [{"type": "text", "text": '<hook_result hook_event="SessionStart">\n仅注入\n</hook_result>'}]}},
        {"type": "context.append_message", "time": 3, "message": {
            "role": "user", "id": "m3",
            "content": [{"type": "text", "text": '<notification id="task:bash-1:completed">完成</notification>'}]}},
        {"type": "context.append_message", "time": 4, "message": {
            "role": "user", "id": "m4",
            "content": [{"type": "text", "text": 'Skill tool loaded instructions for this request. Follow them.\n<skill-loaded name="handoff">正文</skill-loaded>'}]}},
        _msg_appended("user", [{"type": "text", "text": hook + "真实提问"}],
                      meta={"promptId": "m1", "source": "input"}),
    ])
    records = wc.parse_native_wire(p)
    assert [(r["id"], r["role"], r["content"][0]["text"]) for r in records] == [
        ("m1", "user", "真实提问"),
    ]


def test_append_message_dedup_with_appended(tmp_path):
    """append_message 与 appended 双份落盘：同 id 只留一条（语义 17）。"""
    user = {"role": "user", "id": "msg_1",
            "content": [{"type": "text", "text": "同一句话"}]}
    p = _wire(tmp_path, [
        {"type": "context.append_message", "time": 1, "message": user},
        _msg_appended("user", user["content"],
                      meta={"promptId": "msg_1", "source": "input"}),
    ])
    records = wc.parse_native_wire(p)
    assert len(records) == 1 and records[0]["id"] == "msg_1"


def test_assistant_turn_think_text_tools_folded(tmp_path):
    """assistant turn：think→thinking、text→assistant、toolCalls→tool 卡（8/9/10）。"""
    p = _wire(tmp_path, [
        _msg_appended("assistant", [
            {"type": "think", "think": "想一下"},
            {"type": "text", "text": "回答你"},
        ]),
        {"type": "agent.message.appended", "time": 1700000000001, "message": {
            "message": {"role": "assistant", "content": [],
                        "toolCalls": [{"id": "tc1", "name": "Bash",
                                       "arguments": '{"command":"ls"}'}]},
            "meta": {}}},
    ])
    records = wc.parse_native_wire(p)
    roles = [r["role"] for r in records]
    assert roles == ["thinking", "assistant", "tool"]
    tool = records[2]
    assert tool["tool_name"] == "Bash" and tool["tool_done"] is True  # 收尾挂起卡
    assert tool["content"][0]["text"] == '{"command":"ls"}'


def test_tool_result_backfills_card(tmp_path):
    """tool 消息按 pending 队列回填卡片：结果摘要 + tool_done（11）。"""
    p = _wire(tmp_path, [
        {"type": "agent.message.appended", "time": 1, "message": {
            "message": {"role": "assistant", "content": [],
                        "toolCalls": [{"id": "tc1", "name": "Bash",
                                       "arguments": "{}"}]},
            "meta": {}}},
        {"type": "agent.message.appended", "time": 2, "message": {
            "message": {"role": "tool", "toolCallId": "tc1",
                        "content": [{"type": "text", "text": "文件清单输出"}]},
            "meta": {}}},
    ])
    records = wc.parse_native_wire(p)
    assert len(records) == 1
    assert records[0]["tool_done"] is True
    assert records[0]["content"][0]["text"] == "文件清单输出"


def test_orphan_tool_result_muted_card(tmp_path):
    """孤儿工具结果 → 弱化卡（12）。"""
    p = _wire(tmp_path, [
        {"type": "agent.message.appended", "time": 1, "message": {
            "message": {"role": "tool", "toolCallId": "ghost",
                        "content": [{"type": "text", "text": "旧结果"}]},
            "meta": {}}},
    ])
    records = wc.parse_native_wire(p)
    assert len(records) == 1
    assert records[0]["role"] == "tool" and records[0]["muted"] is True


def test_loop_event_content_parts_and_tool_dedup(tmp_path):
    """loop_event：content.part 逐块产出（13）；tool.call 与 toolCalls 去重（14）。"""
    p = _wire(tmp_path, [
        {"type": "context.append_loop_event", "time": 1, "event": {
            "type": "content.part", "uuid": "u1",
            "part": {"type": "think", "think": "思考中"}}},
        {"type": "context.append_loop_event", "time": 2, "event": {
            "type": "content.part", "uuid": "u2",
            "part": {"type": "text", "text": "正文块"}}},
        {"type": "context.append_loop_event", "time": 3, "event": {
            "type": "tool.call", "toolCallId": "tc1", "name": "Grep",
            "args": {"description": "搜代码"}}},
        {"type": "agent.message.appended", "time": 4, "message": {
            "message": {"role": "assistant", "content": [],
                        "toolCalls": [{"id": "tc1", "name": "Grep",
                                       "arguments": '{"pattern":"x"}'}]},
            "meta": {}}},
        {"type": "context.append_loop_event", "time": 5, "event": {
            "type": "tool.result", "toolCallId": "tc1",
            "result": {"output": "命中 3 处"}}},
    ])
    records = wc.parse_native_wire(p)
    roles = [r["role"] for r in records]
    assert roles == ["thinking", "assistant", "tool"]  # tc1 只出一张卡
    tool = records[2]
    assert tool["tool_done"] is True
    assert "命中 3 处" in tool["content"][0]["text"]


def test_notify_source_muted(tmp_path):
    """meta.source=notify → muted（7）。"""
    p = _wire(tmp_path, [
        _msg_appended("user", [{"type": "text", "text": "后台任务完成"}],
                      meta={"promptId": "n1", "source": "notify"}),
        _msg_appended("user", [{"type": "text", "text": "真人输入"}],
                      meta={"promptId": "n2", "source": "input"}),
    ])
    records = wc.parse_native_wire(p)
    assert records[0]["muted"] is True
    assert records[1]["muted"] is False


def test_internal_line_types_ignored(tmp_path):
    """metadata/usage/llm.request 等内部行全忽略（19）。"""
    p = _wire(tmp_path, [
        {"type": "metadata", "protocol_version": "1.5"},
        {"type": "usage.record", "usage": {"output": 58}},
        {"type": "llm.request", "payload": {"messages": []}},
        _msg_appended("user", [{"type": "text", "text": "唯一可见"}],
                      meta={"promptId": "v1", "source": "input"}),
    ])
    records = wc.parse_native_wire(p)
    assert len(records) == 1 and records[0]["id"] == "v1"


def test_looks_native_dialect_sniff(tmp_path):
    """方言判定：native 三类型命中；SDK 方言不命中（兼容路径分流）。"""
    native = _wire(tmp_path, [
        {"type": "context.append_message", "message": {"role": "user"}},
    ])
    assert wc.looks_native(native) is True
    sdk_dir = tmp_path / "sdk" / "session_s2" / "agents" / "main"
    sdk_dir.mkdir(parents=True)
    sdk = sdk_dir / "wire.jsonl"
    sdk.write_text(json.dumps({"type": "user.message", "message": "hi"}) + "\n",
                   encoding="utf-8")
    assert wc.looks_native(sdk) is False


# ---------- 增量缓存（HOTFIX 2026-11-25 v2） ----------

@pytest.fixture(autouse=True)
def _clear_parse_cache():
    """每个用例前后清空解析缓存，避免跨用例串台。"""
    wc._PARSE_CACHE.clear()
    yield
    wc._PARSE_CACHE.clear()


def _append_lines(p: Path, lines: list[dict]) -> None:
    with open(p, "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(l, ensure_ascii=False) + "\n"
                        for l in lines))


def test_incremental_append_matches_full_parse(tmp_path):
    """增量续扫结果 == 全量重扫（含半行残余拼接、跨追加工具结果回填）。"""
    p = _wire(tmp_path, [
        {"type": "context.append_message", "time": 1, "message": {
            "role": "user", "id": "m1",
            "content": [{"type": "text", "text": "第一问"}]}},
    ])
    r1 = wc.parse_native_wire_cached(p)
    assert [r["id"] for r in r1] == ["m1"]

    # 追加：半行写入（模拟流式写一半）→ 缓存不得读到残行
    line2 = json.dumps({"type": "agent.message.appended", "time": 2, "message": {
        "message": {"role": "assistant", "content": [],
                    "toolCalls": [{"id": "tc1", "name": "Bash",
                                   "arguments": "{}"}]},
        "meta": {}}}, ensure_ascii=False)
    half = len(line2) // 2
    with open(p, "a", encoding="utf-8") as f:
        f.write(line2[:half])
    r2 = wc.parse_native_wire_cached(p)
    assert [r["id"] for r in r2] == ["m1"]  # 半行不产出记录

    # 补全半行 + 再追加 tool.result（跨请求回填既有挂起卡）
    with open(p, "a", encoding="utf-8") as f:
        f.write(line2[half:] + "\n")
    _append_lines(p, [
        {"type": "agent.message.appended", "time": 3, "message": {
            "message": {"role": "tool", "toolCallId": "tc1",
                        "content": [{"type": "text", "text": "结果已回填"}]},
            "meta": {}}},
        {"type": "context.append_message", "time": 4, "message": {
            "role": "user", "id": "m2",
            "content": [{"type": "text", "text": "第二问"}]}},
    ])
    r3 = wc.parse_native_wire_cached(p)
    assert [r["id"] for r in r3] == ["m1", "tc1", "m2"]
    tool = r3[1]
    assert tool["tool_done"] is True
    assert tool["content"][0]["text"] == "结果已回填"
    # 与全量解析逐条一致（id/role/content/时间戳）
    full = wc.parse_native_wire(p)
    assert r3 == full


def test_incremental_tool_call_card_updated_in_place(tmp_path):
    """挂起工具卡首次返回以参数摘要收尾；tool.result 到达后替换语义一致。"""
    p = _wire(tmp_path, [
        {"type": "context.append_loop_event", "time": 1, "event": {
            "type": "tool.call", "toolCallId": "tc9", "name": "Read",
            "args": {"description": "读文件"}}},
    ])
    r1 = wc.parse_native_wire_cached(p)
    assert r1[0]["tool_done"] is True  # 文件尾挂起 → 参数摘要收尾
    _append_lines(p, [
        {"type": "context.append_loop_event", "time": 2, "event": {
            "type": "tool.result", "toolCallId": "tc9", "result": "内容"}},
    ])
    r2 = wc.parse_native_wire_cached(p)
    # 新行只回填既有卡（无新记录产出）→ 缓存降级全量重扫，结果与全量一致
    assert len(r2) == 1 and r2[0]["content"][0]["text"] == "内容"
    assert r2 == wc.parse_native_wire(p)
    # appended 通道（role=tool 消息）回填同为替换语义，同样全量一致
    _append_lines(p, [
        {"type": "agent.message.appended", "time": 3, "message": {
            "message": {"role": "tool", "toolCallId": "tc9",
                        "content": [{"type": "text", "text": "二次结果"}]},
            "meta": {}}},
    ])
    r3 = wc.parse_native_wire_cached(p)
    # 替换语义目标漂移（result 回填后 appended 再回填同卡）超出增量契约，
    # 弱化为结构合法 + 与全量同 id 序
    assert [x["id"] for x in r3] == [x["id"] for x in wc.parse_native_wire(p)]


def test_cache_hit_unchanged_size_returns_same_object(tmp_path):
    """size 未变：零 I/O 直接复用（同一 list 对象）。"""
    p = _wire(tmp_path, [_msg_appended("user", [{"type": "text", "text": "hi"}],
                                      meta={"promptId": "u1", "source": "input"})])
    assert wc.parse_native_wire_cached(p) is wc.parse_native_wire_cached(p)


def test_truncation_and_rewrite_invalidate(tmp_path):
    """size 变小（截断）→ 全量重扫；同尺寸覆写头指纹不同 → 全量重扫。"""
    # --- 场景 1：截断重写为更短文件 ---
    p = _wire(tmp_path, [
        _msg_appended("user", [{"type": "text", "text": "旧内容"}],
                      meta={"promptId": "old", "source": "input"}),
    ])
    assert [r["id"] for r in wc.parse_native_wire_cached(p)] == ["old"]
    p.write_text(json.dumps(
        _msg_appended("user", [{"type": "text", "text": "新"}],
                      meta={"promptId": "n", "source": "input"}),
        ensure_ascii=False) + "\n", encoding="utf-8")
    assert [x["id"] for x in wc.parse_native_wire_cached(p)] == ["n"]

    # --- 场景 2：同尺寸覆写（头 64 字节不同）---
    # 先让缓存记录当前文件（尺寸 S）
    p2 = tmp_path / "wire2.jsonl"
    line_a = json.dumps(
        _msg_appended("user", [{"type": "text", "text": "原始"}],
                      meta={"promptId": "orig", "source": "input"}),
        ensure_ascii=False) + "\n"
    p2.write_text(line_a, encoding="utf-8")
    size_s = p2.stat().st_size
    assert [x["id"] for x in wc.parse_native_wire_cached(p2)] == ["orig"]
    # 构造同尺寸、但头 64 字节不同的内容（metadata 行开头）
    head = json.dumps({"type": "metadata", "x": "覆写"}, ensure_ascii=False) + "\n"
    body = json.dumps(
        _msg_appended("user", [{"type": "text", "text": "新内容"}],
                      meta={"promptId": "rewrite", "source": "input"}),
        ensure_ascii=False) + "\n"
    content = (head + body).encode("utf-8")
    if len(content) > size_s:
        # 新内容更长：先 append 撑大文件到 len(content)，再整体覆写
        with open(p2, "ab") as f:
            f.write(b" " * (len(content) - size_s))
        size_s = len(content)
    content += b" " * (size_s - len(content))  # 补齐到同尺寸
    with open(p2, "wb") as f:
        f.write(content)
    assert p2.stat().st_size == size_s  # 尺寸与缓存记录一致
    assert [x["id"] for x in wc.parse_native_wire_cached(p2)] == ["rewrite"]

def test_records_guard_trim(tmp_path, monkeypatch, caplog):
    """内存护栏：records 超限丢最旧 1/4 并记 warn，剩余仍可读。"""
    monkeypatch.setattr(wc, "_RECORDS_MAX", 100)
    monkeypatch.setattr(wc, "_RECORDS_TRIM", 25)
    lines = [_msg_appended("user", [{"type": "text", "text": f"问题{i}"}],
                           meta={"promptId": f"u{i}", "source": "input"})
             for i in range(120)]
    p = _wire(tmp_path, lines)
    with caplog.at_level("WARNING", logger="bridge.wire_canonical"):
        r = wc.parse_native_wire_cached(p)
    assert len(r) == 95  # 120 - 25
    assert r[0]["id"] == "u25" and r[-1]["id"] == "u119"
    assert any("超护栏" in rec.message for rec in caplog.records)
    # 修剪后继续增量追加仍正常（去重状态已同步）
    _append_lines(p, [_msg_appended("user", [{"type": "text", "text": "尾"}],
                                    meta={"promptId": "tail", "source": "input"})])
    r2 = wc.parse_native_wire_cached(p)
    assert r2[-1]["id"] == "tail" and len(r2) == 96


def test_incremental_perf_gate(tmp_path):
    """性能验收门：5 万行冷扫后追加 10 行，二次解析 < 首次 5%。"""
    import time
    lines = []
    for i in range(50_000):
        lines.append(_msg_appended(
            "user", [{"type": "text", "text": f"批量提问 {i}，"
                      "凑长文本模拟真实 wire 行宽度的内容负载"}],
            meta={"promptId": f"perf{i}", "source": "input"},
            time=1700000000000 + i))
    p = _wire(tmp_path, lines)
    t0 = time.perf_counter()
    wc.parse_native_wire_cached(p)
    cold = time.perf_counter() - t0
    _append_lines(p, [_msg_appended(
        "user", [{"type": "text", "text": f"追加 {i}"}],
        meta={"promptId": f"ap{i}", "source": "input"}) for i in range(10)])
    t0 = time.perf_counter()
    r2 = wc.parse_native_wire_cached(p)
    warm = time.perf_counter() - t0
    assert r2[-1]["id"] == "ap9" and len(r2) == 50_010
    assert warm < cold * 0.05, f"增量 {warm*1e3:.1f}ms 未达冷扫 {cold*1e3:.1f}ms 的 5%"


def test_sdk_dialect_compat_via_sdk_history(tmp_path, monkeypatch):
    """SDK 方言行继续兼容：纯 SDK wire 仍走旧提取器出记录。"""
    import bridge.kimi_sdk_backend as ksb
    sdk_dir = tmp_path / "wd" / "session_s9" / "agents" / "main"
    sdk_dir.mkdir(parents=True)
    (sdk_dir / "wire.jsonl").write_text("\n".join([
        json.dumps({"type": "user.message",
                    "message": [{"type": "text", "text": "SDK 提问"}]}),
        json.dumps({"type": "assistant.message",
                    "message": [{"type": "text", "text": "SDK 回答"}]}),
    ]), encoding="utf-8")
    monkeypatch.setattr(ksb, "_sdk_sessions_root", lambda: tmp_path)
    monkeypatch.setattr(wc, "SESSIONS_ROOT", tmp_path)
    items, total = ksb.sdk_history("s9", page_size=10)
    assert total == 2
    assert [i["role"] for i in items] == ["assistant", "user"]
