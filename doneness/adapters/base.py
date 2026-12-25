"""What an agent adapter is.

An adapter builds a command line and reads its output. It never starts the agent: the run loop does that through
the supervisor, so every agent gets the same guardrails. Vendor knowledge lives in the defaults of the config
(argument lists), so a changed flag is a config edit and not a code change.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from doneness import util

AUTHOR = "author"
REVIEWER = "reviewer"


@dataclass(frozen=True)
class AgentRequest:
    role: str  # AUTHOR | REVIEWER
    prompt: str
    workspace: Path
    round: int
    step_dir: Path  # holds prompt.md, stdout.log, stderr.log and final.md


@dataclass(frozen=True)
class AgentInvocation:
    argv: list[str]
    stdin: bytes | None
    cwd: Path
    env_extra: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentResult:
    ok: bool
    final_message: str
    meta: dict[str, Any] = field(default_factory=dict)  # session id, turns, cost: whatever the CLI reported


class Adapter(Protocol):
    name: str  # as the user wrote it, e.g. "claude" or "mock:a"
    family: str  # the vendor; independence of a review is judged by it
    model: str  # "" is the CLI's own default

    def available(self) -> tuple[bool, str]:
        """Whether the binary is there, and what it says its version is."""

    def build(self, request: AgentRequest) -> AgentInvocation:
        """The command line for one step. No side effects."""

    def parse(self, request: AgentRequest, exit_code: int | None, stdout: str, stderr: str) -> AgentResult:
        """Read the outcome of a finished step."""


def probe_binary(command: str) -> tuple[bool, str]:
    """Look a command up on the child's PATH and ask for its version."""
    env = util.base_env()
    path = shutil.which(command, path=env["PATH"])
    if path is None:
        return False, ""
    try:
        done = subprocess.run(
            [path, "--version"], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return True, "version unknown"
    lines = (done.stdout or done.stderr).decode("utf-8", "replace").strip().splitlines()
    return True, util.one_line(lines[0], 80) if lines else "version unknown"
