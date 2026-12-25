"""The scripted agent behind the demo and the tests.

It is a real subprocess that edits real files, so timeouts, memory caps and group kills are exercised for real.
What it does at each call is written down in a scenario: a txtar archive whose first member is
``scenario.json`` and whose other members are file trees.
"""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

import doneness
from doneness import txtar
from doneness.adapters.base import AgentInvocation, AgentRequest, AgentResult
from doneness.errors import UsageError

SCHEMA = "doneness.scenario/v1"


class Scenario:
    def __init__(self, path: Path, archive: txtar.Archive, data: dict[str, Any]):
        self.path = path
        self.archive = archive
        self.name: str = data["name"]
        self.task: str = data["task"]
        self.test_cmd: str = data.get("test_cmd", "")
        self.agents: dict[str, dict[str, Any]] = data["agents"]
        self.defaults: dict[str, str] = data.get("defaults", {})
        self.config: dict[str, Any] = data.get("config", {})
        self.demo: dict[str, Any] = data.get("demo", {})

    @classmethod
    def load(cls, path: str | Path) -> Scenario:
        try:
            archive = txtar.load(path)
            first = archive.first()
            if first is None or first[0] != "scenario.json":
                raise UsageError(f"{path}: the first member must be scenario.json")
            data = json.loads(first[1])
            if data["schema"] != SCHEMA:
                raise UsageError(f"{path}: unknown schema {data['schema']!r}")
            return cls(Path(path), archive, data)
        except OSError as exc:
            raise UsageError(f"cannot read {path}: {exc.strerror}") from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise UsageError(f"{path} is not a valid scenario ({type(exc).__name__}: {exc})") from exc

    def overlay(self) -> dict[str, Any]:
        """The scenario's settings as a config overlay: above ``doneness.toml``, below the command line."""
        overlay: dict[str, Any] = copy.deepcopy(self.config)
        if self.test_cmd:
            overlay.setdefault("check", {}).setdefault("test_cmd", self.test_cmd)
        for role in ("author", "reviewer"):
            if role in self.defaults:
                overlay.setdefault("run", {}).setdefault(role, self.defaults[role])
        return overlay


class MockAdapter:
    model = ""

    def __init__(self, name: str, scenario: Scenario, agent: str):
        if agent not in scenario.agents:
            known = ", ".join(f"mock:{key}" for key in scenario.agents)
            raise UsageError(f"scenario {scenario.name} has no agent {agent!r} (it has {known})")
        self.name = name
        self.family: str = scenario.agents[agent]["family"]
        self._scenario = scenario
        self._agent = agent

    def available(self) -> tuple[bool, str]:
        return True, "built in"

    def build(self, request: AgentRequest) -> AgentInvocation:
        run_dir = request.step_dir.parent.parent
        argv = [sys.executable, "-m", "doneness.adapters.mock_agent"]
        argv += ["--scenario", str(self._scenario.path.resolve()), "--agent", self._agent, "--role", request.role]
        argv += ["--workspace", str(request.workspace), "--state", str(run_dir / "mock_state.json")]
        # The agent runs in the workspace, where this package need not be importable.
        package_parent = str(Path(doneness.__file__).resolve().parent.parent)
        python_path = os.pathsep.join(filter(None, (package_parent, os.environ.get("PYTHONPATH"))))
        return AgentInvocation(argv, request.prompt.encode("utf-8"), request.workspace, {"PYTHONPATH": python_path})

    def parse(self, request: AgentRequest, exit_code: int | None, stdout: str, stderr: str) -> AgentResult:
        final = stdout.strip()
        return AgentResult(exit_code == 0 and bool(final), final)
