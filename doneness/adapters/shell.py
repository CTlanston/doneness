"""Any other agent, described by a command template in the config."""

from __future__ import annotations

import re
import shlex
import shutil
import sys
from typing import Any

from doneness import util
from doneness.adapters.base import REVIEWER, AgentInvocation, AgentRequest, AgentResult

_PLACEHOLDER = re.compile(r"\{(prompt_file|workspace|final_file|role|round|model|python)\}")


class ShellAdapter:
    def __init__(self, name: str, settings: dict[str, Any], model: str = ""):
        self.name = name
        self.family: str = settings["family"]
        self.model: str = model or settings["model"]
        self._settings = settings

    def available(self) -> tuple[bool, str]:
        """Only the first word can be checked, and only when it is a plain command."""
        try:
            first = shlex.split(self._settings["cmd"])[0]
        except (ValueError, IndexError):
            return False, ""
        if _PLACEHOLDER.search(first) or not re.fullmatch(r"[\w./+-]+", first):
            return True, "shell command"
        found = shutil.which(first, path=util.base_env()["PATH"]) is not None
        return found, "shell command" if found else ""

    def build(self, request: AgentRequest) -> AgentInvocation:
        settings = self._settings
        template = settings["cmd"]
        if request.role == REVIEWER and settings["reviewer_cmd"]:
            template = settings["reviewer_cmd"]
        values = {
            "prompt_file": str(request.step_dir / "prompt.md"),
            "workspace": str(request.workspace),
            "final_file": str(request.step_dir / "final.md"),
            "role": request.role,
            "round": str(request.round),
            "model": self.model,
            "python": sys.executable,
        }
        command = _PLACEHOLDER.sub(lambda match: shlex.quote(values[match.group(1)]), template)
        stdin = request.prompt.encode("utf-8") if settings["stdin"] else None
        return AgentInvocation(["/bin/sh", "-c", command], stdin, request.workspace)

    def parse(self, request: AgentRequest, exit_code: int | None, stdout: str, stderr: str) -> AgentResult:
        final = stdout
        if self._settings["final"] == "file":
            final = (util.read_bytes(request.step_dir / "final.md") or b"").decode("utf-8", "replace")
        final = final.strip()
        return AgentResult(exit_code == 0 and bool(final), final)
