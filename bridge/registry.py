"""SessionRegistry：session_id → ClaudeSession 长驻进程映射（惰性创建，闲置回收）。"""
from __future__ import annotations

import asyncio
import time

from .claude_proc import ClaudeSession
from .ws import hub

IDLE_TTL = 30 * 60  # 闲置 30min 回收


class Registry:
    def __init__(self):
        self.sessions: dict[str, ClaudeSession] = {}
        self._reaper: asyncio.Task | None = None

    def get(self, session_id: str) -> ClaudeSession:
        s = self.sessions.get(session_id)
        if not s:
            s = ClaudeSession(session_id, hub)
            self.sessions[session_id] = s
        return s

    def busy(self, session_id: str) -> bool:
        s = self.sessions.get(session_id)
        return bool(s and s.busy)

    def start_reaper(self) -> None:
        if not self._reaper:
            self._reaper = asyncio.create_task(self._reap_loop())

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            now = time.time()
            for sid, s in list(self.sessions.items()):
                if not s.busy and now - s.last_touch > IDLE_TTL:
                    await s.stop()
                    del self.sessions[sid]


registry = Registry()
hub.sessions = registry.sessions  # WS reset 快照读取用
