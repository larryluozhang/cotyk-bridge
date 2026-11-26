"""wire 预热 + 磁盘持久化 + 指标测试（2026-11-26 冷启动首载 12s→<1s 验收）。

模拟冷启动：清空内存缓存/预热状态 → warmup_recent → 断言最近 N 个会话
进解析缓存、老会话不在（首次打开走懒加载，行为与历史一致）。
持久化用例模拟桥重启：清内存缓存但保留落盘 → 四元组命中水合免冷扫。

纯 stdlib 风格（pytest 兼容）：python3 -m pytest tests/test_wire_warmup.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import wire_canonical as wc  # noqa: E402
from bridge import wire_warmup as ww  # noqa: E402


def _user_line(text: str, pid: str, time_ms: int = 1) -> dict:
    return {"type": "agent.message.appended", "time": time_ms,
            "message": {"message": {
                "role": "user", "content": [{"type": "text", "text": text}]},
                "meta": {"promptId": pid, "source": "input"}}}


def _make_wire(root: Path, wd: str, sid: str, texts: list[str],
               mtime: float | None = None) -> Path:
    d = root / wd / sid / "agents" / "main"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "wire.jsonl"
    with open(p, "w", encoding="utf-8") as f:
        for i, t in enumerate(texts):
            f.write(json.dumps(_user_line(t, f"{sid}-{i}", i + 1),
                               ensure_ascii=False) + "\n")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离环境：临时 sessions 根 + 临时落盘目录 + 清缓存/指标。"""
    root = tmp_path / "sessions"
    root.mkdir()
    persist = tmp_path / "persist"
    monkeypatch.setattr(ww, "SESSIONS_ROOT", root)
    monkeypatch.delenv("BRIDGE_WIRE_PERSIST", raising=False)
    ww.set_persist_dir(persist)
    wc._PARSE_CACHE.clear()
    wc._METRICS.update(hits=0, misses=0, persist_hits=0)
    ww.reset_state()
    yield root, persist
    ww.set_persist_dir(None)
    wc._PARSE_CACHE.clear()
    wc._METRICS.update(hits=0, misses=0, persist_hits=0)
    ww.reset_state()


# ---------- 预热：最近 N 就绪、老会话懒加载不受影响 ----------

def test_warmup_prewarms_recent_n(env):
    root, _ = env
    # 造 6 个会话：mtime 从旧到新
    wires = []
    for i in range(6):
        wires.append(_make_wire(root, "wd_a_111111111111",
                                f"session_00000000-0000-0000-0000-00000000000{i}",
                                [f"会话{i}的问题"], mtime=1000.0 + i))
    r = ww.warmup_recent(limit=3)
    assert r["warmed"] == 3
    # 最近 3 个（mtime 最大的 3 个）进缓存
    for i in (3, 4, 5):
        assert str(wires[i]) in wc._PARSE_CACHE
    # 老的 3 个不在（懒加载不受影响：首次打开才解析）
    for i in (0, 1, 2):
        assert str(wires[i]) not in wc._PARSE_CACHE
    # 老会话首次打开仍正确解析（懒加载语义不变）
    recs = wc.parse_native_wire_cached(wires[0])
    assert [x["content"][0]["text"] for x in recs] == ["会话0的问题"]
    assert str(wires[0]) in wc._PARSE_CACHE


def test_warmup_content_correct(env):
    """预热的解析结果与全量解析一致（预热不是瞎填）。"""
    root, _ = env
    w = _make_wire(root, "wd_a_111111111111",
                   "session_11111111-1111-1111-1111-111111111111",
                   ["第一问", "第二问"], mtime=2000.0)
    ww.warmup_recent(limit=5)
    cached = wc.parse_native_wire_cached(w)  # 命中预热缓存
    assert cached == wc.parse_native_wire(w)
    assert len(cached) == 2


def test_warmup_recent_picks_by_mtime(env):
    """倒序依据是 wire mtime，不是目录名。"""
    root, _ = env
    old = _make_wire(root, "wd_z_111111111111",
                     "session_00000000-0000-0000-0000-00000000000a",
                     ["老"], mtime=1000.0)
    new = _make_wire(root, "wd_a_111111111111",
                     "session_00000000-0000-0000-0000-00000000000b",
                     ["新"], mtime=9000.0)
    assert ww._scan_recent_wires(1) == [new]
    assert old not in ww._scan_recent_wires(1)


def test_warmup_skips_broken_dirs(env):
    root, _ = env
    # 残骸目录：无 wire.jsonl → 跳过不报错
    (root / "wd_x_111111111111" / "session_broken" / "agents").mkdir(parents=True)
    _make_wire(root, "wd_x_111111111111",
               "session_00000000-0000-0000-0000-00000000000c", ["好"], mtime=5000.0)
    r = ww.warmup_recent(limit=10)
    assert r["warmed"] == 1


def test_warmup_disabled_when_n_zero(env, monkeypatch):
    monkeypatch.setenv("BRIDGE_WIRE_WARMUP_N", "0")
    assert ww.start_background() is None
    assert ww._n() == 0


def test_warmup_n_from_env(env, monkeypatch):
    monkeypatch.setenv("BRIDGE_WIRE_WARMUP_N", "7")
    assert ww._n() == 7
    monkeypatch.setenv("BRIDGE_WIRE_WARMUP_N", "bogus")
    assert ww._n() == ww._DEFAULT_N  # 非法值回落默认


# ---------- 磁盘持久化：模拟桥重启免冷扫 ----------

def test_persist_hit_after_restart(env):
    """模拟重启：清内存缓存（保留落盘）→ 四元组命中水合，结果一致。"""
    root, persist = env
    w = _make_wire(root, "wd_a_111111111111",
                   "session_22222222-2222-2222-2222-222222222222",
                   ["重启前的会话"], mtime=3000.0)
    # 冷扫落盘
    r1 = wc.parse_native_wire_cached(w)
    assert len(list(persist.glob("*.json"))) == 1  # 已落盘
    # 模拟桥重启：内存清空
    wc._PARSE_CACHE.clear()
    before = wc.stats()["persist_hits"]
    r2 = wc.parse_native_wire_cached(w)
    assert wc.stats()["persist_hits"] == before + 1  # 磁盘命中
    assert r2 == r1  # 水合结果与冷扫一致
    # 水合后增量续扫仍正常（追加一条，等价全量）
    with open(w, "a", encoding="utf-8") as f:
        f.write(json.dumps(_user_line("重启后追加", "appended-1", 99),
                           ensure_ascii=False) + "\n")
    r3 = wc.parse_native_wire_cached(w)
    assert r3 == wc.parse_native_wire(w)
    assert r3[-1]["content"][0]["text"] == "重启后追加"


def test_persist_invalidated_on_wire_change(env):
    """wire 文件变化（size/mtime 变）→ 持久化作废走冷扫。"""
    root, persist = env
    w = _make_wire(root, "wd_a_111111111111",
                   "session_33333333-3333-3333-3333-333333333333",
                   ["旧内容"], mtime=4000.0)
    wc.parse_native_wire_cached(w)
    wc._PARSE_CACHE.clear()
    # 改写 wire（mtime 变）→ 四元组不符 → 冷扫重解析
    w.write_text(json.dumps(_user_line("全新内容", "new-1", 5),
                            ensure_ascii=False) + "\n", encoding="utf-8")
    before = wc.stats()["persist_hits"]
    r = wc.parse_native_wire_cached(w)
    assert wc.stats()["persist_hits"] == before  # 未命中
    assert r[0]["content"][0]["text"] == "全新内容"


def test_persist_disabled_by_env(env, monkeypatch):
    root, _ = env
    monkeypatch.setenv("BRIDGE_WIRE_PERSIST", "0")
    w = _make_wire(root, "wd_a_111111111111",
                   "session_44444444-4444-4444-4444-444444444444",
                   ["不落盘"], mtime=6000.0)
    wc.parse_native_wire_cached(w)
    assert not list((root.parent / "persist").glob("*.json"))


def test_persist_corrupt_file_falls_back(env):
    """落盘文件损坏 → 回落冷扫不报错。"""
    root, persist = env
    w = _make_wire(root, "wd_a_111111111111",
                   "session_55555555-5555-5555-5555-555555555555",
                   ["损坏测试"], mtime=7000.0)
    wc.parse_native_wire_cached(w)
    wc._PARSE_CACHE.clear()
    for f in persist.glob("*.json"):
        f.write_text("{bad json", encoding="utf-8")
    r = wc.parse_native_wire_cached(w)  # 不抛错，冷扫成功
    assert r[0]["content"][0]["text"] == "损坏测试"


# ---------- 指标：hits/misses/hit_ratio/预热状态 ----------

def test_metrics_hit_ratio(env):
    root, _ = env
    w = _make_wire(root, "wd_a_111111111111",
                   "session_66666666-6666-6666-6666-666666666666",
                   ["指标"], mtime=8000.0)
    assert wc.stats() == {"hits": 0, "misses": 0, "persist_hits": 0,
                          "sessions": 0}
    wc.parse_native_wire_cached(w)   # miss（冷扫）
    wc.parse_native_wire_cached(w)   # hit（未变零 I/O）
    wc.parse_native_wire_cached(w)   # hit
    s = wc.stats()
    assert s["misses"] == 1 and s["hits"] == 2 and s["sessions"] == 1
    st = ww.stats()
    assert st["wire_cache"]["hit_ratio"] == round(2 / 3, 4)
    assert st["wire_cache"]["persist_enabled"] is True


def test_warmup_state_and_log(env, caplog):
    root, _ = env
    _make_wire(root, "wd_a_111111111111",
               "session_77777777-7777-7777-7777-777777777777",
               ["日志"], mtime=9000.0)
    import logging
    with caplog.at_level(logging.WARNING, logger="uvicorn"):
        ww.warmup_recent(limit=1)
    st = ww.warmup_state()
    assert st["done"] is True and st["warmed"] == 1
    assert any("wire warmup" in r.message and "预热 1 个会话" in r.message
               for r in caplog.records)


def test_start_background_thread(env):
    """后台线程预热：start_background 起线程，wait_done 等收尾。"""
    root, _ = env
    for i in range(3):
        _make_wire(root, "wd_a_111111111111",
                   f"session_88888888-8888-8888-8888-88888888888{i}",
                   [f"后台{i}"], mtime=10000.0 + i)
    t = ww.start_background(limit=2)
    assert isinstance(t, threading.Thread)
    assert ww.wait_done(30)
    # 幂等：已完成的线程不复用（is_alive False），可再次起
    st = ww.warmup_state()
    assert st["warmed"] == 2
