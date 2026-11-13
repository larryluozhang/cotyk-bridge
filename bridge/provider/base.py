"""Provider interface and registry, independent of bridge implementations."""

import abc
from dataclasses import dataclass


@dataclass
class ProviderCapabilities:
    external_cwd: bool
    native_worktree: bool
    git_metadata_write: str
    steering: bool
    fork: bool
    undo: bool
    session_resume_requires_validation: bool
    additional_workspace_roots: bool


class Provider(abc.ABC):
    name: str
    capabilities: ProviderCapabilities

    @abc.abstractmethod
    async def spawn(self, session_id, cwd, model, permission_mode) -> None:
        """Start a provider session."""

    @abc.abstractmethod
    async def send(self, content) -> str:
        """Send content to the provider session."""

    @abc.abstractmethod
    async def stop(self) -> None:
        """Stop the provider session."""


_REGISTRY = {}


def register(provider_cls):
    """Register a provider class; also usable as a class decorator."""
    _REGISTRY[provider_cls.name] = provider_cls
    return provider_cls


def get(name):
    """Return the provider class registered under name."""
    return _REGISTRY[name]


def all() -> dict:
    """Return a copy of the provider registry."""
    return dict(_REGISTRY)
