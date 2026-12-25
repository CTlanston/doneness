"""Reads test counts out of a runner's output.

Each parser is a pure function from text to counts. They are tried in order and the first that recognises its
runner decides. A count of None means "the runner does not say".
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable
from dataclasses import asdict, dataclass

from doneness.util import plain_output


@dataclass(frozen=True)
class Counts:
    runner: str
    total: int | None
    passed: int | None = None
    failed: int | None = None
    errors: int | None = None
    skipped: int | None = None

    def as_dict(self) -> dict[str, str | int | None]:
        return asdict(self)


def _counts(runner: str, total: int, failed: int = 0, errors: int = 0, skipped: int = 0) -> Counts:
    passed = max(total - failed - errors - skipped, 0)
    return Counts(runner, total, passed, failed, errors, skipped)


def _tokens(text: str, words: str) -> dict[str, int]:
    """Sum ``<number> <word>`` pairs: "3 passed, 1 failed" -> {"passed": 3, "failed": 1}."""
    found: dict[str, int] = {}
    for number, word in re.findall(rf"(\d+) ({words})\b", text):
        found[word] = found.get(word, 0) + int(number)
    return found


# The words matter: "12 files formatted in 0.3s" has the same shape, and reading it as "no tests" would block.
_PYTEST_WORDS = "passed|failed|errors?|skipped|xfailed|xpassed"
_PYTEST = re.compile(
    rf"^(?:=+ )?(?:\d+ (?:{_PYTEST_WORDS}|deselected|warnings?)\b.*|no tests ran\b.*) in [\d.]+s\b.*$", re.MULTILINE
)


def _pytest(text: str) -> Counts | None:
    summaries = _PYTEST.findall(text)
    if not summaries:
        return None
    found = _tokens(summaries[-1], _PYTEST_WORDS)
    errors = found.get("error", 0) + found.get("errors", 0)
    # An expected failure is not a pass: like a skip, it shows nothing that works.
    skipped = found.get("skipped", 0) + found.get("xfailed", 0)
    failed = found.get("failed", 0)
    total = found.get("passed", 0) + found.get("xpassed", 0) + failed + errors + skipped
    return _counts("pytest", total, failed, errors, skipped)


_UNITTEST_RAN = re.compile(r"^Ran (\d+) tests? in [\d.]+s", re.MULTILINE)
_UNITTEST_RESULT = re.compile(r"^(?:OK|FAILED|NO TESTS RAN)(?: \((.*)\))?$", re.MULTILINE)


def _unittest(text: str) -> Counts | None:
    runs = _UNITTEST_RAN.findall(text)
    if not runs:
        return None
    totals = {"failures": 0, "errors": 0, "skipped": 0, "expected failures": 0, "unexpected successes": 0}
    for details in _UNITTEST_RESULT.findall(text):
        for name, number in re.findall(r"([a-z ]+)=(\d+)", details):
            if name.strip() in totals:
                totals[name.strip()] += int(number)
    return _counts(
        "unittest",
        sum(int(number) for number in runs),
        totals["failures"] + totals["unexpected successes"],
        totals["errors"],
        totals["skipped"] + totals["expected failures"],
    )


def _jest(text: str) -> Counts | None:
    lines = re.findall(r"^Tests:\s+(.*\d+ total)", text, re.MULTILINE)
    if lines:
        found = _tokens(lines[-1], "failed|skipped|todo|passed|total")
        return _counts(
            "jest", found["total"], found.get("failed", 0), 0, found.get("skipped", 0) + found.get("todo", 0)
        )
    return _counts("jest", 0) if re.search(r"^No tests found, exiting with code", text, re.MULTILINE) else None


def _vitest(text: str) -> Counts | None:
    lines = re.findall(r"^\s*Tests\s+(.*)\((\d+)\)", text, re.MULTILINE)
    if lines:
        found = _tokens(lines[-1][0], "failed|passed|skipped|todo")
        skipped = found.get("skipped", 0) + found.get("todo", 0)
        return _counts("vitest", int(lines[-1][1]), found.get("failed", 0), 0, skipped)
    return _counts("vitest", 0) if re.search(r"^\s*No test files found", text, re.MULTILINE) else None


def _cargo(text: str) -> Counts | None:
    lines = re.findall(r"^test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored", text, re.MULTILINE)
    if not lines:
        return None
    passed, failed, ignored = (sum(int(line[i]) for line in lines) for i in range(3))
    return _counts("cargo", passed + failed + ignored, failed, 0, ignored)


_GO_PACKAGE = re.compile(r"^(?:ok  |FAIL|\?   )\t\S+(?:[\t ].*)?$", re.MULTILINE)


def _go(text: str) -> Counts | None:
    verbose = re.findall(r"^--- (PASS|FAIL|SKIP): ", text, re.MULTILINE)  # subtests are indented
    if verbose and re.search(r"^=== RUN ", text, re.MULTILINE):
        return _counts("go", len(verbose), verbose.count("FAIL"), 0, verbose.count("SKIP"))
    packages = _GO_PACKAGE.findall(text)
    if not packages:
        return None
    if all("[no test files]" in line or "[no tests to run]" in line for line in packages):
        return _counts("go", 0)
    return Counts("go", None)  # without -v only packages are listed


def _xctest(text: str) -> Counts | None:
    """XCTest prints nested totals, so the last one counts; Swift Testing reports its own tests separately."""
    old = re.findall(r"Executed (\d+) tests?, with (?:(\d+) tests? skipped and )?(\d+) failures?", text)
    new = re.findall(
        r"Test run with (\d+) tests?(?: in \d+ suites?)? (passed|failed)[^\n]*?(?:with (\d+) issue)?", text
    )
    if not old and not new:
        return None
    total = failed = skipped = 0
    if old:
        total, skipped, failed = int(old[-1][0]), int(old[-1][1] or 0), int(old[-1][2])
    if new:
        total += int(new[-1][0])
        failed += int(new[-1][1] == "failed")  # the number of failed tests is not printed, only issues
    return _counts("xctest", total, min(failed, total), 0, skipped)


def _tap(text: str) -> Counts | None:
    found = {
        word: int(number)
        for word, number in re.findall(r"^(?:#|ℹ) (tests|pass|fail|cancelled|skipped|todo) (\d+)$", text, re.MULTILINE)
    }
    if "tests" not in found:
        return None
    failed = found.get("fail", 0) + found.get("cancelled", 0)
    return _counts("tap", found["tests"], failed, 0, found.get("skipped", 0) + found.get("todo", 0))


def _mocha(text: str) -> Counts | None:
    passing = re.findall(r"^\s*(\d+) passing\b", text, re.MULTILINE)
    if not passing:
        return None
    failing = re.findall(r"^\s*(\d+) failing\b", text, re.MULTILINE)
    pending = re.findall(r"^\s*(\d+) pending\b", text, re.MULTILINE)
    failed, skipped = int(failing[-1]) if failing else 0, int(pending[-1]) if pending else 0
    return _counts("mocha", int(passing[-1]) + failed + skipped, failed, 0, skipped)


_PARSERS: tuple[Callable[[str], Counts | None], ...] = (
    _pytest, _unittest, _jest, _vitest, _cargo, _go, _xctest, _tap, _mocha,
)  # fmt: skip


def parse_output(text: str) -> Counts | None:
    """Counts from a runner's output, or None when no known runner is recognised."""
    text = plain_output(text)
    return next((counts for parser in _PARSERS if (counts := parser(text)) is not None), None)


def parse_junit(data: bytes) -> Counts | None:
    """Counts from a JUnit XML report, summed over every ``<testsuite>`` that holds test cases."""
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return None
    if root.tag not in ("testsuite", "testsuites"):
        return None
    sums = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for suite in root.iter("testsuite"):
        if suite.find("testsuite") is not None:
            continue  # a parent repeats the totals of its children
        for name in sums:
            value = suite.get(name) or "0"
            sums[name] += int(value) if value.isdigit() else 0
    return _counts("junit", sums["tests"], sums["failures"], sums["errors"], sums["skipped"])
