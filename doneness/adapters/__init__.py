"""Agent adapters, looked up by the spec a user writes: ``claude``, ``codex:MODEL``, ``mock:a``, ``my-agent``."""

from __future__ import annotations

from collections.abc import Callable

from doneness.adapters.base import Adapter
from doneness.adapters.claude import ClaudeAdapter
from doneness.adapters.codex import CodexAdapter
from doneness.adapters.mock import MockAdapter, Scenario
from doneness.adapters.shell import ShellAdapter
from doneness.config import Config
from doneness.errors import UsageError

_TYPES: dict[str, Callable[..., Adapter]] = {"claude": ClaudeAdapter, "codex": CodexAdapter, "shell": ShellAdapter}


def resolve(spec: str, cfg: Config, scenario: Scenario | None = None) -> Adapter:
    """Turn a spec into an adapter. What follows the colon is a model, or for ``mock`` an agent id."""
    name, _, variant = spec.partition(":")
    if name == "mock":
        if scenario is None:
            raise UsageError("the mock adapter needs --scenario FILE")
        return MockAdapter(spec, scenario, variant)
    if name not in cfg.adapters:
        known = ", ".join([*cfg.adapters, "mock:<id>"])
        raise UsageError(f"unknown adapter: {spec} (known: {known})")
    settings = cfg.adapters[name]
    adapter = _TYPES[settings["type"]]
    return adapter(spec, settings, variant)
