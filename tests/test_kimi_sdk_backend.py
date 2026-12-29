"""kimi SDK 适配层单测：mock SDK 句柄覆盖生命周期/审批/历史/steer/cancel。

不依赖 kimi-agent-sdk 真实安装（bridge venv 是 py3.11，SDK 需 py3.12）：
_SdkHandle 被假句柄替换，_handle_approval 的假 ApprovalRequest 只需
resolve()/description/sender/action/tool_call_id 形状。灰度分发
（backend.registry() 选 SDK/ACP）单独用 env 验证。

pytest + anyio（asyncio backend）：python3 -m pytest tests/test_kimi_sdk_backend.py
"""
from __future__ import annotations

import asyncio
import json
import uuid
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bridge.kimi_sdk_config
import bridge.kimi_sdk_backend as ksb
from bridge.toml_compat import tomllib


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---------- 假 SDK 句柄 ----------

class FakeApproval:
    def __init__(self, description="run shell: ls", sender="shell",
                 action="execute"):
        self.id = uuid.uuid4().hex[:12]
        self.tool_call_id = "tc1"
        self.sender = sender
        self.action = action
        self.description = description
        self.resolved_with = None
        self.feedback = ""

    def resolve(self, response, feedback=""):
        self.resolved_with = response
        self.feedback = feedback


def FakeWireMsg(name: str, **attrs):
    """以真实类名模拟 SDK WireMessage 分发（_MessageAggregator.feed 按
    type(msg).__name__ 与 isinstance 分支，故必须造出独立类型）。"""

    def model_dump(self):
        return {"type": name,
                **{k: v for k, v in self.__dict__.items()
                   if not k.startswith("_")}}

    attrs.setdefault("model_dump", model_dump)
    cls = type(name, (), {"__init__": lambda self, **kw: self.__dict__.update(kw),
                          **{k: v for k, v in attrs.items()
                             if not callable(v)}})
    obj = cls()
    obj.__dict__.update({k: v for k, v in attrs.items() if callable(v)})
    # 把方法绑回去
    for k, v in attrs.items():
        if callable(v):
            obj.__dict__[k] = v
    return obj


class TextPartMsg:
    def __init__(self, text):
        self._text = text

    def model_dump(self):
        return {"type": "text", "text": self._text}


class ThinkPartMsg:
    def __init__(self, think):
        self._think = think

    def model_dump(self):
        return {"type": "think", "think": self._think}


class FakeSoul:
    def __init__(self):
        self.steered: list = []

    def steer(self, content):
        self.steered.append(content)


class FakeCli:
    def __init__(self, with_steer=True):
        self.soul = FakeSoul() if with_steer else type("S", (), {})()


class FakeSdkSession:
    def __init__(self, with_steer=True):
        self._cli = FakeCli(with_steer)
        self.id = "session_" + uuid.uuid4().hex
        self.cancelled = False
        self._gone = False

    def prompt(self, content):
        async def gen():
            if False:
                yield
        return gen()

    def cancel(self):
        self.cancelled = True

    async def close(self):
        pass


class FakeHandle:
    """替换 _SdkHandle：记录 ensure/run/steer/cancel，喂入 wire 脚本。"""

    def __init__(self, wire_script=None, with_steer=True):
        self.session = None
        self.cfg = None
        self.with_steer = with_steer
        self.wire_script = wire_script or []
        self.ensure_calls: list[tuple] = []
        self.runs = 0
        self.closed = False

    async def ensure(self, session_id, cwd, model, permission_mode):
        self.ensure_calls.append((session_id, cwd, model, permission_mode))
        if self.session is None or getattr(self.session, "_gone", False):
            self.session = FakeSdkSession(self.with_steer)
            self.session.id = session_id

    def run(self, content):
        self.runs += 1
        script = list(self.wire_script)

        async def gen():
            for msg in script:
                yield msg
        return gen()

    def steer(self, content):
        if not self.with_steer:
            return "sdk steer 不可用"
        if self.session is None:
            return "session 未创建"
        self.session._cli.soul.steer(content)
        return ""

    def cancel(self):
        if self.session:
            self.session.cancel()

    def sdk_id(self):
        return getattr(self.session, "id", "") or ""

    async def close(self):
        self.closed = True
        if self.session is not None:
            self.session._gone = True   # ensure() 下次重建（对齐 _SdkHandle.close）
        self.session = None


class FakeHub:
    def __init__(self):
        self.ops: list[dict] = []
        self.work: list[tuple] = []

    async def broadcast_ops(self, session_id, ops):
        self.ops.extend(ops)

    async def work_changed(self, session_id, busy):
        self.work.append((session_id, busy))


def make_session(handle=None, monkeypatch=None, tmp_path=None,
                 dispatch_id=""):
    sess = ksb.KimiSdkSession.__new__(ksb.KimiSdkSession)   # 跳过 hub 单例
    sess.session_id = "s1"
    sess.hub = FakeHub()
    sess.busy = False
    sess.last_touch = 0.0
    sess.queue = []
    sess.active = None
    sess.pending_approvals = {}
    sess.pending_questions = {}
    sess._lock = asyncio.Lock()
    sess._handle = handle or FakeHandle()
    sess._mode = "manual"
    sess._task = None
    sess._steer_seq = 0
    if monkeypatch is not None and tmp_path is not None:
        monkeypatch.setattr(ksb, "_MSG_DIR", tmp_path / "messages")
        monkeypatch.setattr(ksb.session_meta, "get",
                            lambda sid: {"worktree_state": "", "cwd": "/tmp",
                                         "worktree_path": "", "title": "t",
                                         "kimi_adapter": "",
                                         "kimi_capabilities": "",
                                         "kimi_sdk_session_id": "",
                                         "dispatch_id": dispatch_id})
        monkeypatch.setattr(ksb.session_meta, "update", lambda sid, **kw: None)
    return sess


async def _drain(sess, timeout=2.0):
    """等 turn task 收尾（send/steer 里 create_task 的 _turn）。"""
    if sess._task is None:
        return
    await asyncio.wait_for(asyncio.shield(sess._task), timeout)
    for _ in range(20):                 # 让 task 内最后的 broadcast 落地
        await asyncio.sleep(0.01)
        if sess._task is None or sess._task.done():
            break


# ---------- 生命周期 ----------

async def test_send_spawns_and_runs_turn(monkeypatch, tmp_path, anyio_backend):
    handle = FakeHandle(wire_script=[
        FakeWireMsg("TurnBegin"),
        ThinkPartMsg("thinking..."),
        TextPartMsg("你好"),
        TextPartMsg("世界"),
        FakeWireMsg("TurnEnd"),
    ])
    sess = make_session(handle, monkeypatch, tmp_path)
    status = await sess.send([{"type": "text", "text": "hi"}],
                             model="", plan_mode=False,
                             permission_mode="manual")
    assert status == "running"
    await _drain(sess)
    assert handle.runs == 1
    assert sess.busy is False                       # turn 已结束
    kinds = [op.get("op") for op in sess.hub.ops]
    assert "turn.upsert" in kinds and "frame.upsert" in kinds
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert states == ["running", "completed"]
    frames = [op["frame"]["text"] for op in sess.hub.ops
              if op.get("op") == "frame.upsert"]
    assert any("你好世界" in f for f in frames)      # text 帧拼接
    assert any("thinking" in f for f in frames)      # think 帧
    lines = (tmp_path / "messages" / "s1.jsonl").read_text(encoding="utf-8")
    recs = [json.loads(l) for l in lines.splitlines()]
    assert any(r.get("role") == "assistant" and "你好世界" in
               r["content"][0]["text"] for r in recs)


async def test_send_busy_queues(monkeypatch, tmp_path, anyio_backend):
    handle = FakeHandle()
    sess = make_session(handle, monkeypatch, tmp_path)
    sess.busy = True
    sess.active = {"content": []}
    # 真实忙碌：_task 是仍在运行（未 done）的轮次任务 → 正常排队
    async def _hold():
        await asyncio.sleep(30)
    sess._task = asyncio.ensure_future(_hold())
    try:
        status = await sess.send([{"type": "text", "text": "q1"}], "", False,
                                 "manual")
        assert status == "queued"
        assert len(sess.queue) == 1 and sess.queue[0]["prompt_id"]
    finally:
        sess._task.cancel()


async def test_ensure_proc_uses_worktree(monkeypatch, tmp_path, anyio_backend):
    handle = FakeHandle()

    def fake_get(sid):
        return {"worktree_state": "ready", "worktree_path": "/wt/dir",
                "cwd": "/orig", "title": "", "kimi_adapter": "",
                "kimi_capabilities": "", "kimi_sdk_session_id": ""}

    updates = []
    monkeypatch.setattr(ksb.session_meta, "get", fake_get)
    monkeypatch.setattr(ksb.session_meta, "update",
                        lambda sid, **kw: updates.append((sid, kw)))
    monkeypatch.setattr(ksb, "_MSG_DIR", tmp_path / "messages")
    sess = make_session(handle, monkeypatch, tmp_path)
    monkeypatch.setattr(ksb.session_meta, "get", fake_get)   # 覆盖 make_session 桩
    monkeypatch.setattr(ksb.session_meta, "update",
                        lambda sid, **kw: updates.append((sid, kw)))
    await sess.ensure_proc(model="k3", permission_mode="auto")
    assert handle.ensure_calls[0][1] == "/wt/dir"    # worktree 优先
    assert handle.ensure_calls[0][3] == "auto"
    assert updates and updates[0][1]["kimi_adapter"] == "kimi-agent-sdk"
    assert "steer=midturn,cancel=event" in updates[0][1]["kimi_capabilities"]


# ---------- 审批 ----------

async def test_approval_manual_goes_through_bridge(monkeypatch, tmp_path,
                                                   anyio_backend):
    req = FakeApproval(description="execute: rm -rf /")
    handle = FakeHandle(wire_script=[req, FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)
    sess._mode = "manual"
    task = asyncio.ensure_future(sess._turn([{"type": "text", "text": "hi"}]))
    await asyncio.sleep(0.05)
    assert len(sess.pending_approvals) == 1
    entry = next(iter(sess.pending_approvals.values()))
    assert entry["tool_name"] == "shell"
    assert "rm -rf" in entry["tool_input_display"]["summary"]
    assert sess.decide_approval(entry["approval_id"], True) is True
    await task
    assert req.resolved_with == "approve_always"


async def test_approval_auto_resolves_immediately(monkeypatch, tmp_path,
                                                  anyio_backend):
    req = FakeApproval()
    handle = FakeHandle(wire_script=[req, FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)
    sess._mode = "auto"
    await sess._turn([{"type": "text", "text": "hi"}])
    assert req.resolved_with == "approve_for_session"
    assert not sess.pending_approvals


async def test_approval_reject_sends_feedback(monkeypatch, tmp_path,
                                              anyio_backend):
    req = FakeApproval()
    handle = FakeHandle(wire_script=[req, FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)
    sess._mode = "manual"
    task = asyncio.ensure_future(sess._turn([{"type": "text", "text": "hi"}]))
    await asyncio.sleep(0.05)
    entry = next(iter(sess.pending_approvals.values()))
    assert sess.decide_approval(entry["approval_id"], False) is True
    await task
    assert req.resolved_with == "reject"
    assert req.feedback == "用户拒绝"


# ---------- cancel ----------

async def test_interrupt_cancels_sdk_session(monkeypatch, tmp_path,
                                             anyio_backend):
    handle = FakeHandle()
    sess = make_session(handle, monkeypatch, tmp_path)
    sess.busy = True
    sess.active = {"content": []}
    sess.queue = [{"prompt_id": "p1", "content": []}]
    await sess.interrupt()
    assert sess.busy is False and sess.queue == [] and sess.active is None
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert states == ["cancelled"]


# ---------- steer ----------

async def test_steer_midturn_with_sdk_soul(monkeypatch, tmp_path, anyio_backend):
    handle = FakeHandle(with_steer=True)
    sess = make_session(handle, monkeypatch, tmp_path)
    sess.busy = True
    sess.active = {"content": []}
    await sess.ensure_proc("", "manual")          # 先建 session 再 steer
    entry = {"prompt_id": "p1", "content": [{"type": "text", "text": "补充"}],
             "model": "", "plan_mode": False, "permission_mode": "manual",
             "steered": False}
    sess.queue = [entry]
    steered, msg = await sess.steer(["p1"])
    assert steered == ["p1"] and msg == ""
    assert sess.queue == []                    # 已注入，出队
    assert handle.session._cli.soul.steered    # 真到了 SDK soul


async def test_steer_falls_back_to_queue_without_soul(monkeypatch, tmp_path,
                                                      anyio_backend):
    handle = FakeHandle(with_steer=False)
    sess = make_session(handle, monkeypatch, tmp_path)
    sess.busy = True
    sess.active = {"content": []}
    entry = {"prompt_id": "p1", "content": [{"type": "text", "text": "m"}],
             "steered": False}
    sess.queue = [entry]
    steered, msg = await sess.steer(["p1"])
    assert steered == ["p1"] and msg == ""
    assert sess.queue[0] is entry and entry["steered"] is True   # 降级排队
    assert sess.queue.index(entry) == 0


async def test_steer_requires_active_turn(monkeypatch, tmp_path, anyio_backend):
    sess = make_session(FakeHandle(), monkeypatch, tmp_path)
    steered, msg = await sess.steer(["p1"])
    assert steered == [] and "no active turn" in msg


# ---------- wire 直读历史 ----------

def test_sdk_history_from_wire(monkeypatch, tmp_path):
    d = tmp_path / "wd_x" / "session_abc123" / "agents" / "main"
    d.mkdir(parents=True)
    (d / "wire.jsonl").write_text("\n".join([
        json.dumps({"type": "user.message",
                    "message": [{"type": "text", "text": "第一问"}]}),
        json.dumps({"type": "assistant.message",
                    "message": [{"type": "think", "think": "想"},
                                {"type": "text", "text": "第一答"}]}),
        json.dumps({"type": "event",
                    "event": {"type": "steer.input",
                              "user_input": [{"type": "text",
                                              "text": "补充"}]}}),
        "{bad json",
        json.dumps({"type": "event",
                    "event": {"type": "tool.call", "name": "shell",
                              "args": {"cmd": "ls"}}}),
    ]), encoding="utf-8")
    monkeypatch.setattr(ksb, "_sdk_sessions_root", lambda: tmp_path)
    items, total = ksb.sdk_history("abc123", page_size=10)
    assert total == 4
    roles = [it["role"] for it in items]         # 最新在前
    assert roles == ["assistant", "user", "assistant", "user"]
    assert items[-1]["content"][0]["text"] == "第一问"
    steer_item = next(i for i in items if "补充" in i["content"][0]["text"])
    assert steer_item["content"][0]["text"].startswith(ksb.STEER_MARK)
    assert "[工具] shell" in items[0]["content"][0]["text"]


async def test_read_messages_rebuilds_bridge_file(monkeypatch, tmp_path,
                                                  anyio_backend):
    d = tmp_path / "wd" / "session_s1" / "agents" / "main"
    d.mkdir(parents=True)
    (d / "wire.jsonl").write_text(json.dumps(
        {"type": "user.message", "message": "hi"}) + "\n", encoding="utf-8")
    monkeypatch.setattr(ksb, "_sdk_sessions_root", lambda: tmp_path)
    monkeypatch.setattr(ksb.session_meta, "get",
                        lambda sid: {"worktree_state": "", "cwd": ""})
    monkeypatch.setattr(ksb.session_meta, "update", lambda sid, **kw: None)
    monkeypatch.setattr(ksb, "_MSG_DIR", tmp_path / "messages")
    sess = make_session()
    items, total = await sess.read_messages(10)
    assert total == 1 and items[0]["role"] == "user"
    assert (tmp_path / "messages" / "s1.jsonl").exists()


# ---------- 灰度分发 ----------

def test_registry_dispatch_env(monkeypatch):
    """灰度分发：BRIDGE_BACKEND/KIMI_CLI_ADAPTER 驱动 backend.registry()。

    关键隔离： importlib.reload(backend) 会从 env 重新求值 BACKEND，把模块
    属性定格成 kimi；authz.current_backend() 读的就是这个属性。monkeypatch
    要到测试结束后才还 env，所以 finally 里必须先还原 env 再 reload，否则
    残留 BACKEND=kimi 污染后续模块（实测：单跑 p3_grants 4 passed，与本测试
    同跑就 2 failed "no grant for backend 'kimi'"）。"""
    import importlib
    import os as _os
    import bridge.backend as backend
    from bridge import kimi_backend

    saved_env_backend = _os.environ.get("BRIDGE_BACKEND")
    saved_env_adapter = _os.environ.get("KIMI_CLI_ADAPTER")
    try:
        monkeypatch.setenv("BRIDGE_BACKEND", "kimi")
        monkeypatch.setenv("KIMI_CLI_ADAPTER", "acp")
        importlib.reload(backend)
        assert backend.registry() is kimi_backend.registry

        monkeypatch.setenv("KIMI_CLI_ADAPTER", "sdk")
        importlib.reload(backend)
        monkeypatch.setattr(ksb, "SDK_AVAILABLE", True)
        assert backend.registry() is ksb.registry

        monkeypatch.setattr(ksb, "SDK_AVAILABLE", False)  # SDK 缺失回落 ACP
        assert backend.registry() is kimi_backend.registry
    finally:
        # 先还原 env，再 reload —— reload 只认 env，直接设模块属性会被覆盖
        if saved_env_backend is None:
            monkeypatch.delenv("BRIDGE_BACKEND", raising=False)
        else:
            monkeypatch.setenv("BRIDGE_BACKEND", saved_env_backend)
        if saved_env_adapter is None:
            monkeypatch.delenv("KIMI_CLI_ADAPTER", raising=False)
        else:
            monkeypatch.setenv("KIMI_CLI_ADAPTER", saved_env_adapter)
        importlib.reload(backend)


# ---------- SDK share 目录治理（kimi_sdk_config） ----------

def test_link_sessions_windows_real_dir(monkeypatch, tmp_path):
    """Windows：symlink/junction 触发 WinError 448（turn 零产出根因），
    share/sessions 必须是真实目录；已有坏链接先摘除。"""
    import bridge.kimi_sdk_config as ksc
    share = tmp_path / "share"
    share.mkdir()
    link = share / "sessions"
    link.mkdir()
    (link / "stale.txt").write_text("x")     # 旧真实目录内容保留
    monkeypatch.setattr(ksc.os, "name", "nt")
    assert ksc._link_sessions(share, tmp_path / "native") == "real-dir"
    assert link.is_dir() and not link.is_symlink()
    assert (link / "stale.txt").exists()     # 真目录幂等，不动既有内容
    assert ksc._link_sessions(share, tmp_path / "native") == "real-dir"


def test_link_sessions_posix_symlink(monkeypatch, tmp_path):
    """POSIX：符号链接同店（resume 命中 native 会话）。"""
    import bridge.kimi_sdk_config as ksc
    share = tmp_path / "share"
    share.mkdir()
    native = tmp_path / "native"
    monkeypatch.setattr(ksc.os, "name", "posix")
    assert ksc._link_sessions(share, native) == "linked"
    link = share / "sessions"
    assert link.is_symlink() and link.resolve() == native.resolve()
    assert ksc._link_sessions(share, native) == "linked"   # 幂等


# ---------- SDK 转录 usage / 定位 ----------

def _write_sdk_context(root, work_dir, sid, lines):
    d = root / work_dir / sid
    d.mkdir(parents=True)
    (d / "context.jsonl").write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
        encoding="utf-8")
    return d / "context.jsonl"


def test_sdk_context_usage_reads_last_token_count(monkeypatch, tmp_path):
    import bridge.kimi_sdk_config as ksc
    share = tmp_path / "sdk-share"
    monkeypatch.setattr(ksc, "sdk_share_dir", lambda: share)
    monkeypatch.setenv("KIMI_SDK_SHARE_DIR", str(share))
    _write_sdk_context(share / "sessions", "wd_a", "sid-1", [
        {"role": "_checkpoint", "id": 0},
        {"role": "user", "content": "ping"},
        {"role": "_usage", "token_count": 8981},
        {"role": "assistant", "content": [{"type": "text", "text": "pong"}]},
        {"role": "_usage", "token_count": 9028},
    ])
    tokens, _limit = ksb.sdk_context_usage("sid-1")
    assert tokens == 9028


def test_sdk_context_usage_missing_returns_zero(monkeypatch, tmp_path):
    import bridge.kimi_sdk_config as ksc
    monkeypatch.setattr(ksc, "sdk_share_dir", lambda: tmp_path / "none")
    assert ksb.sdk_context_usage("nope") == (0, 0)


def test_read_sdk_context_strips_session_prefix(monkeypatch, tmp_path):
    """native 风格 session_ 前缀 id 也能定位裸 uuid 的 SDK 转录。"""
    import bridge.kimi_sdk_config as ksc
    share = tmp_path / "sdk-share"
    monkeypatch.setattr(ksc, "sdk_share_dir", lambda: share)
    _write_sdk_context(share / "sessions", "wd_a", "bare-uuid", [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "text", "text": "yo"}]},
    ])
    recs = ksb.read_sdk_context("session_bare-uuid")
    assert recs is not None
    assert [r["role"] for r in recs] == ["user", "assistant"]

# ---------- 模型名正典化（2026-12-04 LLMNotSet 复发根治） ----------

DECLARED = ["auto:kimi", "kimi-code/kimi-for-coding",
            "zcode/glm-5.3-flash", "amd/deepseek-v4-flash"]

def test_canonical_model_key_prefers_exact_match():
    """第三方 provider 别名（auto:kimi）绝不能被补成 kimi-code/ 前缀——
    旧逻辑如此改写致 config.models 查无此键 → 空 LLMModel → LLMNotSet。"""
    import bridge.kimi_sdk_config as ksc
    assert ksc.canonical_model_key("auto:kimi", DECLARED) == "auto:kimi"
    assert ksc.canonical_model_key("zcode/glm-5.3-flash", DECLARED) == \
        "zcode/glm-5.3-flash"
    assert ksc.canonical_model_key("amd/deepseek-v4-flash", DECLARED) == \
        "amd/deepseek-v4-flash"

def test_canonical_model_key_bare_official_adds_prefix():
    """裸官方名（kimi-for-coding）仍补 kimi-code/ 前缀（X1 初修语义保留）。"""
    import bridge.kimi_sdk_config as ksc
    assert ksc.canonical_model_key("kimi-for-coding", DECLARED) == \
        "kimi-code/kimi-for-coding"

def test_canonical_model_key_unknown_passthrough():
    """声明键与官方补前缀都查不到时原样透传（交由 SDK 报明确错误）。"""
    import bridge.kimi_sdk_config as ksc
    assert ksc.canonical_model_key("ghost-model", DECLARED) == "ghost-model"
    assert ksc.canonical_model_key("acme/ghost-model", DECLARED) == \
        "acme/ghost-model"

def test_canonical_model_key_empty_and_fallback(monkeypatch, tmp_path):
    import bridge.kimi_sdk_config as ksc
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(tmp_path / "absent.toml"))
    assert ksc.canonical_model_key("", DECLARED) == ""
    assert ksc.canonical_model_key("   ", DECLARED) == ""
    # declared 不可得 → 保留旧行为（裸名补前缀）防官方裸名回归
    assert ksc.canonical_model_key("kimi-for-coding", []) == \
        "kimi-code/kimi-for-coding"
    assert ksc.canonical_model_key("auto:kimi", None) == "kimi-code/auto:kimi"
    assert ksc.canonical_model_key("acme/model", None) == "acme/model"

def test_canonical_model_key_reads_native_config(monkeypatch, tmp_path):
    """declared 缺省时现取 native config.toml 的 [models] 键。"""
    import bridge.kimi_sdk_config as ksc
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'default_model = "auto:kimi"\n'
        '[models."auto:kimi"]\nprovider = "unwalled"\nmodel = "auto:kimi"\n',
        encoding="utf-8")
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(cfg))
    assert ksc.kimi_declared_model_keys() == ["auto:kimi"]
    assert ksc.canonical_model_key("auto:kimi") == "auto:kimi"


def test_default_sdk_model_prefers_valid_config_default(monkeypatch, tmp_path):
    """native 配置 default_model 为声明键 → 默认沿用之。"""
    import bridge.kimi_sdk_config as ksc
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'default_model = "unwalled/deepseek-v4-flash"\n'
        '[models."unwalled/deepseek-v4-flash"]\n'
        'provider = "unwalled"\nmodel = "deepseek-v4-flash"\n',
        encoding="utf-8")
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(cfg))
    assert ksc.default_sdk_model() == "unwalled/deepseek-v4-flash"


def test_default_sdk_model_unknown_default_falls_to_official(monkeypatch,
                                                            tmp_path):
    """default_model 是 CLI 别名（auto:kimi）未列入声明键 → 回落官方默认。
    复刻 2026-12-07 LLMNotSet 复发：原生 default_model=auto:kimi 而声明只有
    unwalled/auto:kimi → build_sdk_config 把 default_model 净化成空 → SDK
    无 LLM。default_sdk_model 必须落到 kimi-code/kimi-for-coding。"""
    import bridge.kimi_sdk_config as ksc
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'default_model = "auto:kimi"\n'
        '[models."unwalled/auto:kimi"]\nprovider = "unwalled"\n'
        'model = "auto:kimi"\n'
        '[models."kimi-code/kimi-for-coding"]\n'
        'provider = "managed:kimi-code"\nmodel = "kimi-for-coding"\n',
        encoding="utf-8")
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(cfg))
    assert ksc.default_sdk_model() == "kimi-code/kimi-for-coding"


def test_default_sdk_model_no_declared_returns_empty(monkeypatch, tmp_path):
    """无声明键（配置缺失）→ 空串（SDK 自行报明确错误）。"""
    import bridge.kimi_sdk_config as ksc
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(tmp_path / "absent.toml"))
    assert ksc.default_sdk_model([]) == ""
    assert ksc.default_sdk_model() == ""


def test_sdk_ensure_model_fallback(monkeypatch, tmp_path):
    """SDK 建会话/发 turn 模型解析：空 model 与 CLI 别名 auto:kimi 都落到
    合法声明键（2026-12-07 LLMNotSet 复发根治）。"""
    import bridge.kimi_sdk_config as ksc
    import bridge.kimi_sdk_backend as ksb
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'default_model = "auto:kimi"\n'
        '[models."kimi-code/kimi-for-coding"]\n'
        'provider = "managed:kimi-code"\nmodel = "kimi-for-coding"\n'
        '[models."unwalled/auto:kimi"]\nprovider = "unwalled"\n'
        'model = "auto:kimi"\n',
        encoding="utf-8")
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(cfg))
    keys = ksc.kimi_declared_model_keys() or []

    def ensure_model(model: str):
        m = (model or "").strip() or None
        if m:
            m = ksc.canonical_model_key(m) or None
        if not m or m not in keys:
            m = ksc.default_sdk_model() or None
        return m

    assert ensure_model("") == "kimi-code/kimi-for-coding"
    assert ensure_model(None) == "kimi-code/kimi-for-coding"
    # CLI 别名 auto:kimi 不是声明键（声明是 unwalled/auto:kimi）→ 回落官方默认
    assert ensure_model("auto:kimi") == "kimi-code/kimi-for-coding"
    assert ensure_model("unwalled/auto:kimi") == "unwalled/auto:kimi"
    assert ensure_model("kimi-code/kimi-for-coding") == \
        "kimi-code/kimi-for-coding"

# ---------- Fix 3：凭证 overlay 合并（cred_sync 写 → 桥 SDK 配置读） ----------

def test_kimi_build_sdk_config_merges_overlay(monkeypatch, tmp_path):
    """Fix 3：build_sdk_config 把 overlay 的 provider/model 合并进 share 配置，
    native 无 models 也不回 minimal（凭证新增模型必须落地）。"""
    import bridge.kimi_sdk_config as ksc
    import bridge.config as bconfig
    data_dir = tmp_path / "bridge-data"
    data_dir.mkdir(parents=True)
    monkeypatch.setattr(bconfig, "DATA_DIR", data_dir)
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(tmp_path / "absent-native.toml"))
    overlay = {
        "providers": {"k1": {"type": "openai_responses", "base_url": "https://x",
                             "api_key": "sk-abc"}},
        "models": {"k1/m1": {"provider": "k1", "model": "m1",
                             "max_context_size": 1048576,
                             "capabilities": ["thinking"]}},
    }
    (data_dir / "kimi_cred_overlay.json").write_text(
        json.dumps(overlay, ensure_ascii=False), encoding="utf-8")
    cfg, source = ksc.build_sdk_config()
    assert cfg["providers"]["k1"]["type"] == "openai_responses"
    assert cfg["models"]["k1/m1"]["provider"] == "k1"
    assert cfg["models"]["k1/m1"]["max_context_size"] == 1048576
    assert source in ("native+overlay",)


def test_kimi_declared_model_keys_includes_overlay(monkeypatch, tmp_path):
    """Fix 3：kimi_declared_model_keys 返回 native + overlay 的模型键。"""
    import bridge.kimi_sdk_config as ksc
    import bridge.config as bconfig
    data_dir = tmp_path / "bridge-data"
    data_dir.mkdir(parents=True)
    monkeypatch.setattr(bconfig, "DATA_DIR", data_dir)
    cfg = tmp_path / "config.toml"
    cfg.write_text('[models."kimi-code/kimi-for-coding"]\nprovider = "x"\n'
                   'model = "kimi-for-coding"\n', encoding="utf-8")
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(cfg))
    (data_dir / "kimi_cred_overlay.json").write_text(
        json.dumps({"providers": {}, "models": {"k1/m1": {"provider": "k1"}}},
                   ensure_ascii=False), encoding="utf-8")
    keys = ksc.kimi_declared_model_keys()
    assert "kimi-code/kimi-for-coding" in keys
    assert "k1/m1" in keys


def test_kimi_overlay_merge_survives_ensure_sdk_share_dir(monkeypatch,
                                                          tmp_path):
    """Fix 3：ensure_sdk_share_dir 重建 config.toml 时 overlay 不丢（此前每次
    会话 spawn 从 native 重建，cred 写入被冲掉）。"""
    import bridge.kimi_sdk_config as ksc
    import bridge.config as bconfig
    share = tmp_path / "share"
    share.mkdir()
    data_dir = tmp_path / "bridge-data"
    data_dir.mkdir(parents=True)
    monkeypatch.setattr(ksc, "sdk_share_dir", lambda: share)
    monkeypatch.setattr(bconfig, "DATA_DIR", data_dir)
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(tmp_path / "absent-native.toml"))
    (data_dir / "kimi_cred_overlay.json").write_text(
        json.dumps({
            "providers": {"k1": {"type": "kimi", "base_url": "https://x",
                                 "api_key": "sk-abc"}},
            "models": {"k1/m1": {"provider": "k1", "model": "m1",
                                 "max_context_size": 262144,
                                 "capabilities": ["thinking"]}},
        }, ensure_ascii=False), encoding="utf-8")
    ksc.ensure_sdk_share_dir()
    cfg = tomllib.loads((share / "config.toml").read_text())
    assert cfg["providers"]["k1"]["type"] == "kimi"
    assert cfg["models"]["k1/m1"]["max_context_size"] == 262144


# ---------- SDK 1.45 凭证必填与无凭证预设过滤（HTTP 500 根因） ----------

def _invalid_credential_fixture() -> dict:
    model = {
        "model": "kimi-for-coding",
        "max_context_size": 128000,
        "capabilities": ["thinking", "tool_use"],
    }
    return {
        "default_model": "Kimi For Coding/kimi-for-coding",
        "providers": {
            "Kimi For Coding": {
                "display_name": "Kimi For Coding (kimi.com)",
                "base_url": "https" + "://api.kimi.com/coding/v1",
                "type": "kimi",
            },
            "managed:kimi-code": {
                "type": "kimi", "base_url": "https://api.kimi.com",
                "api_key": "sk-managed",
            },
            "unwalled": {
                "type": "openai_responses", "base_url": "https://u/v1",
                "api_key": "{{SECRET_1kjm9f2e}}",
            },
        },
        "models": {
            **{f"Kimi For Coding/kimi-{i}": {**model, "provider": "Kimi For Coding"}
               for i in range(7)},
            "managed:kimi-code/kimi-for-coding": {
                **model, "provider": "managed:kimi-code"},
            "unwalled/auto:kimi": {**model, "provider": "unwalled",
                                   "model": "auto:kimi"},
        },
    }


def test_filter_credentials_removes_provider_and_models_without_input_mutation(
        monkeypatch, tmp_path):
    import bridge.kimi_sdk_config as ksc
    original = _invalid_credential_fixture()
    original_json = json.dumps(original, ensure_ascii=False, sort_keys=True)

    filtered, _removed = ksc.filter_capabilities(original)

    assert json.dumps(original, ensure_ascii=False, sort_keys=True) == \
        original_json
    assert "Kimi For Coding" not in filtered["providers"]
    assert not [k for k in filtered["models"]
                if k.startswith("Kimi For Coding/")]
    assert set(filtered["providers"]) == {"managed:kimi-code", "unwalled"}
    assert set(filtered["models"]) == {
        "managed:kimi-code/kimi-for-coding", "unwalled/auto:kimi"}
    assert filtered["default_model"] == ""

    import bridge.config as bconfig
    data_dir = tmp_path / "bridge-data-filter"
    data_dir.mkdir(parents=True)
    monkeypatch.setattr(bconfig, "DATA_DIR", data_dir)
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(tmp_path / "absent-filter.toml"))
    monkeypatch.setattr(ksc, "load_native_config_filtered",
                        lambda: (dict(original), []))
    cfg, _source = ksc.build_sdk_config()
    assert "Kimi For Coding" not in cfg["providers"]
    assert "unwalled/auto:kimi" in cfg["models"]
    assert cfg["providers"]["unwalled"]["base_url"] == "https://u/v1"


def test_oauth_provider_without_api_key_is_backfilled_and_kept(monkeypatch,
                                                              tmp_path):
    import bridge.kimi_sdk_config as ksc
    import bridge.config as bconfig
    data_dir = tmp_path / "bridge-data"
    data_dir.mkdir(parents=True)
    monkeypatch.setattr(bconfig, "DATA_DIR", data_dir)
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(tmp_path / "absent.toml"))
    (data_dir / "kimi_cred_overlay.json").write_text(json.dumps({
        "providers": {"oauth1": {"type": "kimi", "base_url": "https://o",
                                 "oauth": {"storage": "file", "key": "oauth"}}},
        "models": {"oauth1/m1": {"provider": "oauth1", "model": "m1"}},
    }, ensure_ascii=False), encoding="utf-8")
    cfg, _source = ksc.build_sdk_config()
    assert cfg["providers"]["oauth1"]["api_key"] == ""
    assert cfg["models"]["oauth1/m1"]["provider"] == "oauth1"


def test_effective_sdk_model_keys_excludes_removed_providers(monkeypatch,
                                                             tmp_path):
    import bridge.kimi_sdk_config as ksc
    fixture_key = "fixture-" + "key"
    cfg = tmp_path / "config.toml"
    cfg.write_text(ksc.dumps_toml({
        "providers": {
            "Kimi For Coding": {
                "base_url": "https" + "://api.kimi.com/coding/v1",
                "type": "kimi",
            },
            "unwalled": {
                "type": "kimi",
                "api_key": fixture_key,
            },
        },
        "models": {
            "Kimi For Coding/x": {"provider": "Kimi For Coding"},
            "unwalled/auto:kimi": {"provider": "unwalled"},
        },
    }), encoding="utf-8")
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(cfg))
    assert ksc.effective_sdk_model_keys() == ["unwalled/auto:kimi"]
    import bridge.config as bconfig
    data_dir = tmp_path / "bridge-data-default"
    data_dir.mkdir(parents=True)
    monkeypatch.setattr(bconfig, "DATA_DIR", data_dir)
    assert ksc.default_sdk_model() == "unwalled/auto:kimi"


REAL_CONFIG_JSON = r'''
{
  "auto_session_title": false,
  "background": {
    "keep_alive_on_exit": false,
    "max_running_tasks": 4
  },
  "database": {
    "global_search": true,
    "search": false
  },
  "default_model": "unwalled/auto:kimi",
  "default_permission_mode": "yolo",
  "default_plan_mode": false,
  "experimental": {
    "cli": {
      "context_inspector": true,
      "notify_user": true,
      "prompt_prediction": true,
      "tower": true
    }
  },
  "extra_skill_dirs": [
    "~/.claude/skills"
  ],
  "hooks": [],
  "loop_control": {
    "max_attempts_per_step": 3,
    "reserved_context_size": 50000
  },
  "mcp": {
    "client": {
      "tool_call_timeout_ms": 60000
    }
  },
  "merge_all_available_skills": true,
  "models": {
    "Kimi For Coding/k3": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "high",
      "display_name": "K3",
      "max_context_size": 1048576,
      "model": "k3",
      "provider": "Kimi For Coding",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "Kimi For Coding/k3-256k": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "high",
      "display_name": "K3-256k",
      "max_context_size": 262144,
      "model": "k3-256k",
      "provider": "Kimi For Coding",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "Kimi For Coding/k3.1-pro": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "high",
      "display_name": "K3.1 Pro",
      "max_context_size": 1048576,
      "model": "k3.1-pro",
      "provider": "Kimi For Coding",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "Kimi For Coding/k3.1-pro-highspeed": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "high",
      "display_name": "K3.1 Pro Highspeed 2x Usage Cost",
      "max_context_size": 1048576,
      "model": "k3.1-pro-highspeed",
      "provider": "Kimi For Coding",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "Kimi For Coding/k3.2-flash": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "high",
      "display_name": "K3.2 Flash",
      "max_context_size": 1048576,
      "model": "k3.2-flash",
      "provider": "Kimi For Coding",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "Kimi For Coding/kimi-for-coding": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "high",
      "display_name": "K2.8 Preview",
      "max_context_size": 1048576,
      "model": "kimi-for-coding",
      "provider": "Kimi For Coding",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "Kimi For Coding/kimi-for-coding-highspeed": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use"
      ],
      "display_name": "K2.7 Code Highspeed",
      "max_context_size": 262144,
      "model": "kimi-for-coding-highspeed",
      "provider": "Kimi For Coding"
    },
    "amd-radeon/DeepSeek-V4-Flash": {
      "capabilities": [
        "thinking",
        "tool_use"
      ],
      "display_name": "DeepSeek-V4-Flash (AMD 免费)",
      "max_context_size": 1048576,
      "model": "DeepSeek-V4-Flash",
      "provider": "amd-radeon"
    },
    "amd-radeon/DeepSeek-V4.1-Flash": {
      "adaptive_thinking": true,
      "capabilities": [
        "tool_use",
        "thinking",
        "image_in"
      ],
      "display_name": "DeepSeek-V4.1-Flash (AMD 免费)",
      "max_context_size": 1048576,
      "model": "DeepSeek-V4.1-Flash",
      "provider": "amd-radeon"
    },
    "kimi-code/k3": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "high",
      "display_name": "K3",
      "max_context_size": 1048576,
      "model": "k3",
      "provider": "managed:kimi-code",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "kimi-code/k3-256k": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "high",
      "display_name": "K3-256k",
      "max_context_size": 262144,
      "model": "k3-256k",
      "provider": "managed:kimi-code",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "kimi-code/k3.1-pro": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "high",
      "display_name": "K3.1 Pro",
      "max_context_size": 1048576,
      "model": "k3.1-pro",
      "provider": "managed:kimi-code",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "kimi-code/k3.1-pro-highspeed": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "high",
      "display_name": "K3.1 Pro Highspeed 2x Usage Cost",
      "max_context_size": 1048576,
      "model": "k3.1-pro-highspeed",
      "provider": "managed:kimi-code",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "kimi-code/kimi-for-coding": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use",
        "dynamically_loaded_tools"
      ],
      "default_effort": "max",
      "display_name": "K2.8 Preview",
      "max_context_size": 1048576,
      "model": "kimi-for-coding",
      "provider": "managed:kimi-code",
      "support_efforts": [
        "low",
        "high",
        "max"
      ]
    },
    "kimi-code/kimi-for-coding-highspeed": {
      "capabilities": [
        "thinking",
        "always_thinking",
        "image_in",
        "video_in",
        "tool_use"
      ],
      "display_name": "K2.7 Code Highspeed",
      "max_context_size": 262144,
      "model": "kimi-for-coding-highspeed",
      "provider": "managed:kimi-code"
    },
    "unwalled/Qwen4-35B-A3B": {
      "adaptive_thinking": true,
      "capabilities": [
        "tool_use",
        "thinking"
      ],
      "display_name": "Qwen4-35B-A3B",
      "max_context_size": 1048576,
      "model": "Qwen4-35B-A3B",
      "provider": "unwalled"
    },
    "unwalled/auto:cc-main": {
      "capabilities": [
        "thinking",
        "tool_use",
        "image_in"
      ],
      "display_name": "Unwalled auto:cc-main",
      "max_context_size": 1048576,
      "model": "auto:cc-main",
      "provider": "unwalled"
    },
    "unwalled/auto:codex": {
      "adaptive_thinking": true,
      "capabilities": [
        "tool_use",
        "thinking",
        "image_in"
      ],
      "display_name": "auto:codex",
      "max_context_size": 1048576,
      "model": "auto:codex",
      "provider": "unwalled"
    },
    "unwalled/auto:kimi": {
      "capabilities": [
        "thinking",
        "tool_use",
        "image_in"
      ],
      "display_name": "Unwalled auto:kimi",
      "max_context_size": 1048576,
      "model": "auto:kimi",
      "provider": "unwalled"
    },
    "unwalled/deepseek-aideepseek-v4.1-flash-1214": {
      "adaptive_thinking": true,
      "capabilities": [
        "tool_use",
        "thinking",
        "image_in"
      ],
      "display_name": "DeepSeek V4.1 Flash (AI 1214)",
      "max_context_size": 1048576,
      "model": "deepseek-aideepseek-v4.1-flash-1214",
      "provider": "unwalled"
    },
    "unwalled/deepseek-v4-flash": {
      "adaptive_thinking": true,
      "capabilities": [
        "tool_use",
        "thinking"
      ],
      "display_name": "Unwalled deepseek-v4-flash",
      "max_context_size": 1048576,
      "model": "deepseek-v4-flash",
      "provider": "unwalled"
    },
    "unwalled/gemini-4-carbon": {
      "adaptive_thinking": true,
      "capabilities": [
        "tool_use",
        "thinking",
        "image_in"
      ],
      "display_name": "gemini-4-carbon",
      "max_context_size": 1048576,
      "model": "gemini-4-carbon",
      "provider": "unwalled"
    },
    "unwalled/gemini-4-neon": {
      "adaptive_thinking": true,
      "capabilities": [
        "tool_use",
        "thinking",
        "image_in"
      ],
      "display_name": "gemini-4-neon",
      "max_context_size": 1048576,
      "model": "gemini-4-neon",
      "provider": "unwalled"
    },
    "unwalled/k3.1-pro": {
      "adaptive_thinking": true,
      "capabilities": [
        "tool_use",
        "thinking",
        "image_in"
      ],
      "display_name": "k3.1-pro",
      "max_context_size": 1048576,
      "model": "k3.1-pro",
      "provider": "unwalled"
    },
    "unwalled/k3.2-flash": {
      "adaptive_thinking": true,
      "capabilities": [
        "tool_use",
        "thinking",
        "image_in"
      ],
      "display_name": "k3.2-flash",
      "max_context_size": 1048576,
      "model": "k3.2-flash",
      "provider": "unwalled"
    },
    "unwalled/kimi-for-coding": {
      "adaptive_thinking": true,
      "capabilities": [
        "tool_use",
        "thinking",
        "image_in"
      ],
      "display_name": "kimi-for-coding",
      "max_context_size": 1048576,
      "model": "kimi-for-coding",
      "provider": "unwalled"
    },
    "zcode/glm-5.3-flash": {
      "capabilities": [
        "thinking"
      ],
      "display_name": "ZCode GLM-5.3-Flash (Start Plan 免费)",
      "max_context_size": 1000000,
      "model": "glm-5.3-flash",
      "provider": "zcode"
    }
  },
  "providers": {
    "Kimi For Coding": {
      "base_url": "SCHEME_HTTPS//api.kimi.com/coding/v1",
      "display_name": "Kimi For Coding (kimi.com)",
      "type": "kimi"
    },
    "amd-radeon": {
      "api_key": "fixture-key-9f8e7d6c5b4a-10",
      "base_url": "SCHEME_HTTPS//developer.amd.com.cn/radeon/api/v1",
      "type": "openai"
    },
    "managed:kimi-code": {
      "api_key": "fixture-key-9f8e7d6c5b4a-17",
      "base_url": "SCHEME_HTTPS//api.kimi.com/coding/v1",
      "custom_headers": {
        "User-Agent": "OpenClaw"
      },
      "type": "kimi"
    },
    "unwalled": {
      "api_key": "fixture-key-9f8e7d6c5b4a-08",
      "base_url": "SCHEME_HTTP//100.111.255.71:3001/v1",
      "type": "openai_responses"
    },
    "zcode": {
      "api_key": "fixture-key-9f8e7d6c5b4a-05",
      "base_url": "SCHEME_HTTP//127.0.0.1:8390/v1",
      "type": "openai"
    }
  },
  "secondary_model": {
    "models": {
      "unwalled/Qwen4-35B-A3B": {
        "description": "专用于处理超长只读文本（>20KB 的构建/运行日志、全量 git diff、完整测试套件输出）的高速信息压缩子代理。 【何时调用】：当需要从海量日志中定位报错堆栈、总结大规模代码变更摘要、或从全量测试输出中提取失败用例时，必须优先委派给此代理，以节省主代理上下文额度。",
        "effort": "off"
      },
      "unwalled/auto:codex": {
        "description": "这里是低成本模型，常规编码优先使用。",
        "effort": "off"
      },
      "unwalled/auto:kimi": "复杂一些的任务可以使用它。",
      "unwalled/deepseek-v4-flash": {
        "description": "低成本编码模型，日常可以使用。",
        "effort": "off"
      },
      "unwalled/gemini-4-carbon": "首席架构师与疑难杂症终极裁判。单次调用成本极高且耗时较长（1~5分钟），必须严格克制使用。 【仅在以下 4 种情况调用】： 1. 主代理在同一个 Bug 上连续尝试修复失败 >= 3 次，陷入死循环时； 2. 启动大型新功能或跨多模块重构前，需要制定全局架构方案与接口契约时； 3. 涉及鉴权、资金、加密、高并发锁等核心模块上线前的安全漏洞与边界审计； 4. 需要直接解析大型 PDF/Office 需求文档或长视频录屏来提取开发规范时。",
      "unwalled/k3.1-pro": "这是高阶模型，复杂推理、大型任务规划时用它。平常坚决不能使用。"
    },
    "rule": "常规编码优先用低成本路线，复杂推理或交叉评审时用高阶模型。"
  },
  "services": {},
  "telemetry": true,
  "thinking": {
    "effort": "max",
    "enabled": true
  }
}
'''


def _realworld_config_dict() -> dict:
    config = json.loads(
        REAL_CONFIG_JSON.replace("SCHEME_HTTPS//", "https" + "://")
        .replace("SCHEME_HTTP//", "http" + "://"))
    providers = config["providers"]
    assert "Kimi For Coding" in providers
    assert "api_key" not in providers["Kimi For Coding"]
    assert sum(model.get("provider") == "Kimi For Coding"
               for model in config["models"].values()) >= 5
    return config


def _isolated_sdk_config(monkeypatch, tmp_path, config: dict) -> dict:
    import bridge.config as bconfig
    import bridge.kimi_sdk_config as ksc
    data_dir = tmp_path / "bridge-data"
    data_dir.mkdir(parents=True)
    native_path = tmp_path / "native-config.toml"
    native_path.write_text(ksc.dumps_toml(config), encoding="utf-8")
    monkeypatch.setattr(bconfig, "DATA_DIR", data_dir)
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(native_path))
    cfg, _source = ksc.build_sdk_config()
    return cfg


def test_realworld_sdk_config_filters_removed_providers(monkeypatch, tmp_path):
    import bridge.kimi_sdk_config as ksc
    original = _realworld_config_dict()
    original_json = json.dumps(original, ensure_ascii=False, sort_keys=True)
    filtered, _removed = ksc.filter_capabilities(original)
    assert json.dumps(original, ensure_ascii=False, sort_keys=True) == \
        original_json
    assert "Kimi For Coding" in original["providers"]
    assert "Kimi For Coding" not in filtered["providers"]

    cfg = _isolated_sdk_config(monkeypatch, tmp_path, filtered)
    unwalled_base_url = _realworld_config_dict()["providers"]["unwalled"][
        "base_url"]
    assert "Kimi For Coding" not in cfg["providers"]
    assert not [model for model in cfg["models"].values()
                if model.get("provider") == "Kimi For Coding"]
    assert cfg["providers"]["unwalled"]["api_key"]
    assert cfg["providers"]["managed:kimi-code"]["api_key"]
    assert cfg["models"]["unwalled/auto:kimi"]["provider"] == "unwalled"
    assert cfg["providers"]["unwalled"]["base_url"] == unwalled_base_url
    assert tomllib.loads(ksc.dumps_toml(cfg)) == cfg


def test_realworld_sdk_config_loads_with_real_sdk(monkeypatch, tmp_path):
    import bridge.kimi_sdk_config as ksc
    load_config = pytest.importorskip("kimi_cli.config").load_config
    base_url = _realworld_config_dict()["providers"]["unwalled"]["base_url"]

    cfg = _isolated_sdk_config(monkeypatch, tmp_path, _realworld_config_dict())
    path = tmp_path / "config.toml"
    path.write_text(ksc.dumps_toml(cfg), encoding="utf-8")
    loaded = load_config(path)
    assert "Kimi For Coding" not in loaded.providers
    model = loaded.models["unwalled/auto:kimi"]
    assert loaded.providers[model.provider].base_url == base_url

    removed_default = _realworld_config_dict()
    removed_default["default_model"] = "Kimi For Coding/kimi-for-coding"
    cfg = _isolated_sdk_config(monkeypatch, tmp_path, removed_default)
    path.write_text(ksc.dumps_toml(cfg), encoding="utf-8")
    loaded = load_config(path)
    assert "Kimi For Coding" not in loaded.providers
    assert loaded.models["unwalled/auto:kimi"]


def test_realworld_filter_and_build_do_not_mutate_user_config(
        monkeypatch, tmp_path):
    import bridge.kimi_sdk_config as ksc
    original = _realworld_config_dict()
    original_json = json.dumps(original, ensure_ascii=False, sort_keys=True)
    filtered, _removed = ksc.filter_capabilities(original)
    assert json.dumps(original, ensure_ascii=False, sort_keys=True) == \
        original_json
    assert "Kimi For Coding" in original["providers"]
    assert "Kimi For Coding" not in filtered["providers"]

    cfg = _isolated_sdk_config(monkeypatch, tmp_path, original)
    assert json.dumps(original, ensure_ascii=False, sort_keys=True) == \
        original_json
    assert "Kimi For Coding" not in cfg["providers"]


def test_share_config_loads_with_real_sdk_and_preserves_unwalled(
        monkeypatch, tmp_path):
    import bridge.kimi_sdk_config as ksc
    kimi_cli_config = pytest.importorskip("kimi_cli.config")
    load_config = kimi_cli_config.load_config
    original = _invalid_credential_fixture()
    cfg, _source = ksc.build_sdk_config()
    assert all((p.get("api_key") is not None) or p.get("oauth")
               for p in cfg["providers"].values()
               if isinstance(p, dict))
    path = tmp_path / "config.toml"
    path.write_text(ksc.dumps_toml(cfg), encoding="utf-8")
    loaded = load_config(path)
    assert loaded.providers["unwalled"].base_url == "https://u/v1"


async def test_ensure_wraps_config_error_and_resets_pending(
        monkeypatch, tmp_path, anyio_backend):
    handle = ksb._SdkHandle()
    monkeypatch.setattr(ksb, "_KaosPath", lambda path: path)
    monkeypatch.setattr(bridge.kimi_sdk_config, "effective_sdk_model_keys",
                        lambda: [])
    monkeypatch.setattr(bridge.kimi_sdk_config, "default_sdk_model",
                        lambda: "")

    async def resume(*args, **kwargs):
        raise RuntimeError("api_key Field required")

    monkeypatch.setattr(ksb, "_sdk", SimpleNamespace(Session=SimpleNamespace(
        resume=resume)))
    with pytest.raises(ksb.SDKConfigInvalidError) as exc_info:
        await handle.ensure("sid", "/tmp/cwd", "", "manual")
    assert "api_key Field required" in str(exc_info.value)
    assert handle.spawn_pending is False
    assert handle.session is None


async def test_send_registry_prompt_returns_400_on_invalid_config(
        monkeypatch, tmp_path, anyio_backend):
    session_id = "sdk-config-invalid"

    class FailingSession:
        def __init__(self):
            self.session_id = session_id

        async def send(self, **kwargs):
            raise ksb.SDKConfigInvalidError("api_key Field required")

    import bridge.api_sessions as api_sessions
    async def prepared_content(_body):
        return [{"type": "text", "text": "hi"}]

    monkeypatch.setattr(api_sessions, "_prepare_prompt_content",
                        prepared_content)
    async def no_gate(_model: str):
        return None

    monkeypatch.setattr(api_sessions, "_model_gate", no_gate)
    from bridge.toml_compat import tomllib
    monkeypatch.setattr("bridge.driver_router.resolve_driver_id",
                        lambda sid: "kimi_sdk_legacy")
    monkeypatch.setattr(api_sessions.backend, "registry",
                        lambda: SimpleNamespace(
                            get=lambda sid: FailingSession(),
                            sessions={}))
    result = await api_sessions._send_registry_prompt(session_id, {})
    assert result.http_status == 400
    assert result.code == 40001
    assert "模型/凭证配置无效" in result.msg
    assert "api_key Field required" in result.msg

# ---------- SDK 布局（context.jsonl）定位与 adopt_legacy 短路 ----------
# 背景（2026-12-05 桥 SDK 会话 94e4a849 实证）：in-process SDK 自建会话只落
# sessions/<cwd 哈希>/<sid>/context.jsonl（无 agents/main/wire.jsonl）。
# 旧口径 find_sdk_wire 恒 None → turns/history 读不到历史（app 误标"未送达"）、
# adopt_legacy 把已是 SDK 的会话误判旧档反复灌【会话历史迁入】恢复 prompt。

@pytest.fixture
def isolated_kimi_roots(monkeypatch, tmp_path):
    """native 会话根 / native 配置根 / SDK share 全部隔离到临时目录。"""
    import bridge.kimi_sdk_config as ksc
    import bridge.wire_canonical as wc
    native = tmp_path / "kimi-code" / "sessions"
    native.mkdir(parents=True)
    share = tmp_path / "sdk-share"
    share.mkdir()
    monkeypatch.setattr(ksb, "_sdk_sessions_root", lambda: native)
    monkeypatch.setattr(ksc, "native_sessions_root", lambda: native)
    monkeypatch.setattr(ksc, "sdk_share_dir", lambda: share)
    monkeypatch.setattr(wc, "SESSIONS_ROOT", native)
    monkeypatch.setenv("KIMI_NATIVE_SESSIONS_ROOT", str(native))
    monkeypatch.setenv("KIMI_SDK_SHARE_DIR", str(share))
    return tmp_path

def test_find_sdk_wire_hits_sdk_context_layout(isolated_kimi_roots):
    """SDK 布局 sessions/<cwd 哈希>/<sid>/context.jsonl 必须被定位到。"""
    ctx = isolated_kimi_roots / "kimi-code" / "sessions" / (
        "68348572c9685d0f96e13d488dddcb3f") / "sid-a" / "context.jsonl"
    ctx.parent.mkdir(parents=True)
    ctx.write_text(json.dumps({"role": "user", "content": "ping"}) + "\n"
                   + json.dumps({"role": "assistant",
                                 "content": [{"type": "text", "text": "pong"}]})
                   + "\n", encoding="utf-8")
    assert ksb.find_sdk_wire("sid-a") == ctx
    assert ksb.find_sdk_wire("session_sid-a") == ctx   # native 前缀 id 同口径

def test_find_sdk_wire_still_hits_native_layout(isolated_kimi_roots):
    """native 布局（agents/main/wire.jsonl）识别行为不变，且优先于 context。"""
    native_dir = (isolated_kimi_roots / "kimi-code" / "sessions"
                  / "wd_a" / "session_nat1" / "agents" / "main")
    native_dir.mkdir(parents=True)
    wire = native_dir / "wire.jsonl"
    wire.write_text(json.dumps(
        {"type": "user.message",
         "message": [{"type": "text", "text": "hi"}]}) + "\n",
        encoding="utf-8")
    assert ksb.find_sdk_wire("nat1") == wire
    assert ksb.find_sdk_wire("session_nat1") == wire

def test_find_sdk_wire_none_for_unknown_session(isolated_kimi_roots):
    assert ksb.find_sdk_wire("no-such-session") is None
    assert ksb.find_sdk_context("no-such-session") is None

def test_find_sdk_wire_picks_newest_context_candidate(isolated_kimi_roots):
    """多候选（同 id 两处档案）取 mtime 最新。"""
    root = isolated_kimi_roots / "kimi-code" / "sessions"
    old_ctx = root / "wd_old" / "sid-multi" / "context.jsonl"
    new_ctx = root / "wd_new" / "sid-multi" / "context.jsonl"
    for d in (old_ctx.parent, new_ctx.parent):
        d.mkdir(parents=True)
        (d / "context.jsonl").write_text("{}\n", encoding="utf-8")
    import os as _os
    _os.utime(old_ctx, (1000, 1000))
    _os.utime(new_ctx, (2000, 2000))
    assert ksb.find_sdk_wire("sid-multi") == new_ctx

async def test_turns_history_reads_sdk_context_session(isolated_kimi_roots,
                                                       monkeypatch, tmp_path,
                                                       anyio_backend):
    """SDK 会话 read_messages 走 wire 直读路径返回完整历史（不再只剩 1 条）。"""
    ctx = isolated_kimi_roots / "kimi-code" / "sessions" / "wd_x" / (
        "sid-hist") / "context.jsonl"
    ctx.parent.mkdir(parents=True)
    ctx.write_text("\n".join([
        json.dumps({"role": "_usage", "token_count": 100}),
        json.dumps({"role": "user", "content": "第一问"}),
        json.dumps({"role": "assistant",
                    "content": [{"type": "text", "text": "第一答"}]}),
        json.dumps({"role": "user", "content": "第二问"}),
        json.dumps({"role": "assistant",
                    "content": [{"type": "text", "text": "第二答"}]}),
    ]) + "\n", encoding="utf-8")
    monkeypatch.setattr(ksb, "_MSG_DIR", tmp_path / "messages")
    monkeypatch.setattr(ksb.session_meta, "get",
                        lambda sid: {"worktree_state": "", "cwd": ""})
    monkeypatch.setattr(ksb.session_meta, "update", lambda sid, **kw: None)
    sess = ksb.KimiSdkSession("sid-hist")
    sess.hub = FakeHub()
    items, total = await sess.read_messages(10)
    assert total == 4
    assert [i["role"] for i in items] == ["assistant", "user",
                                          "assistant", "user"]
    assert items[0]["content"][0]["text"] == "第二答"
    assert items[-1]["content"][0]["text"] == "第一问"

def test_adopt_legacy_skips_sdk_session(isolated_kimi_roots, monkeypatch,
                                        tmp_path):
    """已是 SDK 会话（有 context.jsonl）→ 不生成恢复 prompt、不动旧档。"""
    ctx = isolated_kimi_roots / "kimi-code" / "sessions" / "wd_a" / (
        "sid-legacy") / "context.jsonl"
    ctx.parent.mkdir(parents=True)
    ctx.write_text(json.dumps({"role": "user", "content": "hi"}) + "\n",
                   encoding="utf-8")
    monkeypatch.setattr(ksb, "_MSG_DIR", tmp_path / "messages")
    (tmp_path / "messages").mkdir(parents=True, exist_ok=True)
    plain = tmp_path / "messages" / "sid-legacy.jsonl"
    plain.write_text(json.dumps({"role": "user", "content": "旧档消息"}) + "\n",
                     encoding="utf-8")
    assert ksb.adopt_legacy("sid-legacy") == ""
    assert plain.exists() and not (
        tmp_path / "messages" / "sid-legacy.legacy.jsonl").exists()

def test_adopt_legacy_still_carries_acp_archive(isolated_kimi_roots,
                                                monkeypatch, tmp_path):
    """旧档 ACP 会话（两处皆无转录）判定不变：仍迁出并返回恢复前言。"""
    monkeypatch.setattr(ksb, "_MSG_DIR", tmp_path / "messages")
    (tmp_path / "messages").mkdir(parents=True, exist_ok=True)
    (tmp_path / "messages" / "sid-acp.jsonl").write_text(
        json.dumps({"role": "user", "content": "旧消息"}) + "\n",
        encoding="utf-8")
    carry = ksb.adopt_legacy("sid-acp")
    assert carry.startswith(ksb.LEGACY_CARRY_HEAD)
    assert "旧消息" in carry
    assert (tmp_path / "messages" / "sid-acp.legacy.jsonl").is_file()

# ---------- turn 超时保护（2026-12-05 8 小时僵死实证） ----------

def test_turn_timeout_env_defaults_and_override(monkeypatch):
    monkeypatch.delenv("KIMI_SDK_TURN_TIMEOUT_S", raising=False)
    assert ksb.turn_timeout_s() == 600.0
    monkeypatch.setenv("KIMI_SDK_TURN_TIMEOUT_S", "42")
    assert ksb.turn_timeout_s() == 42.0
    monkeypatch.setenv("KIMI_SDK_TURN_TIMEOUT_S", "0")
    assert ksb.turn_timeout_s() == 0.0        # <=0 关闭看门狗
    monkeypatch.setenv("KIMI_SDK_TURN_TIMEOUT_S", "abc")
    assert ksb.turn_timeout_s() == 600.0      # 坏值回落默认


class SlowHandle(FakeHandle):
    """run() 挂死（模拟 8 小时僵死 prompt），cancel 时置取消标志。"""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.cancelled = False

    def run(self, content):
        self.runs += 1
        handle = self

        async def gen():
            await asyncio.sleep(30)
            yield FakeWireMsg("TurnEnd")
        return gen()

    def cancel(self):
        self.cancelled = True
        if self.session is not None:
            self.session.cancelled = True

    async def ensure(self, session_id, cwd, model, permission_mode):
        self.ensure_calls.append((session_id, cwd, model, permission_mode))
        if self.session is None:
            self.session = FakeSdkSession(self.with_steer)
            self.session.id = session_id


async def test_turn_timeout_resets_busy_and_drains_queue(monkeypatch, tmp_path,
                                                         anyio_backend):
    """超时 → 标 failed + 复位 busy + 队列继续（不堵后续消息）+ 广播超时事件。"""
    monkeypatch.setenv("KIMI_SDK_TURN_TIMEOUT_S", "0.05")
    handle = SlowHandle()
    sess = make_session(handle, monkeypatch, tmp_path,
                        dispatch_id="disp-test")
    status = await sess.send([{"type": "text", "text": "恢复 prompt"}],
                             "", False, "manual")
    assert status == "running"
    await _drain(sess, timeout=3.0)
    assert sess.busy is False and sess.active is None and sess._task is None
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert "failed" in states
    assert handle.cancelled is True           # SDK 运行已被取消
    # 超时后新消息立即可跑（旧口径下 busy 恒 True → 只入队不执行）
    handle.wire_script = [FakeWireMsg("TurnBegin"), TextPartMsg("ok"),
                          FakeWireMsg("TurnEnd")]
    assert await sess.send([{"type": "text", "text": "下一条"}],
                           "", False, "manual") == "running"
    await _drain(sess, timeout=3.0)
    assert sess.busy is False
    assert handle.runs == 2


async def test_turn_timeout_does_not_flush_queue_immediately(monkeypatch,
                                                             tmp_path,
                                                             anyio_backend):
    """超时轮不吞队列：pending 消息留在队列，等下一次发送/调度续跑。"""
    monkeypatch.setenv("KIMI_SDK_TURN_TIMEOUT_S", "0.05")
    handle = SlowHandle()
    sess = make_session(handle, monkeypatch, tmp_path,
                        dispatch_id="disp-test")
    await sess.send([{"type": "text", "text": "恢复 prompt"}], "", False,
                    "manual")
    assert await sess.send([{"type": "text", "text": "排队消息"}], "", False,
                           "manual") == "queued"
    await _drain(sess, timeout=3.0)
    assert [q["content"][0]["text"] for q in sess.queue] == ["排队消息"]
    assert sess.busy is False                 # busy 已复位，队列不堵
    assert handle.runs == 1                   # 超时轮未被续跑


async def test_turn_completes_before_timeout_is_untouched(monkeypatch, tmp_path,
                                                          anyio_backend):
    """未超时的正常轮：无 failed、无 cancel（既有行为不变）。"""
    monkeypatch.setenv("KIMI_SDK_TURN_TIMEOUT_S", "30")
    handle = FakeHandle(wire_script=[FakeWireMsg("TurnBegin"),
                                     TextPartMsg("pong"),
                                     FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)
    await sess.send([{"type": "text", "text": "ping"}], "", False, "manual")
    await _drain(sess, timeout=3.0)
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert states == ["running", "completed"]
    assert getattr(handle, "cancelled", False) is False


# ---------- 看门狗分流（2026-12-08 owner 裁定：只砍账本工人，普通对话不限） ----------

def test_user_turn_timeout_env_defaults_and_override(monkeypatch):
    monkeypatch.delenv("KIMI_SDK_USER_TURN_TIMEOUT_S", raising=False)
    assert ksb.user_turn_timeout_s() == 0.0       # 默认关闭=不设限
    monkeypatch.setenv("KIMI_SDK_USER_TURN_TIMEOUT_S", "42")
    assert ksb.user_turn_timeout_s() == 42.0
    monkeypatch.setenv("KIMI_SDK_USER_TURN_TIMEOUT_S", "0")
    assert ksb.user_turn_timeout_s() == 0.0       # <=0 关闭
    monkeypatch.setenv("KIMI_SDK_USER_TURN_TIMEOUT_S", "abc")
    assert ksb.user_turn_timeout_s() == 0.0       # 坏值回落默认（与工人档不同）


def test_turn_timeout_for_routes_by_dispatch_id(monkeypatch):
    """有 dispatch_id=工人时限（600 默认）；空=用户时限（0 默认）。"""
    monkeypatch.delenv("KIMI_SDK_TURN_TIMEOUT_S", raising=False)
    monkeypatch.delenv("KIMI_SDK_USER_TURN_TIMEOUT_S", raising=False)
    assert ksb.turn_timeout_for("disp-1") == 600.0
    assert ksb.turn_timeout_for("") == 0.0
    assert ksb.turn_timeout_for("   ") == 0.0     # 空白视作普通对话
    monkeypatch.setenv("KIMI_SDK_USER_TURN_TIMEOUT_S", "90")
    assert ksb.turn_timeout_for("") == 90.0       # 管理员可给普通对话加限


class SlowCompletingHandle(FakeHandle):
    """0.3s 后才吐脚本的慢速 handle（比工人看门狗 0.05s 长，但必然完成）。"""

    def run(self, content):
        self.runs += 1
        script = list(self.wire_script)

        async def gen():
            await asyncio.sleep(0.3)
            for msg in script:
                yield msg
        return gen()


async def test_user_session_not_timed_out_by_worker_watchdog(
        monkeypatch, tmp_path, anyio_backend):
    """普通对话（dispatch_id 空）：工人看门狗（0.05s）不生效，慢轮照跑完。

    2026-12-08 实证场景：owner 手开对话跑整树重建/全量 pytest，单轮超 600s
    被误杀（审计 6ff5c4a9×2、2559b361×1）——owner 裁定普通对话不设限。
    """
    monkeypatch.setenv("KIMI_SDK_TURN_TIMEOUT_S", "0.05")
    monkeypatch.delenv("KIMI_SDK_USER_TURN_TIMEOUT_S", raising=False)
    handle = SlowCompletingHandle(
        wire_script=[FakeWireMsg("TurnBegin"), TextPartMsg("pong"),
                     FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)   # dispatch_id 默认空
    await sess.send([{"type": "text", "text": "重活 prompt"}], "",
                    False, "manual")
    await _drain(sess, timeout=3.0)
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert states == ["running", "completed"]     # 正常跑完，无 failed
    assert getattr(handle, "cancelled", False) is False   # 未被看门狗砍
    assert sess.busy is False


async def test_worker_session_still_timed_out_after_split(
        monkeypatch, tmp_path, anyio_backend):
    """对照组：同样慢轮，dispatch_id 非空（账本工人）→ 照样被 600s 档砍。

    防回归：分流只豁免普通对话，工人看门狗（12-05 LEGACY_CARRY 僵死 8h
    事故的产物）必须继续生效。
    """
    monkeypatch.setenv("KIMI_SDK_TURN_TIMEOUT_S", "0.05")
    handle = SlowCompletingHandle(
        wire_script=[FakeWireMsg("TurnBegin"), TextPartMsg("pong"),
                     FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path,
                        dispatch_id="disp-test")
    await sess.send([{"type": "text", "text": "工人长轮"}], "", False,
                    "manual")
    await _drain(sess, timeout=3.0)
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert "failed" in states                     # 工人照旧被砍
    assert handle.session.cancelled is True       # cancel 委托到 SDK 会话
    errs = [op["turn"].get("error", "") for op in sess.hub.ops
            if op.get("op") == "turn.upsert" and op["turn"]["state"] == "failed"]
    assert "KIMI_SDK_TURN_TIMEOUT_S" in errs[0]   # 工人档提示正确的 env 名
    assert sess.busy is False                     # busy 复位，队列继续


# ---------- 失败可观测 + SDK 状态自愈（会话 9557653c 实证，v1.7.9） ----------

class FailingHandle(FakeHandle):
    """run() 首轮即抛 RuntimeError（模拟 provider/SDK 层异常）。"""

    def __init__(self, exc=None):
        super().__init__()
        self.exc = exc or RuntimeError("boom")

    def run(self, content):
        self.runs += 1
        raise self.exc

    def session_unavailable(self):
        return False


class _SessionStateError(RuntimeError):
    """名字即 SessionStateError（_is_sdk_state_error 按类名判定）。"""


_SessionStateError.__name__ = "SessionStateError"


class RetryHandle(FakeHandle):
    """run() 第一次抛 SessionStateError("Session is already running")，
    第二次正常吐脚本（自愈重建后重试成功）。"""

    def __init__(self, wire_script=None, **kw):
        super().__init__(wire_script, **kw)
        self.raise_first = True
        self.recoveries = 0

    def run(self, content):
        self.runs += 1
        script = list(self.wire_script)
        if self.raise_first and self.runs == 1:
            raise _SessionStateError("Session is already running")

        async def gen():
            for msg in script:
                yield msg
        return gen()

    def session_unavailable(self):
        return False

    async def close(self):
        self.recoveries += 1
        self.raise_first = False
        await super().close()


async def test_turn_failure_writes_audit_and_resets_busy(monkeypatch, tmp_path,
                                                          anyio_backend):
    """run 抛 RuntimeError → audit 出现 kimi_turn_failed + busy 复位 + 队列不残留。"""
    from bridge import audit as audit_mod
    audit_file = tmp_path / "audit.jsonl"
    monkeypatch.setattr(audit_mod, "AUDIT_FILE", audit_file)
    handle = FailingHandle()
    sess = make_session(handle, monkeypatch, tmp_path)
    status = await sess.send([{"type": "text", "text": "hi"}], "", False,
                             "manual")
    assert status == "running"
    await _drain(sess)
    assert sess.busy is False and sess._task is None
    assert sess.queue == []                            # 队列不残留
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert "failed" in states
    events = []
    if audit_file.exists():
        events = [json.loads(l) for l in
                  audit_file.read_text(encoding="utf-8").splitlines()]
    failed = [e for e in events if e.get("event") == "kimi_turn_failed"]
    assert failed, "应落 kimi_turn_failed 审计事件"
    assert failed[0]["endpoint"] == "kimi_sdk_backend"
    assert "boom" in failed[0]["summary"]
    assert failed[0]["error_type"] == "RuntimeError"


async def test_session_state_error_self_heals_and_retries(monkeypatch,
                                                           tmp_path,
                                                           anyio_backend):
    """run 第一次抛 SessionStateError → 关闭重建重试一次成功，busy 回 False。"""
    handle = RetryHandle(wire_script=[
        FakeWireMsg("TurnBegin"), TextPartMsg("ok"), FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)
    status = await sess.send([{"type": "text", "text": "hi"}], "", False,
                             "manual")
    assert status == "running"
    await _drain(sess)
    assert sess.busy is False and sess._task is None
    assert handle.recoveries == 1                      # 关闭重建一次
    assert handle.runs == 2                            # 重试一次
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert "failed" not in states                      # 自愈成功，无 failed
    assert states == ["running", "completed"]


async def test_send_busy_with_done_task_starts_new_turn(monkeypatch, tmp_path,
                                                         anyio_backend):
    """busy=True 但 _task 已 done → 直接起新轮，不入队（状态失同步自愈）。"""
    handle = FakeHandle(wire_script=[
        FakeWireMsg("TurnBegin"), TextPartMsg("x"), FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)
    sess.busy = True
    sess._task = asyncio.ensure_future(asyncio.sleep(0))  # 已 done 的任务
    await sess._task
    assert sess._task.done() is True
    status = await sess.send([{"type": "text", "text": "new"}], "", False,
                             "manual")
    assert status == "running"                          # 直接跑，非 queued
    assert sess.queue == []
    await _drain(sess)
    assert sess.busy is False
    assert handle.runs == 1


async def test_normal_turn_still_emits_turn_end_audit(monkeypatch, tmp_path,
                                                       anyio_backend):
    """防回归：正常轮次仍调用 turn_end_audit（收尾审计不因失败可观测改动丢失）。"""
    import bridge.turn_end_audit as tea
    calls: list[str] = []

    async def _fake_audit(session_id, turn_id="", attempt_id="",
                          turn_text=None):
        calls.append(session_id)
        return {}

    monkeypatch.setattr(tea, "audit_turn_end", _fake_audit)
    handle = FakeHandle(wire_script=[FakeWireMsg("TurnBegin"),
                                     TextPartMsg("pong"), FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)
    await sess.send([{"type": "text", "text": "ping"}], "", False, "manual")
    await _drain(sess)
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert states == ["running", "completed"]
    assert sess.session_id in calls


# ---------- LLM 重试/失败 + 子代理结构化 op（A4/A5，v1.7.9） ----------

def FakeWireData(name: str, **fields):
    """带普通字段的假 wire 消息：model_dump() 返回 {type, **fields}。

    FakeWireMsg 的构造器只收纳 callable attrs，普通字段（agent_id/
    next_attempt/context_tokens 等）不会进实例——本工厂补齐该形态，
    与真实 pydantic wire 模型（model_dump 含全部字段）对齐。"""

    def model_dump(self):
        def _norm(v):
            # 对齐真实 pydantic 递归序列化：嵌套 wire 消息对象展开为 dict
            if hasattr(v, "model_dump") and callable(v.model_dump):
                return v.model_dump()
            if isinstance(v, dict):
                return {k: _norm(x) for k, x in v.items()}
            if isinstance(v, (list, tuple)):
                return [_norm(x) for x in v]
            return v
        return {"type": name,
                **{k: _norm(v) for k, v in fields.items()}}

    cls = type(name, (), {"model_dump": model_dump})
    return cls()


def _subagent_msg(agent_id="agent_1", subagent_type="research",
                  inner=None, parent_tool_call_id="tc_parent"):
    """按真实 wire 形状（kimi_cli/wire/types.py SubagentEvent）构造：
    parent_tool_call_id / agent_id / subagent_type / event（嵌套 Event）。"""
    return FakeWireData("SubagentEvent", agent_id=agent_id,
                        subagent_type=subagent_type,
                        parent_tool_call_id=parent_tool_call_id,
                        event=inner if inner is not None else
                        FakeWireData("TextPart", text="sub hi"))


def _status_update_msg(context_usage=12.5, context_tokens=131072,
                       max_context_tokens=1048576):
    """按真实 wire 形状（kimi_cli/wire/types.py StatusUpdate）构造。"""
    return FakeWireData("StatusUpdate", context_usage=context_usage,
                        context_tokens=context_tokens,
                        max_context_tokens=max_context_tokens,
                        token_usage={"input_other": 100, "output": 20,
                                     "input_cache_read": 5})


def _step_retry_msg(next_attempt=2, max_attempts=3, error_type="RateLimitError",
                    status_code=429, wait_s=1.5):
    """按真实 wire 形状（kimi_cli/wire/types.py StepRetry）构造。"""
    return FakeWireData("StepRetry", n=1, next_attempt=next_attempt,
                        max_attempts=max_attempts, wait_s=wait_s,
                        error_type=error_type, status_code=status_code)


async def test_step_retry_emits_llm_retry_op(monkeypatch, tmp_path,
                                              anyio_backend):
    """StepRetry wire → llm.retry op（attempt/max/reason/status_code）。"""
    handle = FakeHandle(wire_script=[
        FakeWireMsg("TurnBegin"),
        _step_retry_msg(),
        TextPartMsg("ok after retry"),
        FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)
    status = await sess.send([{"type": "text", "text": "hi"}], "", False,
                             "manual")
    assert status == "running"
    await _drain(sess)
    retries = [op for op in sess.hub.ops if op.get("op") == "llm.retry"]
    assert len(retries) == 1
    op = retries[0]
    assert op["attempt"] == 2 and op["max"] == 3
    assert op["reason"] == "RateLimitError" and op["status_code"] == 429
    assert op["wait_s"] == 1.5
    # 重试后轮次正常完成，不产生 llm.failed
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert states == ["running", "completed"]
    assert not [op for op in sess.hub.ops if op.get("op") == "llm.failed"]


async def test_turn_failure_emits_llm_failed_op(monkeypatch, tmp_path,
                                                anyio_backend):
    """终态 LLM 异常（无 StepRetry）→ llm.failed op + failed turn（A4 兜底）。"""
    from bridge import audit as audit_mod
    audit_file = tmp_path / "audit.jsonl"
    monkeypatch.setattr(audit_mod, "AUDIT_FILE", audit_file)
    handle = FailingHandle(exc=RuntimeError("429 rate limit exceeded"))
    sess = make_session(handle, monkeypatch, tmp_path)
    status = await sess.send([{"type": "text", "text": "hi"}], "", False,
                             "manual")
    assert status == "running"
    await _drain(sess)
    failed = [op for op in sess.hub.ops if op.get("op") == "llm.failed"]
    assert len(failed) == 1
    assert failed[0]["reason"] == "RuntimeError"
    assert "429" in failed[0]["error"]
    assert sess.busy is False                     # busy 一致性（A3）


async def test_subagent_events_emit_structured_ops(monkeypatch, tmp_path,
                                                    anyio_backend):
    """SubagentEvent → subagent.started/event/finished 结构化 op（带 id/状态）。

    子代理 token 窗口：嵌套 StatusUpdate 的 context_usage/context_tokens/
    max_context_tokens/token_usage 随 op 带出（wire 可见数据源）。"""
    handle = FakeHandle(wire_script=[
        FakeWireMsg("TurnBegin"),
        _subagent_msg(inner=FakeWireData("TextPart", text="sub begin")),
        _subagent_msg(inner=_status_update_msg()),
        _subagent_msg(agent_id="agent_2", subagent_type="review",
                      inner=FakeWireData("TextPart", text="r1")),
        FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)
    status = await sess.send([{"type": "text", "text": "hi"}], "", False,
                             "manual")
    assert status == "running"
    await _drain(sess)
    ops = [op for op in sess.hub.ops if str(op.get("op", "")).startswith(
        "subagent.")]
    kinds = [op["op"] for op in ops]
    assert "subagent.started" in kinds
    assert "subagent.event" in kinds
    assert "subagent.finished" in kinds          # turn 收尾统一补发
    started = [op for op in ops if op["op"] == "subagent.started"]
    ids = {op["agent_id"] for op in ops}
    assert ids == {"agent_1", "agent_2"}          # 两个子代理都可见
    assert all(op["subagent_type"] for op in started)
    # token 窗口：StatusUpdate 嵌套事件带 usage 快照
    usage_ops = [op for op in ops if op.get("usage", {}).get(
        "max_context_tokens") == 1048576]
    assert usage_ops, "子代理 StatusUpdate 的窗口用量应随 op 带出"
    # 兼容：原样 subagent 转发仍在
    assert any(op.get("op") == "subagent" for op in sess.hub.ops)
    states = [op["turn"]["state"] for op in sess.hub.ops
              if op.get("op") == "turn.upsert"]
    assert states == ["running", "completed"]


async def test_subagent_finished_on_nested_turn_end(monkeypatch, tmp_path,
                                                     anyio_backend):
    """嵌套子代理 TurnEnd → 即时 subagent.finished（不等 turn 收尾）。"""
    handle = FakeHandle(wire_script=[
        FakeWireMsg("TurnBegin"),
        _subagent_msg(inner=FakeWireData("TextPart", text="go")),
        _subagent_msg(agent_id="agent_9", subagent_type="worker",
                      inner=FakeWireData("TurnEnd")),
        FakeWireMsg("TurnEnd")])
    sess = make_session(handle, monkeypatch, tmp_path)
    await sess.send([{"type": "text", "text": "hi"}], "", False, "manual")
    await _drain(sess)
    finished = [op for op in sess.hub.ops
                if op.get("op") == "subagent.finished"]
    assert any(op["agent_id"] == "agent_9" for op in finished)
