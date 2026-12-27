from __future__ import annotations

import abc
from dataclasses import dataclass, field

from ..extensions import ExtensionSpec


@dataclass
class TurnResult:
    ok: bool = True
    data: dict = field(default_factory=dict)
    http_status: int = 200
    code: int = 0
    msg: str = "ok"


class ProviderDriver(abc.ABC):
    driver_id: str
    provider_name: str

    @abc.abstractmethod
    def capabilities(self, session_id: str) -> dict: ...

    @abc.abstractmethod
    async def send_prompt(self, session_id: str, body: dict) -> TurnResult: ...

    @abc.abstractmethod
    async def steer(self, session_id: str, body: dict) -> TurnResult: ...

    @abc.abstractmethod
    async def cancel(self, session_id: str) -> TurnResult: ...

    @abc.abstractmethod
    async def compact(self, session_id: str, op: dict, emit) -> object: ...

    @abc.abstractmethod
    async def undo(self, session_id: str, body: dict) -> TurnResult: ...

    @abc.abstractmethod
    async def fork(self, session_id: str, body: dict) -> TurnResult: ...

    async def read_messages(self, session_id: str, body: dict) -> TurnResult:
        return TurnResult(ok=False, code=40500, msg="not implemented")

    async def read_turns(self, session_id: str, params: dict) -> TurnResult:
        return TurnResult(ok=False, code=40500, msg="not implemented")

    async def read_subagent_turns(self, session_id: str, agent_id: str,
                                  params: dict) -> TurnResult:
        return TurnResult(ok=False, code=40500, msg="not implemented")

    async def list_interactions(self, session_id: str, status: str) -> list[dict]:
        return []

    async def respond_interaction(
        self, session_id: str, interaction_id: str, body: dict
    ) -> TurnResult:
        return TurnResult(ok=False, code=40500, msg="not implemented")

    async def list_models(self, session_id: str | None = None) -> list[dict]:
        return []

    def extensions(self, session_id: str) -> dict[str, ExtensionSpec]:
        return {}

    async def execute_extension(
        self, session_id: str, name: str, params: dict
    ) -> dict:
        raise LookupError(name)
