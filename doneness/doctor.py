"""``doneness doctor``: what the tool finds on this machine and in this workspace.

It reports problems only for what would stop the gate or its guardrails from working. An agent that is not
installed is a fact, not a problem: ``check`` needs none.
"""

from __future__ import annotations

import platform
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import doneness
from doneness import adapters, config, gitio, patch, proc, scope, slots, util, verify
from doneness.config import Config
from doneness.errors import BusyError, DonenessError
from doneness.gates import execgate

Report = dict[str, Any]


def _config(root: Path, config_file: str | None, problems: list[str]) -> Config:
    try:
        return config.load(root, config_file)
    except DonenessError as exc:
        problems.append(f"the config is invalid: {exc}")
        return config.build()


def _journal(root: Path, problems: list[str]) -> str:
    """Put right what a run that died left behind, and say what was found."""
    if not (root / util.STATE_DIR / patch.JOURNAL).exists():
        return "clean"
    messages: list[str] = []
    try:
        with verify.exclusive(root, messages.append):
            pass
    except BusyError:
        return "in use by another doneness process"
    except DonenessError as exc:
        problems.append(str(exc))
        return "damaged"
    if any(patch.KEPT_SUFFIX in message for message in messages):
        problems += messages
    return "; ".join(messages) or "clean"


def _agents(cfg: Config) -> list[dict[str, Any]]:
    found = []
    for name in cfg.adapters:
        available, version = adapters.resolve(name, cfg).available()
        found.append({"name": name, "available": available, "version": version or None})
    return found


def _slots(cfg: Config, problems: list[str]) -> int | None:
    try:
        return slots.slots_in_use(cfg.guard.max_concurrent_runs)
    except DonenessError as exc:
        problems.append(str(exc))
        return None


def examine(root: Path, *, in_git: bool, config_file: str | None) -> Report:
    """Look at everything once. ``problems`` is empty when the gate can do its work here."""
    problems: list[str] = []
    git = gitio.version()
    if git is None:
        problems.append("git is not on PATH; without it every check covers the whole project, and `run` cannot start")
    cfg = _config(root, config_file, problems)
    test_cmd, origin = scope.find_test_command(root, cfg, in_git=in_git)
    sampler = proc.pick_sampler()
    if sampler == "none":
        problems.append("neither /proc nor ps can be read, so memory and idle limits cannot be enforced")
    free_kb = proc.free_memory_kb()
    if free_kb is not None and free_kb < cfg.guard.min_free_mb * 1024:
        problems.append(
            f"{free_kb // 1024} MB of memory are free, less than guard.min_free_mb = {cfg.guard.min_free_mb}, "
            "so tests and agents would not be started"
        )
    report: Report = {
        "schema": "doneness.doctor/v1",
        "tool_version": doneness.__version__,
        "python": {"version": platform.python_version(), "executable": sys.executable},
        "platform": f"{platform.system()} {platform.release()} {platform.machine()}",
        "git": git,
        "workspace": {
            "path": str(root),
            "in_git": in_git,
            "has_commit": in_git and gitio.head(root) is not None,
            "config": cfg.source,
            "test_cmd": execgate.display(test_cmd) or None,
            "test_cmd_origin": origin or None,
            "journal": _journal(root, problems),
        },
        "memory": {"sampler": sampler, "free_mb": free_kb // 1024 if free_kb is not None else None},
        "slots": {"in_use": _slots(cfg, problems), "total": cfg.guard.max_concurrent_runs},
        "adapters": _agents(cfg),
        "problems": problems,
    }
    # People paste this into bug reports, so it does not say whose home directory it was.
    cleaned: Report = _map_strings(report, util.Redactor(None))
    return cleaned


def _map_strings(value: Any, change: Callable[[str], str]) -> Any:
    if isinstance(value, dict):
        return {key: _map_strings(item, change) for key, item in value.items()}
    if isinstance(value, list):
        return [_map_strings(item, change) for item in value]
    return change(value) if isinstance(value, str) else value


def as_text(report: Report) -> str:
    workspace, memory, run_slots = report["workspace"], report["memory"], report["slots"]
    if not workspace["in_git"]:
        kind = "not a git work tree"
    else:
        kind = "git" if workspace["has_commit"] else "git, no commit yet"
    free = f"{memory['free_mb']} MB free" if memory["free_mb"] is not None else "free memory unknown"
    tests = "no test command found"
    if workspace["test_cmd"]:
        tests = f"{workspace['test_cmd']} ({workspace['test_cmd_origin']})"
    rows = [
        ("python", f"{report['python']['version']} · {report['python']['executable']}"),
        ("platform", report["platform"]),
        ("git", report["git"] or "not found"),
        ("workspace", f"{workspace['path']} ({kind})"),
        ("config", workspace["config"]),
        ("tests", tests),
        ("journal", workspace["journal"]),
        ("memory", f"{free} · measured with {memory['sampler']}"),
        ("run slots", f"{'?' if run_slots['in_use'] is None else run_slots['in_use']} of {run_slots['total']} in use"),
    ]
    for agent in report["adapters"]:
        rows.append((agent["name"], (agent["version"] or "found") if agent["available"] else "not installed"))
    width = max(len(name) for name, _ in rows)
    lines = [f"doneness {report['tool_version']}", *(f"  {name:<{width}}  {value}" for name, value in rows), ""]
    problems = report["problems"]
    lines.append(f"{util.plural(len(problems), 'problem')} found" if problems else "no problems found")
    return "\n".join(lines + [f"  ✘ {problem}" for problem in problems])
