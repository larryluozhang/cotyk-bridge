from __future__ import annotations

from typing import Type

from .base import ProviderDriver


DRIVERS: dict[str, Type[ProviderDriver]] = {}


def register_driver(driver_class: Type[ProviderDriver]) -> Type[ProviderDriver]:
    driver_id = getattr(driver_class, "driver_id", "")
    if not driver_id:
        raise ValueError("driver_id must not be empty")
    existing = DRIVERS.get(driver_id)
    if existing is not None and existing is not driver_class:
        raise ValueError(f"driver already registered: {driver_id}")
    DRIVERS[driver_id] = driver_class
    return driver_class


def get_driver_class(driver_id: str) -> Type[ProviderDriver]:
    return DRIVERS[driver_id]


def known_driver_ids() -> set[str]:
    return set(DRIVERS)
