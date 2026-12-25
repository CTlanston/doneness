"""Claude Code, in headless mode."""

from __future__ import annotations

import json
from typing import Any

from doneness.adapters.base import AUTHOR, AgentInvocation, AgentRequest, AgentResult, probe_binary

_META = ("session_id", "num_turns", "total_cost_usd", "duration_ms")
_FALLBACK_CHARS = 4000


class ClaudeAdapter:
    def __init__(self, name: str, settings: dict[str, Any], model: str = ""):
        self.name = name
        self.family: str = settings["family"]
        self.model: str = model or settings["model"]
        self._settings = settings

    def available(self) -> tuple[bool, str]:
        return probe_binary(self._settings["cmd"])

    def build(self, request: AgentRequest) -> AgentInvocation:
        settings = self._settings
        role_args = settings["author_args" if request.role == AUTHOR else "reviewer_args"]
        argv = [settings["cmd"], *settings["base_args"], *role_args]
        if self.model:
            argv += ["--model", self.model]
        return AgentInvocation(argv, request.prompt.encode("utf-8"), request.workspace)

    def parse(self, request: AgentRequest, exit_code: int | None, stdout: str, stderr: str) -> AgentResult:
        result = _result_event(stdout)
        if result is None:
            return AgentResult(exit_code == 0, stdout[-_FALLBACK_CHARS:].strip())
        # Not "subtype": a run that ended in an API error still reports subtype "success", with is_error true.
        ok = exit_code == 0 and not result.get("is_error")
        meta = {key: result[key] for key in _META if key in result}
        return AgentResult(ok, str(result.get("result") or "").strip(), meta)


def _result_event(stdout: str) -> dict[str, Any] | None:
    """The last ``"type": "result"`` line of the event stream, or the whole output if it is that one object."""
    for line in [*reversed(stdout.splitlines()), stdout]:
        if line.lstrip().startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "result":
                return event
    return None
