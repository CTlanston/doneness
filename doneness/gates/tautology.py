"""Gate ``tautology``: can the changed tests fail at all?"""

from __future__ import annotations

from collections import Counter

from doneness import langs, util
from doneness.gates import Context, Finding, GateResult
from doneness.langs.base import FunctionInfo
from doneness.scope import ScopeFile


def _judge(fn: FunctionInfo) -> list[tuple[str, str]]:
    """The rules a single test breaks, with a message for each."""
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


def _parsed_tests(ctx: Context, item: ScopeFile, covered: set[tuple[str, int]]) -> tuple[int, list[Finding]]:
    tests = [fn for fn in ctx.functions(item) if fn.is_test]
    found = []
    for fn in tests:
        signals = {kind: fn.signals.count(kind) for kind in ("real", "constant", "mock")}
        for rule, message in _judge(fn):
            if rule == "T002":
                covered.update((rule, line) for line in fn.signal_lines)
            elif rule == "T003":
                covered.add((rule, fn.skip_line or fn.lineno))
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


def _lexical(ctx: Context, item: ScopeFile, covered: set[tuple[str, int]]) -> list[Finding]:
    found = []
    wanted = item.lines()
    source = ctx.text(item.path)
    lines = source.split("\n")
    for smell in langs.for_path(item.path).smells(item.path, source.encode()):
        if smell.line in wanted and (smell.rule, smell.line) not in covered:
            shown = util.one_line(lines[smell.line - 1], 200)
            found.append(
                ctx.finding(
                    smell.rule,
                    smell.text,
                    severity="warn",
                    file=item.path,
                    line=smell.line,
                    key=shown,
                    evidence={"tier": "lexical", "line_text": shown},
                )
            )
    return found


def _removed_tests(ctx: Context) -> list[Finding]:
    """Compare only like languages, and never infer a removal across an unknown index."""
    if ctx.scope.kind != "diff":
        return []
    touched = [
        item
        for item in ctx.scope.files
        if item.role == "test" and item.lang and "tests" in langs.for_path(item.path).features
    ]
    ctx.preload((item.path for item in touched if item.status != "added"), base=True)
    present: Counter[tuple[str, str]] = Counter()
    unknown = set()
    for item in touched:
        language_name = langs.for_path(item.path).name
        if item.status != "deleted":
            index = ctx.index(item.path)
            if index.state != "ok":
                unknown.add(language_name)
            present.update((language_name, fn.qualname) for fn in index.functions if fn.is_test)
        if item.status != "added" and ctx.base_index(item.path).state != "ok":
            unknown.add(language_name)
    found = []
    for item in touched:
        language = langs.for_path(item.path)
        if (
            language.name in unknown
            or item.status == "added"
            or (item.status != "deleted" and ctx.index(item.path).parse_error)
        ):
            continue
        for fn in ctx.base_index(item.path).functions:
            if not fn.is_test:
                continue
            key = (language.name, fn.qualname)
            if present[key]:
                if "lexical_tests" in language.features:
                    present[key] -= 1
                continue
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
    files = ctx.supporting("tests", role="test")
    ctx.preload(item.path for item in files)
    result.findings = _removed_tests(ctx)
    tests = 0
    covered: dict[str, set[tuple[str, int]]] = {}
    for item in files:
        count, found = _parsed_tests(ctx, item, covered.setdefault(item.path, set()))
        tests += count
        result.findings += found
    scripts = ctx.supporting("lexical_tests", role="test")
    for item in scripts:
        result.findings += _lexical(ctx, item, covered.get(item.path, set()))
    if not tests and not scripts and not result.findings:
        result.skipped = "no-tests-in-scope"
    result.stats = {"tests": tests}
    return result
