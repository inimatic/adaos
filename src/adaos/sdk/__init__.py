"""AdaOS SDK public facade."""

from __future__ import annotations

from importlib import import_module

__all__ = [
    "ai",
    "applications",
    "automation",
    "builder",
    "chat",
    "control_plane",
    "conversation",
    "continuations",
    "context",
    "data",
    "deployment",
    "distributed",
    "developer",
    "execution",
    "manage",
    "maintenance",
    "memory",
    "notifications",
    "research",
    "resources",
    "status",
    "subnet_nodes",
    "subscriptions",
    "system",
    "web",
    "workflow",
    "validate_self",
]


def __getattr__(name: str):
    if name in (
        "ai",
        "applications",
        "automation",
        "builder",
        "chat",
        "control_plane",
        "conversation",
        "continuations",
        "context",
        "data",
        "deployment",
        "distributed",
        "developer",
        "execution",
        "manage",
        "maintenance",
        "memory",
        "notifications",
        "research",
        "resources",
        "status",
        "subnet_nodes",
        "subscriptions",
        "system",
        "web",
        "workflow",
    ):
        return import_module(f"{__name__}.{name}")
    if name == "validate_self":
        from .core.validation.skill import validate_self

        return validate_self
    raise AttributeError(name)
