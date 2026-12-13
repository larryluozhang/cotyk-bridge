"""Codex provider backed by the existing codex_backend session machinery."""
from __future__ import annotations

from .. import codex_backend
from .base import Provider, ProviderCapabilities, register


class CodexProvider(Provider):
    name = "codex"
    capabilities = ProviderCapabilities(
        external_cwd=True,
        native_worktree=False,
        git_metadata_write="dangerFullAccess",
        steering=False,
        fork=True,
        undo=True,
        session_resume_requires_validation=False,
        additional_workspace_roots=False,
        cli_config=True,
    )

    def config_path(self):
        """codex CLI 配置：~/.codex/config.toml（测试可注入 cli_config.CODEX_CONFIG_PATH）。"""
        from .. import cli_config
        return cli_config.CODEX_CONFIG_PATH

    def config_supported(self) -> bool:
        return True

    def __init__(self) -> None:
        self._session: codex_backend.CodexSession | None = None
        self._session_id = ""
        self._cwd = ""
        self._model = ""
        self._permission_mode = "manual"

    async def spawn(
        self, session_id: str, cwd: str, model: str, permission_mode: str
    ) -> None:
        """Attach a Codex session and resume its app-server thread."""
        self._session_id = session_id
        self._cwd = cwd
        self._model = model
        self._permission_mode = permission_mode
        self._session = codex_backend.registry.get(session_id)
        policy = codex_backend.APPROVAL_POLICY.get(permission_mode, "on-request")
        await codex_backend.rpc.start()
        await codex_backend.rpc.call("thread/resume", {
            "threadId": session_id,
            "cwd": cwd,
            "approvalPolicy": policy,
            "sandboxPolicy": {"type": "dangerFullAccess"},
        })
        # create_session() marks newly created threads this way too. Recording the
        # policy here prevents _start_turn from immediately resuming the thread again.
        self._session._resumed = True
        self._session._thread_policy = policy

    async def send(self, content: str) -> str:
        """Start a turn using the model and permissions captured by spawn()."""
        if self._session is None:
            raise RuntimeError("Codex provider has not been spawned")
        if isinstance(content, str):
            blocks = [{"type": "text", "text": content}]
        else:
            blocks = content
        async with self._session._lock:
            await self._session._start_turn(
                blocks, self._model, self._permission_mode
            )
        return "running"

    async def stop(self) -> None:
        """Interrupt the active turn, retaining the Codex app-server process."""
        if self._session is not None and self._session.busy:
            await self._session.interrupt()


register(CodexProvider)
