"""native wire 解析缓存预热 + 磁盘持久化 + 观测指标（冷启动首载 12s → <1s）。

背景（2026-11-25 实测）：9102 桥 /messages 走 wire_canonical.parse_native_wire_cached
有内存增量缓存，热路径 0.01s；但桥重启后缓存清空，首载仍全量冷扫
（~/.kimi-code/sessions/wd_* 下数百个 session_*，主控会话 103MB wire 实测 12s）。
本模块三件配套：

1. 启动预热：桥 startup 后台线程（不占启动主路径）按主线 wire mtime 倒序
   预扫最近 N 个（BRIDGE_WIRE_WARMUP_N 或 config.json wire_warmup_n，
   默认 50）native 会话进解析缓存；老会话不受影响，首次打开仍走懒加载
   全量解析（行为与历史一致）。
2. 磁盘持久化（BRIDGE_WIRE_PERSIST=0 可关）：冷扫完成后把 assembler
   完整状态（records 原料 out + 挂起卡队列 + offset/fp）落盘桥 data 目录
   （bridge_meta 语义：<CLAUDE_BRIDGE_DIR>/data/wire_parse_cache/）。
   桥重启后 (path,size,mtime_ns,头指纹) 四元组校验命中即水合免冷扫——
   12s 降为毫秒级。落盘 out（而非去重后 records）是关键：水合后续扫
   的 tool.result 回填/去重状态与全量解析严格等价。校验任一不符即丢弃
   重扫，与内存缓存同严格度。
3. 指标：预热完成打日志（会话数/磁盘命中/耗时）；wire_canonical.stats()
   计数 hits/misses/persist_hits，经本模块 stats() 汇总供 /healthz 的
   cache_hit_ratio 观察。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path

from . import wire_canonical as _wc

log = logging.getLogger("uvicorn")

# 搜索根：测试 monkeypatch 此变量指向临时目录（对齐 kimi_native_listing 约定）
SESSIONS_ROOT = Path.home() / ".kimi-code" / "sessions"

_DEFAULT_N = 50
# 落盘格式版本：out/pending 结构变更时 bump，旧文件自动作废重扫
_PERSIST_VERSION = 2  # v2: user 记录剥离 <hook_result> 并过滤纯系统注入块
# 单条落盘序列化上限（与内存护栏 wire_canonical._RECORDS_MAX 同源）
_PERSIST_MAX_RECORDS = 200_000

_persist_dir: Path | None = None   # None → 每次读默认（测试可 monkeypatch）
_persist_disabled = False
_persist_seq = 0                   # 临时文件后缀，防并发写同路径
_persist_lock = threading.Lock()

_warm_lock = threading.Lock()
_warm_thread: threading.Thread | None = None
# 预热指标（快照供 healthz/日志）
_state = {"done": False, "warmed": 0, "persist_hits": 0, "elapsed_s": 0.0,
          "last_run": 0.0}


# ---------- 配置 ----------

def _root() -> Path:
    return SESSIONS_ROOT


def _n() -> int:
    """预热会话数：环境变量 > config.json wire_warmup_n > 默认 50。"""
    v = os.environ.get("BRIDGE_WIRE_WARMUP_N", "").strip()
    if v:
        try:
            return max(0, int(v))
        except ValueError:
            pass
    try:
        from . import runtime_config
        n = int(runtime_config.get_masked().get("wire_warmup_n") or 0)
        if n > 0:
            return n
    except Exception:
        pass
    return _DEFAULT_N


def _persist_dir_path() -> Path | None:
    """落盘目录：默认 <CLAUDE_BRIDGE_DIR>/data/wire_parse_cache。"""
    if _persist_disabled:
        return None
    v = os.environ.get("BRIDGE_WIRE_PERSIST", "").strip().lower()
    if v in ("0", "false", "no", "off"):
        return None
    d = _persist_dir
    if d is None:
        from .config import DATA_DIR
        d = DATA_DIR / "wire_parse_cache"
    return d


def set_persist_dir(path: Path | None, *, disabled: bool = False) -> None:
    """测试/运维用：改落盘目录或整体关闭持久化。"""
    global _persist_dir, _persist_disabled
    _persist_dir = path
    _persist_disabled = disabled


# ---------- 指标 ----------

def stats() -> dict:
    """缓存观测快照：hit_ratio 供 /healthz 暴露；预热状态一并带上。"""
    s = _wc.stats()
    total = s["hits"] + s["misses"]
    with _warm_lock:
        warm = dict(_state)
    return {
        "wire_cache": {
            "hits": s["hits"],
            "misses": s["misses"],
            "hit_ratio": round(s["hits"] / total, 4) if total else None,
            "sessions_cached": s["sessions"],
            "persist_hits": s["persist_hits"],
            "persist_enabled": _persist_dir_path() is not None,
        },
        "warmup": warm,
    }


def warmup_state() -> dict:
    with _warm_lock:
        return dict(_state)


# ---------- 预热 ----------

def _scan_recent_wires(limit: int) -> list[Path]:
    """扫 ~/.kimi-code 会话目录，按主线 wire mtime 倒序取前 limit 个。

    只 stat 不读内容（目录数百级，开销毫秒级）；wire 缺失/残骸目录跳过。
    """
    root = _root()
    try:
        wd_dirs = [d for d in root.iterdir()
                   if d.is_dir() and d.name.startswith("wd_")]
    except OSError:
        return []
    wires: list[tuple[float, Path]] = []
    for wd in wd_dirs:
        try:
            sess_dirs = [d for d in wd.iterdir()
                         if d.is_dir() and (d.name.startswith("session_")
                                            or d.name.startswith("ses_"))]
        except OSError:
            continue
        for sd in sess_dirs:
            wire = sd / "agents" / "main" / "wire.jsonl"
            try:
                if wire.is_file():
                    wires.append((wire.stat().st_mtime, wire))
            except OSError:
                continue
    wires.sort(key=lambda x: x[0], reverse=True)
    return [w for _, w in wires[:limit]]


def warmup_recent(limit: int | None = None) -> dict:
    """同步预热最近 N 个会话的解析缓存（供 startup 线程/测试直接调用）。

    返回 {warmed, persist_hits, elapsed_s}；幂等：已在内存缓存的会话
    经 stat+指纹校验零 I/O 命中，重复调用近乎免费。
    """
    n = _n() if limit is None else limit
    t0 = time.monotonic()
    warmed = persist_hits = 0
    if n > 0:
        for wire in _scan_recent_wires(n):
            try:
                before = _wc.stats()["persist_hits"]
                _wc.parse_native_wire_cached(wire)
                warmed += 1
                if _wc.stats()["persist_hits"] > before:
                    persist_hits += 1
            except Exception as e:  # 单会话失败不拖垮整轮预热
                log.warning("wire warmup: %s 预热失败：%s", wire, e)
    elapsed = time.monotonic() - t0
    with _warm_lock:
        _state.update(done=True, warmed=warmed, persist_hits=persist_hits,
                      elapsed_s=round(elapsed, 3), last_run=time.time())
    log.warning("wire warmup: 预热 %d 个会话（磁盘缓存命中 %d），耗时 %.2fs",
                warmed, persist_hits, elapsed)
    return {"warmed": warmed, "persist_hits": persist_hits,
            "elapsed_s": elapsed}


def start_background(limit: int | None = None) -> threading.Thread | None:
    """桥 startup 调用：后台线程低优先级预热，不占启动主路径。

    已在跑则复用不重复起；BRIDGE_WIRE_WARMUP_N=0 可整体关停。
    """
    global _warm_thread
    n = _n() if limit is None else limit
    if n <= 0:
        log.warning("wire warmup: 已禁用（n=0）")
        return None
    with _warm_lock:
        if _warm_thread is not None and _warm_thread.is_alive():
            return _warm_thread
        t = threading.Thread(target=warmup_recent, args=(n,),
                             name="wire-warmup", daemon=True)
        _warm_thread = t
        t.start()
        return t


def wait_done(timeout: float = 300.0) -> bool:
    """等待预热线程结束（测试/停机用）；无线程时立即 True。"""
    with _warm_lock:
        t = _warm_thread
    if t is None:
        return True
    t.join(timeout)
    return not t.is_alive()


# ---------- 磁盘持久化（bridge_meta 语义：桥 data 目录下） ----------

def _persist_file(wire_path: Path) -> Path | None:
    d = _persist_dir_path()
    if d is None:
        return None
    h = hashlib.sha256(str(wire_path).encode("utf-8")).hexdigest()[:24]
    return d / f"{h}.json"


def try_load_persisted(wire_path: Path, st) -> dict | None:
    """校验 (path,size,mtime_ns,头指纹) 四元组；命中返回水合原料。

    落盘内容为 assembler 完整状态（out=records 原料、pending=挂起卡队列），
    保证水合后续扫与全量解析严格等价。任一不符（文件缺失/坏 JSON/版本
    漂移/结构不合法）返回 None，调用方走全量冷扫。
    """
    pf = _persist_file(wire_path)
    if pf is None or not pf.is_file():
        return None
    try:
        d = json.loads(pf.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(d, dict) or d.get("v") != _PERSIST_VERSION:
        return None
    if (d.get("path") != str(wire_path)
            or d.get("size") != st.st_size
            or d.get("mtime_ns") != st.st_mtime_ns):
        return None
    # 头指纹最后比：防同 path+size+mtime 的覆写（极端但内存版同款防线）
    try:
        fp = bytes.fromhex(d.get("fp") or "")
    except ValueError:
        return None
    if fp != _wc._fingerprint(wire_path):
        return None
    out = d.get("out")
    pending = d.get("pending")
    if not isinstance(out, list) or len(out) > _PERSIST_MAX_RECORDS:
        return None
    if not isinstance(pending, list):
        return None
    return {"out": out, "pending": [str(c) for c in pending],
            "offset": int(d.get("offset") or st.st_size),
            "lineno": int(d.get("lineno") or 0), "fp": fp}


def save_persisted(entry: dict) -> None:
    """冷扫完成后落盘 assembler 状态（原子写：tmp + replace）。

    失败只记日志不影响主链。保存时机在 _full_parse_entry 之后（挂起卡
    已 finalize、records 已去重），out/pending 即当前权威解析状态。
    """
    pf = _persist_file(Path(entry["path"]))
    if pf is None:
        return
    asm = entry["asm"]
    if len(asm.out) > _PERSIST_MAX_RECORDS:
        return  # 超护栏不落盘（水合价值低、文件过大）
    try:
        pf.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "v": _PERSIST_VERSION,
            "path": entry["path"],
            "size": entry["size"],
            "mtime_ns": entry["mtime_ns"],
            "fp": entry["fp"].hex(),
            "offset": entry["offset"],
            "lineno": entry["lineno"],
            "out": asm.out,
            "pending": asm.pending_card_ids,
        }
        global _persist_seq
        with _persist_lock:
            _persist_seq += 1
            tmp = pf.with_suffix(f".{os.getpid()}.{_persist_seq}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(pf)
    except (OSError, TypeError, ValueError) as e:
        log.warning("wire persist: %s 落盘失败：%s", entry["path"], e)


def reset_state() -> None:
    """测试用：清预热指标与线程句柄（不动解析缓存本身）。"""
    global _warm_thread
    with _warm_lock:
        _warm_thread = None
        _state.update(done=False, warmed=0, persist_hits=0,
                      elapsed_s=0.0, last_run=0.0)
