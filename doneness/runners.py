"""Test command discovery, runner options and experiment evidence."""

from __future__ import annotations

import configparser
import json
import re
import tomllib
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from doneness import util
from doneness.config import Config

if TYPE_CHECKING:
    from doneness.gates.execgate import TestRun

_SHELL_OPERATOR = re.compile(r"[|&;<>]")


def missing_hint(command: str, output: str) -> str:
    if "No module named pytest" in output:
        return "pytest is not installed for the project's python; set check.test_cmd"
    return ""


def fail_fast_flag(command: str) -> str:
    """The runner's "stop at the first failure" flag. One failing test is enough to settle a probe."""
    if _SHELL_OPERATOR.search(command):
        return ""
    if "pytest" in command:
        return " -x"
    direct = re.match(r"^(?:[^ ]*/)?(vitest|jest)(?: |$)", command)
    if direct:
        return " --bail=1" if direct[1] == "vitest" else " --bail"
    return " -f" if "-m unittest" in command else ""


def _ini_has(path: Path, section: str) -> bool:
    data = util.read_bytes(path)
    if data is None:
        return False
    parser = configparser.RawConfigParser(strict=False, allow_no_value=True)
    try:
        parser.read_string(data.decode("utf-8", "replace"))
    except configparser.Error:
        return f"[{section}]".encode() in data
    return parser.has_section(section)


def _uses_pytest(root: Path, cfg: Config, in_git: bool) -> bool:
    if (root / "pytest.ini").is_file() or _ini_has(root / "tox.ini", "pytest"):
        return True
    if _ini_has(root / "setup.cfg", "tool:pytest"):
        return True
    pyproject = util.read_bytes(root / "pyproject.toml")
    if pyproject is not None:
        try:
            tool = tomllib.loads(pyproject.decode("utf-8", "replace")).get("tool", {})
            if "ini_options" in tool.get("pytest", {}):
                return True
        except (tomllib.TOMLDecodeError, AttributeError, TypeError):
            pass
    from doneness.scope import workspace_files

    files = workspace_files(root, cfg, in_git=in_git)
    return any(path.rsplit("/", 1)[-1] == "conftest.py" for path in files) or _written_for_pytest(root, files)


_IMPORTS_PYTEST = re.compile(rb"^[ \t]*(?:import|from)[ \t]+pytest\b", re.MULTILINE)
_BARE_TEST = re.compile(rb"^(?:async[ \t]+)?def[ \t]+test\w*[ \t]*\(", re.MULTILINE)
_TEST_CASE = re.compile(rb"\b(?:unittest|TestCase)\b")


def _written_for_pytest(root: Path, files: Iterable[str]) -> bool:
    """True when the tests import pytest, or are bare functions throughout. ``unittest`` would not find those."""
    bare = classes = False
    for path in files:
        name = path.rsplit("/", 1)[-1]
        if name.endswith(".py") and (name.startswith("test") or name.endswith("_test.py")):
            source = util.read_bytes(root / path) or b""
            if _IMPORTS_PYTEST.search(source):
                return True
            bare = bare or _BARE_TEST.search(source) is not None
            classes = classes or _TEST_CASE.search(source) is not None
    return bare and not classes


def _unittest_command(root: Path) -> str | None:
    for name in ("tests", "test"):
        directory = root / name
        if directory.is_dir() and any(directory.rglob("test*.py")):
            top = " -t ." if (directory / "__init__.py").is_file() else ""
            return f"{{user_python}} -m unittest discover -s {name}{top}"
    return None


def _npm_command(root: Path) -> str | None:
    data = util.read_bytes(root / "package.json")
    if data is None:
        return None
    try:
        script = json.loads(data).get("scripts", {}).get("test", "")
    except (ValueError, AttributeError):
        return None
    usable = isinstance(script, str) and script.strip() and "no test specified" not in script
    return "npm test --silent" if usable else None


def _make_command(root: Path) -> str | None:
    data = util.read_bytes(root / "Makefile")
    return "make test" if data and re.search(rb"^test:", data, re.MULTILINE) else None


def detect(root: Path, cfg: Config, *, in_git: bool) -> tuple[str, str]:
    """Return ``(command template, where it came from)``; both empty when there is none."""
    if cfg.check.test_cmd.strip():
        return cfg.check.test_cmd, "configured"
    if _uses_pytest(root, cfg, in_git):
        return "{user_python} -m pytest -q", "detected: pytest"
    detected: tuple[tuple[str | None, str], ...] = (
        (_unittest_command(root), "unittest"),
        (_npm_command(root), "package.json"),
        ("go test ./..." if (root / "go.mod").is_file() else None, "go.mod"),
        ("cargo test" if (root / "Cargo.toml").is_file() else None, "Cargo.toml"),
        ("swift test" if (root / "Package.swift").is_file() else None, "Package.swift"),
        (_make_command(root), "Makefile"),
    )
    for command, origin in detected:
        if command:
            return command, f"detected: {origin}"
    from doneness.scope import role, workspace_files

    for path in workspace_files(root, cfg, in_git=in_git):
        if role(path, cfg.check.test_globs) != "test" or Path(path).suffix not in (
            ".mjs",
            ".js",
            ".cjs",
            ".mts",
            ".cts",
            ".ts",
        ):
            continue
        if re.search(
            rb"""(?:from\s*|import\s*|require\s*\(\s*)['"]node:test['"]""", util.read_bytes(root / path) or b""
        ):
            return "node --test --test-reporter=tap --test-isolation=none", "detected: node:test"
    return "", ""


Outcome = Literal["survived", "killed", "inconclusive"]
_REJECTION = re.compile(
    r"\bTS\d{4,5}\b|SyntaxError|Cannot find (?:module|package)|ERR_(?:MODULE|UNKNOWN|UNSUPPORTED)|"
    r"transform failed|failed to load|failed to resolve|command not found|exitCode:|"
    r"test suite failed to run|unhandled rejection|uncaughtException|asynchronous activity",
    re.I,
)


def _tap_tests(text: str) -> list[str]:
    return sorted(re.findall(r"^ *(?:not )?ok \d+ - (.+)$", text, re.M))


def attribute(baseline: TestRun, run: TestRun, *, marker: str = "") -> Outcome:
    """Require positive evidence for either outcome, including the actual C marker on a failure."""
    old, counts = baseline.counts, run.counts
    text = util.plain_output(run.text)
    if (
        not old
        or not counts
        or old.runner != counts.runner
        or not baseline.green
        or not old.total
        or not counts.total
        or counts.total <= (counts.skipped or 0)
        or baseline.result.truncated
        or run.result.truncated
        or run.result.killed
        or run.result.exit_code not in (0, 1)
        or _REJECTION.search(text)
    ):
        return "inconclusive"
    if counts.runner == "tap":
        tests = _tap_tests(text)
        if (
            not tests
            or tests != _tap_tests(util.plain_output(baseline.text))
            or not re.search(r"^TAP version 13$", text, re.M)
            or not re.search(r"^# cancelled 0$", text, re.M)
            or any(re.fullmatch(r".*\.[cm]?[jt]s", name) for name in tests)
        ):
            return "inconclusive"
        failures = re.findall(r"^ *not ok \d+ - .*?^ *\.\.\.$", text, re.M | re.S)
        confirmed = any(
            "failureType: 'testCodeFailure'" in failure
            and (f"error: '{marker}'" in failure if marker else "code: 'ERR_ASSERTION'" in failure)
            for failure in failures
        )
        if bool(failures) != bool(counts.failed):
            return "inconclusive"
    elif counts.runner in ("jest", "vitest"):
        confirmed = bool(
            re.search(r"(?m)^\s*(?:FAIL\s|● |× )", text)
            and (marker in text if marker else re.search(r"AssertionError|expect\(received\)|Expected:", text))
        )
    else:
        return "inconclusive"
    if run.passed and old.total == counts.total and old.skipped == counts.skipped:
        return "survived"
    if run.result.exit_code == 1 and counts.failed and confirmed:
        return "killed"
    return "inconclusive"
