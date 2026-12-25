"""``doneness demo``: a scripted story in a temporary project.

Only the agents are scripted. The gate, the loop, the supervisor and the receipts are the ones that run on real
work, so the demo doubles as a self-test of the installation.
"""

from __future__ import annotations

import contextlib
import importlib.resources
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from doneness import config, gitio, loop, proc, receipt, slots, txtar, util, verify
from doneness.adapters.base import AUTHOR, AgentRequest
from doneness.adapters.mock import MockAdapter, Scenario
from doneness.errors import UsageError
from doneness.gates import Claim

STORIES = ("fake", "loop", "swap", "guard")
_BUG = "the demo did not behave as scripted — this is a bug"
_TIMES = {1: "once", 2: "twice", 3: "three times"}


def data_dir() -> Path:
    """Where the shipped scenarios and the benchmark corpus are."""
    return Path(str(importlib.resources.files("doneness") / "data"))


# --------------------------------------------------------------------------------------------------------------
# A project to play in (also used by the benchmark)


def commit_all(root: Path) -> None:
    """Make ``root`` a git repository with one commit, whatever the user's git configuration says."""
    env = gitio.git_env() | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    settings = {
        "user.name": "doneness-demo",
        "user.email": "demo@example.invalid",
        "commit.gpgsign": "false",
        "init.defaultBranch": "main",
    }
    options = [option for key, value in settings.items() for option in ("-c", f"{key}={value}")]
    for step in (("init", "-q"), ("add", "-A"), ("commit", "-q", "--allow-empty", "-m", "initial")):
        command = ["git", *options, *step]
        done = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            raise UsageError(f"git {step[0]} failed in {root}: {done.stderr.strip()}")


def require_git() -> None:
    if shutil.which("git") is None:
        raise UsageError("git is not on PATH; install it (for example `apt install git` or `brew install git`)")


@contextlib.contextmanager
def private_environment(home: Path) -> Iterator[None]:
    """Neither the machine's run slots nor the user's git configuration take part in what happens inside."""
    changes = {
        "DONENESS_HOME": str(home),
        "DONENESS_RUN_ID": None,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    before = {name: os.environ.get(name) for name in changes}

    def apply(values: dict[str, str | None]) -> None:
        for name, value in values.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    apply(changes)
    try:
        yield
    finally:
        apply(before)


# --------------------------------------------------------------------------------------------------------------
# Playing a story


@dataclass
class _Stage:
    """One story in its project."""

    name: str
    scenario: Scenario
    root: Path
    out: TextIO
    style: receipt.Style
    paced: bool
    actual: dict[str, Any] = field(default_factory=dict)

    def say(self, line: str = "") -> None:
        print(line, file=self.out, flush=True)

    def pause(self, seconds: float) -> None:
        if self.paced:
            time.sleep(seconds)


def _headline(stage: _Stage) -> None:
    demo = stage.scenario.demo
    agents = "scripted agent · no API key" if demo["mode"] == "check" else "scripted agents"
    left = f'doneness demo · "{stage.name}" — {demo["title"]}'
    stage.say(f"{stage.style(f'{left:<66}', '1')} offline · {agents}")


def _agent_turn(stage: _Stage) -> str:
    """One step of the scripted agent, under the same supervisor as a real one. Returns its final message."""
    folder = util.state_dir(stage.root) / "demo" / "steps" / "01-author"
    folder.mkdir(parents=True)
    adapter = MockAdapter("mock:a", stage.scenario, "a")
    request = AgentRequest(AUTHOR, stage.scenario.task, stage.root, 1, folder)
    invocation = adapter.build(request)
    result = proc.run_supervised(
        invocation.argv,
        cwd=stage.root,
        env={**util.base_env(), **invocation.env_extra},
        stdin_bytes=invocation.stdin,
        limits=proc.Limits(wall_s=30, idle_s=10, poll_s=0.1),
        stdout_path=folder / "stdout.log",
        stderr_path=folder / "stderr.log",
    )
    output = result.stdout_tail.decode("utf-8", "replace")
    return adapter.parse(request, result.exit_code, output, "").final_message


def _play_check(stage: _Stage) -> None:
    """An agent works and says that it is done; then the gate; then one experiment again, live."""
    say, root = stage.say, stage.root
    say()
    say(f"  workspace   {root}   (a small git repo with 3 passing tests)")
    say(f"  task        {stage.scenario.task}")
    say()
    stage.pause(0.6)
    message = _agent_turn(stage)
    head = gitio.head(root)
    assert head is not None
    say(f"▶ agent works …  {util.plural(len(gitio.changes(root, head)), 'file')} changed")
    say(f'  agent says  "{message}"')
    say()
    stage.pause(0.9)

    say("▶ doneness check")
    cfg = config.load(root, None, [stage.scenario.overlay()])
    with slots.workspace_lock(root):
        check, document, _ = receipt.issue(
            root, cfg, verify.Options(claim=Claim(message, "agent")), in_git=True,
            directory=root / util.STATE_DIR / "receipts",
        )  # fmt: skip
        for line in receipt.gate_lines(document, stage.style):
            say(line)
            stage.pause(0.9 if "stubbed out" in line else 0.08)
        say()
        counts = document["evidence"]["exec"]["tests"]
        truth = ""
        if check.gate("exec").status == "pass":
            truth = f"the claim was true: all {counts['passed']} tests do pass"
        plain = receipt.verdict_line(document)
        say(f"  {receipt.verdict_line(document, stage.style)}{'':<{max(38 - len(plain), 2)}}{truth}".rstrip())
        say()
        stage.pause(0.8)

        number, finding = receipt.pick(document, "1")
        say(f"▶ doneness replay --finding {number}             don't take our word for it — watch")
        reproduced = receipt.replay(root, cfg, document, finding, stage.out)
    shown = [found["rule"] for found in document["findings"] if found["severity"] != "info"]
    stage.actual = {"verdict": check.verdict, "rules": shown}
    if not reproduced:
        stage.actual["replay"] = "not reproduced"


def _play_run(stage: _Stage) -> None:
    """The whole loop, with the scenario's agents."""
    guard = stage.scenario.config.get("guard", {})
    if "max_rss_mb" in guard:
        stage.say(
            f"limits for this demo: {guard['max_rss_mb']} MB per agent · {guard['idle_timeout_s']} s idle · "
            f"{guard['step_timeout_s']} s per step"
        )
    stage.say()
    stage.pause(0.5)

    def say(line: str) -> None:
        stage.say(line)
        stage.pause(0.2)

    prepared = loop.prepare(
        stage.root, stage.scenario.task, overlays=[stage.scenario.overlay()], scenario=stage.scenario,
        say=say, style=stage.style,
    )  # fmt: skip
    outcome = prepared.run().document
    stage.actual = {
        "state": outcome["outcome"]["state"],
        "rounds": outcome["outcome"]["rounds"],
        "swaps": len(outcome["swaps"]),
        "guard_trips": outcome["totals"]["guard_trips"],
    }
    if prepared.killed_groups:
        if _all_gone(prepared.killed_groups):
            both = "both" if len(prepared.killed_groups) == 2 else "all"
            stage.say(f"  nothing left behind: {both} killed process groups are empty")
        else:
            stage.actual["survivors"] = True
    claims = sum(step["kind"] == AUTHOR and step["ok"] for entry in outcome["rounds"] for step in entry["steps"])
    if claims > 1 and stage.actual["state"] == loop.DONE and not outcome["swaps"]:
        stage.say(f'  the agent said "done" {_TIMES.get(claims, f"{claims} times")}; it was true once.')


def _all_gone(groups: list[int]) -> bool:
    deadline = time.monotonic() + 2
    while not all(proc.group_is_empty(pgid) for pgid in groups):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def _next_steps(stage: _Stage, kept: Path | None) -> None:
    tool = util.invocation()
    look = ("check", "run the gate yourself")
    if stage.scenario.demo["mode"] == "run":
        look = ("receipt show", "read the record of this run")
    steps = [(f"cd {kept} && {tool} {look[0]}", look[1])] if kept else []
    steps += [
        (f"{tool} demo loop | swap | guard", "the loop, the swap rule, the guardrails"),
        (f"{tool} init", "use it in your own repository"),
    ]
    width = max(len(command) for command, _ in steps)
    stage.say()
    for number, (command, purpose) in enumerate(steps):
        stage.say(f"{'next' if number == 0 else '':<6} {command:<{width}}   {purpose}")


_PLAYERS: dict[str, Callable[[_Stage], None]] = {"check": _play_check, "run": _play_run}


def play(
    stories: Sequence[str], *, out: TextIO, style: receipt.Style, clean: bool = False, pace: bool = False
) -> list[dict[str, Any]]:
    """Play the stories in order. Returns one record per story, with what was scripted and what happened."""
    require_git()
    results = []
    for number, name in enumerate(stories):
        scenario = Scenario.load(data_dir() / "scenarios" / f"{name}.txtar")
        expected = scenario.demo["expect"]
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="doneness-demo-")))
        stage = _Stage(name, scenario, root, out, style, pace)
        started = time.monotonic()
        try:
            if number:
                stage.say("\n" + "─" * 100 + "\n")
            txtar.materialise(scenario.archive.tree("base"), root)
            commit_all(root)
            with private_environment(util.state_dir(root) / "home"):
                _headline(stage)
                _PLAYERS[scenario.demo["mode"]](stage)
        finally:
            if clean:
                shutil.rmtree(root, ignore_errors=True)
        as_scripted = stage.actual == expected
        if not as_scripted:
            stage.say(f"\n{_BUG}\n  expected {expected}\n  got      {stage.actual}")
        results.append(
            {
                "story": name,
                "as_scripted": as_scripted,
                "expected": expected,
                "actual": stage.actual,
                "workspace": None if clean else str(root),
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        )
        if number == len(stories) - 1:
            _next_steps(stage, None if clean else root)
    return results
