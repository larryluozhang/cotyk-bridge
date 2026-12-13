"""无主热修转正（E2-B4，task 8ed5a493）：codex 会话 updated_at 活性真源。

2026-12-07 allocator-hang 根因：codex 分支的 get_session 不返回 updated_at，
调度器 _session_activity_at 只剩 worktree files mtime 兜底，读多写少任务被
attempt_silent 误杀。

转正两条线上热修：
1. _find_rollout_path 认 $CODEX_HOME/sessions（146 只设 CODEX_HOME，真数据
   全在存储盘；此前只认 ~/.codex/sessions 找错目录）；
2. get_session 的 codex 分支返回 updated_at = rollout 档 mtime（activity
   真源，不是 JSON 内时间戳字段；找不到档 → None）。
"""
from __future__ import annotations

import os
import time

import pytest

from bridge import codex_backend


class TestFindRolloutPath:
    def _touch_rollout(self, base, thread_id, *, mtime=None):
        d = base / "2026" / "12" / "13"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"rollout-2026-12-13T10-00-00-{thread_id}.jsonl"
        p.write_text("{}\n")
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def test_honours_codex_home_sessions(self, tmp_path, monkeypatch):
        """146 场景：只设 CODEX_HOME，sessions 在其下。"""
        monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        expected = self._touch_rollout(tmp_path / "sessions", "abc123")

        assert codex_backend._find_rollout_path("abc123") == expected

    def test_explicit_sessions_dir_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
        explicit = tmp_path / "explicit"
        expected = self._touch_rollout(explicit, "def456")
        monkeypatch.setenv("CODEX_SESSIONS_DIR", str(explicit))

        assert codex_backend._find_rollout_path("def456") == expected

    def test_missing_thread_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        (tmp_path / "sessions").mkdir()

        assert codex_backend._find_rollout_path("nope") is None

    def test_newest_rollout_wins(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        base = tmp_path / "sessions"
        now = time.time()
        self._touch_rollout(base, "same", mtime=now - 3600)
        newest = self._touch_rollout(base / "newer", "same", mtime=now)

        assert codex_backend._find_rollout_path("same") == newest


class TestGetSessionUpdatedAt:
    def test_updated_at_is_rollout_mtime(self, tmp_path, monkeypatch):
        import asyncio
        from datetime import datetime, timezone

        from bridge import api_sessions

        monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        d = tmp_path / "sessions" / "2026" / "12" / "13"
        d.mkdir(parents=True)
        p = d / "rollout-x-sess42.jsonl"
        p.write_text("{}\n")
        mtime = time.time() - 120
        os.utime(p, (mtime, mtime))

        class _B:
            BACKEND = "codex"

            @staticmethod
            def is_codex():
                return True

            @staticmethod
            def is_kimi():
                return False

            @staticmethod
            async def session_usage(_sid):
                return 10, 1000

        class _Reg:
            @staticmethod
            def busy(_sid):
                return False

        monkeypatch.setattr(api_sessions, "backend", _B)
        monkeypatch.setattr(api_sessions, "_registry", lambda: _Reg())
        monkeypatch.setattr(api_sessions, "_last_run_fields", lambda meta: {})
        monkeypatch.setattr(api_sessions, "_session_meta", lambda sid: {}, raising=False)

        resp = asyncio.run(api_sessions.get_session("sess42"))
        data = resp["data"] if "data" in resp else resp
        assert data["updated_at"] is not None
        got = datetime.fromisoformat(data["updated_at"]).timestamp()
        assert abs(got - mtime) < 2

    def test_missing_rollout_yields_null(self, tmp_path, monkeypatch):
        import asyncio

        from bridge import api_sessions

        monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        (tmp_path / "sessions").mkdir()

        class _B:
            BACKEND = "codex"

            @staticmethod
            def is_codex():
                return True

            @staticmethod
            def is_kimi():
                return False

            @staticmethod
            async def session_usage(_sid):
                return 0, 1000

        class _Reg:
            @staticmethod
            def busy(_sid):
                return False

        monkeypatch.setattr(api_sessions, "backend", _B)
        monkeypatch.setattr(api_sessions, "_registry", lambda: _Reg())
        monkeypatch.setattr(api_sessions, "_last_run_fields", lambda meta: {})
        monkeypatch.setattr(api_sessions, "_session_meta", lambda sid: {}, raising=False)

        resp = asyncio.run(api_sessions.get_session("ghost"))
        data = resp["data"] if "data" in resp else resp
        assert data["updated_at"] is None
