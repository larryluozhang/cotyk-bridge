"""Claude provider backed by the existing ClaudeSession implementation."""
from __future__ import annotations

from ..claude_proc import ClaudeSession
from ..ws import hub
from .base import Provider, ProviderCapabilities, register


class ClaudeProvider(Provider):
    name = "claude"
    capabilities = ProviderCapabilities(
        external_cwd=True,
        native_worktree=True,
        git_metadata_write="stdio_control",
        steering=True,
        fork=False,
        undo=True,
        session_resume_requires_validation=False,
        additional_workspace_roots=False,
        cli_config=True,
    )

    def config_path(self):
        """claude CLI 配置：~/.claude/settings.json（全局唯一一份）。"""
        from ..config import CLAUDE_SETTINGS
        from pathlib import Path
        return Path(CLAUDE_SETTINGS)

    def config_supported(self) -> bool:
        return True

    def __init__(self):
        self.session: ClaudeSession | None = None
        self.model = ""
        self.permission_mode = "manual"

    async def spawn(self, session_id, cwd, model, permission_mode) -> None:
        if self.session is None:
            self.session = ClaudeSession(session_id, hub)
        self.model = model
        self.permission_mode = permission_mode
        await self.session.ensure_proc(model=model, permission_mode=permission_mode)

    async def send(self, content) -> str:
        assert self.session is not None
        return await self.session.send(content, self.model, False, self.permission_mode)

    async def stop(self) -> None:
        if self.session is not None:
            await self.session.stop()


register(ClaudeProvider)
