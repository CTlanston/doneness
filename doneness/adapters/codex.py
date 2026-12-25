"""Codex CLI, in non-interactive mode."""

from __future__ import annotations

from typing import Any

from doneness import util
from doneness.adapters.base import AUTHOR, AgentInvocation, AgentRequest, AgentResult, probe_binary


class CodexAdapter:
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
        argv += ["--cd", str(request.workspace)]
        argv += ["--output-last-message", str(request.step_dir / "final.md")]
        if self.model:
            argv += ["--model", self.model]
        argv.append("-")  # read the prompt from stdin
        return AgentInvocation(argv, request.prompt.encode("utf-8"), request.workspace)

    def parse(self, request: AgentRequest, exit_code: int | None, stdout: str, stderr: str) -> AgentResult:
        written = (util.read_bytes(request.step_dir / "final.md") or b"").decode("utf-8", "replace")
        final = (written.strip() or stdout).strip()
        return AgentResult(exit_code == 0 and bool(final), final)
