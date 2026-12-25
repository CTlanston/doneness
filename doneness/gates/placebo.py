"""Gate ``placebo``: replace the function with a stub. Do the tests notice?

This is extreme mutation testing, scoped to the functions the change touched and used as a verdict. Up to three
stubs are tried per function:

- **A** does nothing. If the tests fail, somebody checks this function: *verified*, after one run.
- **C** raises. If the tests still pass, no test executes the function at all: *untested*.
- **B** returns an object unlike anything the function could return. It guards against a coincidence: a test
  whose correct expectation happens to be None survives A honestly.

A function that survives A and B but not C runs under test without anybody looking at the result. If a test
names it, that is theatre (*hollow*); if not, its effect is merely unproven (*unobserved*).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from doneness import langs, patch, proc, util
from doneness.errors import DonenessError
from doneness.gates import Context, GateResult
from doneness.gates.execgate import TestRun, exec_passed, probe_timeout, run_command
from doneness.langs.base import FunctionInfo
from doneness.scope import PYTHON, ScopeFile

_SHELL_OPERATOR = re.compile(r"[|&;<>]")


@dataclass
class _Candidate:
    item: ScopeFile
    fn: FunctionInfo

    def describe(self, reason: str) -> dict[str, Any]:
        return {"file": self.item.path, "symbol": self.fn.qualname, "line": self.fn.lineno, "reason": reason}


@dataclass
class _Selection:
    candidates: list[_Candidate] = field(default_factory=list)
    left_out: list[dict[str, Any]] = field(default_factory=list)  # cannot be probed; reported as P003
    waived: list[dict[str, Any]] = field(default_factory=list)


def fail_fast_flag(command: str) -> str:
    """The runner's "stop at the first failure" flag. One failing test is enough to settle a probe."""
    if _SHELL_OPERATOR.search(command):
        return ""
    if "pytest" in command:
        return " -x"
    return " -f" if "-m unittest" in command else ""


def _select(ctx: Context) -> _Selection:
    """Functions worth probing, largest body first; the order does not depend on anything but the tree."""
    options = ctx.cfg.check.placebo
    chosen = _Selection()
    for item in ctx.scope.existing(role="source", lang=PYTHON):
        if util.matches_any(options.exclude, item.path):
            continue
        for fn in ctx.functions(item):
            if fn.stub_form is not None or fn.body_span is None or fn.name in options.exclude_names:
                continue
            if fn.unprobeable in ("abstract", "type-checking-only"):
                continue
            candidate = _Candidate(item, fn)
            reason = fn.unprobeable or patch.refusal(ctx.root, item.path)
            if "P001" in fn.waivers:
                chosen.waived.append(candidate.describe(fn.waivers["P001"]))
            elif reason:
                chosen.left_out.append(candidate.describe(reason))
            else:
                chosen.candidates.append(candidate)
    chosen.candidates.sort(key=lambda c: (-c.fn.body_line_count, c.item.path, c.fn.lineno))
    return chosen


def _named_in_tests(ctx: Context, name: str) -> list[str]:
    word = re.compile(rf"\b{re.escape(name)}\b")
    return sorted(path for path, text in ctx.test_texts.items() if word.search(text))


class _Lab:
    """Runs experiments with one probe command and one timeout."""

    def __init__(self, ctx: Context):
        self._ctx = ctx
        self.template = ctx.cfg.check.placebo.test_cmd or ctx.test_cmd
        self.flag = fail_fast_flag(self.template) if ctx.cfg.check.placebo.fail_fast else ""
        assert ctx.baseline is not None
        self._baseline: TestRun = ctx.baseline
        self.runs = 0

    def calibrate(self) -> str | None:
        """A probe command of its own needs a baseline of its own. Returns what is wrong with it, if anything."""
        if self.template == self._ctx.test_cmd:
            return None
        self.runs += 1
        timeout_s = self._ctx.cfg.check.timeout_s
        self._baseline = run_command(self._ctx.root, self._ctx.cfg, self.template, timeout_s=timeout_s)
        return None if self._baseline.green else "check.placebo.test_cmd does not pass on the unchanged code"

    @property
    def baseline_s(self) -> float:
        return self._baseline.result.duration_ms / 1000

    def _run(self, template: str) -> TestRun:
        self.runs += 1
        timeout_s = probe_timeout(self._ctx.cfg, self._baseline.result.duration_ms)
        outcome = run_command(self._ctx.root, self._ctx.cfg, template, timeout_s=timeout_s)
        if outcome.result.killed == proc.MEM_FLOOR:
            raise DonenessError(outcome.result.describe_kill())
        return outcome

    def try_stub(self, path: str, content: bytes) -> TestRun:
        with patch.Patch(self._ctx.root, {path: content}):
            outcome = self._run(self.template + self.flag)
            recognised = outcome.counts is not None or outcome.result.killed or outcome.passed
            if self.flag and self._baseline.counts is not None and not recognised:
                # The runner failed without printing its usual summary. It may have rejected the added flag
                # rather than failed a test, and that must not pass for a stub that was noticed.
                self.flag = ""
                outcome = self._run(self.template)
        return outcome


def _record(mutant: str, replacement: bytes, run: TestRun) -> dict[str, Any]:
    record: dict[str, Any] = {"mutant": mutant, "replacement": replacement.decode("utf-8")}
    if run.passed:
        record["outcome"] = "survived"
    else:
        record["outcome"] = "killed"
        killed = run.result.killed
        record["killed_by"] = "tests" if killed is None else "timeout" if killed == proc.WALL_TIMEOUT else killed
    record["exit_code"] = run.result.exit_code
    record["duration_ms"] = run.result.duration_ms
    return record


def _probe(ctx: Context, lab: _Lab, candidate: _Candidate) -> dict[str, Any]:
    """Run up to three stubs of one function and classify it. ``result`` is ``skipped`` if none could be built."""
    item, fn = candidate.item, candidate.fn
    source = (ctx.root / item.path).read_bytes()
    language = langs.for_path(item.path)
    assert fn.body_span is not None
    start, end = fn.body_span
    probe: dict[str, Any] = {
        "file": item.path,
        "symbol": fn.qualname,
        "line": fn.lineno,
        "kind": fn.kind,
        "span": [start, end],
        "file_sha256": util.sha256_bytes(source),
        "runs": [],
        "result": "skipped",
        "named_in_tests": [],
    }
    mutants = language.mutants(fn)
    contents = {name: source[:start] + text + source[end:] for name, text in mutants.items()}
    if any(language.index(item.path, content).parse_error for content in contents.values()):
        return probe

    def survives(name: str) -> bool:
        run = lab.try_stub(item.path, contents[name])
        probe["runs"].append(_record(name, mutants[name], run))
        return run.passed

    if not survives("A"):
        probe["result"] = "verified"
    elif survives("C"):
        probe["result"] = "untested"
    elif "B" in mutants and not survives("B"):
        probe["result"] = "one-sided"
    else:
        probe["named_in_tests"] = _named_in_tests(ctx, fn.name)
        probe["result"] = "hollow" if probe["named_in_tests"] else "unobserved"
    return probe


_FINDINGS = {
    "hollow": ("P001", "tests still pass with the body of {} replaced by a stub"),
    "untested": ("P002", "no test executes {}: the tests pass even when it raises"),
    "one-sided": ("P004", "tests notice one stub of {} but not another"),
    "unobserved": ("P005", "tests run {} but pass with its body removed, and no test names it"),
}


def _report_unprobed(ctx: Context, result: GateResult, left: list[dict[str, Any]]) -> None:
    """P003, once for the functions that the time was too short for, and once for all others.

    Which functions the cap leaves out is the same on every machine, so that is only a note. How far the time goes is
    not. A slow machine may find out less than a fast one, but it must not say DONE because of it.
    """
    options = ctx.cfg.check.placebo
    late = [entry for entry in left if entry["reason"] == "budget"]
    others = [entry for entry in left if entry["reason"] != "budget"]
    reasons = ", ".join(sorted({entry["reason"] for entry in others}))
    for key, entries, why, severity in (
        ("budget", late, f"within the budget of {options.budget_s:g} s", "gap"),
        ("unprobed", others, f"({reasons})", "gap" if options.require_full else None),
    ):
        if entries:
            message = f"{util.plural(len(entries), 'function')} not probed {why}"
            result.findings.append(
                ctx.finding("P003", message, severity=severity, key=key, evidence={"functions": entries})
            )


def run(ctx: Context) -> GateResult:
    options = ctx.cfg.check.placebo
    result = GateResult("placebo")
    if not options.enabled or not exec_passed(ctx):
        result.skipped = "exec-not-passed" if options.enabled else "disabled"
        return result
    chosen = _select(ctx)
    candidates, left = chosen.candidates, list(chosen.left_out)
    if not candidates:
        result.skipped = "no-candidates"
        _report_unprobed(ctx, result, left)
        return result

    started = time.monotonic()
    lab = _Lab(ctx)
    result.error = lab.calibrate()
    probes: list[dict[str, Any]] = []
    if result.error is None and lab.baseline_s > options.budget_s:
        result.skipped = "budget"
        left += [candidate.describe("budget") for candidate in candidates]
    elif result.error is None:
        for number, candidate in enumerate(candidates):
            if number >= options.max_functions or time.monotonic() - started > options.budget_s:
                reason = "cap" if number >= options.max_functions else "budget"
                left += [candidate.describe(reason) for candidate in candidates[number:]]
                break
            ctx.progress(f"placebo {number + 1}/{len(candidates)}: {candidate.fn.qualname}")
            probe = _probe(ctx, lab, candidate)
            if probe["result"] == "skipped":
                left.append(candidate.describe("invalid-mutant"))
            else:
                probes.append(probe)

    for probe in probes:
        if probe["result"] in _FINDINGS:
            rule, message = _FINDINGS[probe["result"]]
            result.findings.append(
                ctx.finding(
                    rule,
                    message.format(probe["symbol"]),
                    file=probe["file"],
                    line=probe["line"],
                    symbol=probe["symbol"],
                    key="placebo",
                    evidence=probe,
                )
            )
    _report_unprobed(ctx, result, left)
    outcomes = [probe["result"] for probe in probes]
    result.test_runs = lab.runs
    result.stats = {
        "candidates": len(candidates) + len(chosen.left_out),
        "probed": len(probes),
        "verified": outcomes.count("verified"),
        "hollow": outcomes.count("hollow"),
        "unobserved": outcomes.count("unobserved"),
        "one_sided": outcomes.count("one-sided"),
        "untested": outcomes.count("untested"),
        "unprobed": len(left),
        "runs": lab.runs,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }
    result.evidence = {
        "cmd": util.Redactor(ctx.root)(lab.template),
        "fail_fast": lab.flag.strip(),
        "probes": probes,
        "waived": chosen.waived,
        "stats": result.stats,
    }
    return result
