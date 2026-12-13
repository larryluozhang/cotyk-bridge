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
    # E2-B1：该后端是否支持 CLI 配置读写（/api/v1/cli-config）
    cli_config: bool = False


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

    # ---------- CLI 配置面（E2-B1） ----------
    # 具体落盘格式由各 provider 决定，路由层只认这两个方法。

    def config_path(self):
        """该后端 CLI 配置文件路径；不支持时返回 None。"""
        return None

    def config_supported(self) -> bool:
        """是否支持配置读写。原生无配置文件的后端返回 False。"""
        return False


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
