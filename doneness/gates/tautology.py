"""Gate ``tautology``: can the changed tests fail at all?"""

from __future__ import annotations

import re

from doneness import util
from doneness.gates import Context, Finding, GateResult
from doneness.langs.base import FunctionInfo
from doneness.scope import JS, PYTHON, ScopeFile

_CONSTANT_JS = re.compile(r"""expect\(\s*(true|1|"[^"]*"|'[^']*')\s*\)\.(toBe|toEqual|toBeTruthy)\(\s*(true|1)?\s*\)""")
_SKIPPED_JS = re.compile(r"\b(it|test|describe)\.(skip|todo)\(|\bx(it|describe)\(")


def _judge(fn: FunctionInfo) -> list[tuple[str, str]]:
    """The rules a single Python test breaks, with a message for each."""
    if fn.stub_form is not None:
        broken = [("T005", "the test has no body")]
    elif not fn.signals:
        broken = [("T001", "the test asserts nothing")]
    elif all(kind == "constant" for kind in fn.signals):
        broken = [("T002", "the test asserts only constants")]
    elif "mock" in fn.signals and "real" not in fn.signals:
        broken = [("T004", "the test only checks that a mock was called")]
    else:
        broken = []
    if fn.skip_marker:
        broken.append(("T003", "the test is skipped unconditionally"))
    if fn.swallows_assertion:
        broken.append(("T006", "a failing assertion is caught and ignored"))
    return broken


def _python_tests(ctx: Context, item: ScopeFile) -> tuple[int, list[Finding]]:
    tests = [fn for fn in ctx.functions(item) if fn.is_test]
    found = []
    for fn in tests:
        signals = {kind: fn.signals.count(kind) for kind in ("real", "constant", "mock")}
        for rule, message in _judge(fn):
            found.append(
                ctx.finding(
                    rule,
                    message,
                    file=item.path,
                    line=fn.lineno,
                    symbol=fn.qualname,
                    key=fn.qualname,
                    evidence={"signals": signals, "form": fn.stub_form},
                )
            )
    return len(tests), found


def _script_tests(ctx: Context, item: ScopeFile) -> list[Finding]:
    """Lexical smells in JavaScript and TypeScript tests. Without a parser they stay warnings."""
    found = []
    wanted = item.lines()
    for number, line in enumerate(ctx.text(item.path).split("\n"), start=1):
        if number not in wanted:
            continue
        for rule, pattern, message in (
            ("T002", _CONSTANT_JS, "the assertion compares a constant"),
            ("T003", _SKIPPED_JS, "the test is skipped"),
        ):
            if pattern.search(line):
                shown = util.one_line(line, 200)
                found.append(
                    ctx.finding(
                        rule,
                        message,
                        severity="warn",
                        file=item.path,
                        line=number,
                        key=shown,
                        evidence={"tier": "lexical", "line_text": shown},
                    )
                )
    return found


def _removed_tests(ctx: Context) -> list[Finding]:
    """Tests that exist at the base and nowhere in the changed test files now. A moved test is not removed."""
    if ctx.scope.kind != "diff":
        return []
    touched = [item for item in ctx.scope.files if item.role == "test" and item.lang == PYTHON]
    present = {
        fn.qualname
        for item in touched
        if item.status != "deleted"
        for fn in ctx.index(item.path).functions
        if fn.is_test
    }
    found = []
    for item in touched:
        if item.status == "added" or (item.status != "deleted" and ctx.index(item.path).parse_error):
            continue
        for fn in ctx.base_index(item.path).functions:
            if fn.is_test and fn.qualname not in present:
                found.append(
                    ctx.finding(
                        "T007",
                        f"the test {fn.qualname} was removed",
                        file=item.path,
                        symbol=fn.qualname,
                        key=fn.qualname,
                        evidence={"line_at_base": fn.lineno},
                    )
                )
    return found


def run(ctx: Context) -> GateResult:
    result = GateResult("tautology")
    result.findings = _removed_tests(ctx)
    tests = 0
    for item in ctx.scope.existing(role="test", lang=PYTHON):
        count, found = _python_tests(ctx, item)
        tests += count
        result.findings += found
    scripts = ctx.scope.existing(role="test", lang=JS)
    for item in scripts:
        result.findings += _script_tests(ctx, item)
    if not tests and not scripts and not result.findings:
        result.skipped = "no-tests-in-scope"
    result.stats = {"tests": tests}
    return result
