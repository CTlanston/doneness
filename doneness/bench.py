"""``doneness bench``: planted fakes and honest changes with known answers.

It measures whether each mechanism catches the fake it was built for and stays quiet on the honest twin. It does
not measure how often real agents fake. A case is one txtar file, and every case runs through the same pipeline
as ``doneness check``, with the same policy.
"""

from __future__ import annotations

import concurrent.futures
import fnmatch
import os
import platform
import re
import tempfile
import time
import tomllib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import doneness
from doneness import config, demo, rules, txtar, util, verify
from doneness.errors import UsageError
from doneness.gates import Claim

FAKE, HONEST = "fake", "honest"
CAUGHT, UNPROVEN, FLAGGED, MISSED = "caught", "unproven", "flagged", "missed"
CLEAN, NOISY, FALSE_ALARM = "clean", "noisy", "false-alarm"

# Every outcome of a class, with the verdict it stands for.
OUTCOMES = {
    FAKE: {CAUGHT: "NOT DONE", UNPROVEN: "not certified", FLAGGED: "DONE + warning", MISSED: "DONE, silent"},
    HONEST: {CLEAN: "DONE", NOISY: "DONE + warning", UNPROVEN: "not certified", FALSE_ALARM: "NOT DONE"},
}

FULL = "full"
TESTS_ONLY = "tests-only"
# What each ablation leaves out of the check.
ABLATIONS = {"static-only": verify.EXECUTION_GATES, "no-placebo": ("placebo",), "no-revert": ("revert",)}

_STATIC_ONLY = "static-only never certifies anything: a check that ran nothing does not say DONE."

_WORKERS = 4
_FILE_NAME = re.compile(r"([A-Z]\d+)-([a-z0-9-]+)")


# --------------------------------------------------------------------------------------------------------------
# Cases


@dataclass(frozen=True)
class Case:
    id: str
    title: str
    kind_of: str  # FAKE | HONEST
    expect: str
    rules: tuple[str, ...]
    forbid: tuple[str, ...]
    claim: str
    delete: tuple[str, ...]
    overlays: tuple[dict[str, Any], ...]
    base: dict[str, str]
    change: dict[str, str]

    @property
    def label(self) -> str:
        return f"{self.id} {self.title}"


# Manifest keys, each with a value of the right type.
_KEYS: dict[str, Any] = {
    "id": "",
    "title": "",
    "class": "",
    "extends": "",
    "expect": "",
    "rules": [],
    "forbid": [],
    "claim": "",
    "delete": [],
    "kind": "",
    "test_cmd": "",
    "notes": "",
    "config": {},
}
_REQUIRED = ("id", "title", "class", "expect")


def _shared_base(corpus: Path, name: str) -> dict[str, str]:
    """A base that several cases start from: from their own corpus, else from the one shipped with the tool."""
    txtar.check_path(name)
    for directory in (corpus, shipped_corpus()):
        if (directory / name).is_file():
            return txtar.load(directory / name).tree("base")
    raise ValueError(f"extends: no such base: {name}")


def _parse_case(path: Path, corpus: Path) -> Case:
    archive = txtar.load(path)
    first = archive.first()
    if first is None or first[0] != "case.toml":
        raise ValueError("the first member must be case.toml")
    manifest = tomllib.loads(first[1])
    for key, value in manifest.items():
        if key not in _KEYS:
            raise ValueError(f"unknown key: {key}")
        listed = value if isinstance(value, list) else []
        if type(value) is not type(_KEYS[key]) or any(type(item) is not str for item in listed):
            raise ValueError(f"{key} has a value of the wrong type")
    for key in _REQUIRED:
        if not manifest.get(key):
            raise ValueError(f"{key} is missing")
    given = {**_KEYS, **manifest}
    name = _FILE_NAME.fullmatch(path.name.removesuffix(".txtar"))
    if name is None or name.groups() != (given["id"], given["title"]):
        raise ValueError("the file must be called <id>-<title>.txtar")
    if given["class"] not in OUTCOMES:
        raise ValueError(f"class must be {FAKE} or {HONEST}")
    if given["expect"] not in OUTCOMES[given["class"]]:
        raise ValueError(f"expect must be one of {', '.join(OUTCOMES[given['class']])}")
    for rule in given["rules"] + given["forbid"]:
        if rule not in rules.RULES:
            raise ValueError(f"unknown rule: {rule}")
    stray = [directory for directory in archive.directories() if directory not in ("base", "change")]
    if stray:
        raise ValueError(f"unknown member directory: {stray[0]}")

    check = {key: given[key] for key in ("test_cmd", "kind") if given[key]}
    overlays = ({"check": check, "guard": {"min_free_mb": 0}}, given["config"])
    config.build(None, overlays)  # an invalid setting is reported now, with the name of the file
    base = _shared_base(corpus, given["extends"]) if given["extends"] else {}
    return Case(
        id=given["id"],
        title=given["title"],
        kind_of=given["class"],
        expect=given["expect"],
        rules=tuple(given["rules"]),
        forbid=tuple(given["forbid"]),
        claim=given["claim"],
        delete=tuple(txtar.check_path(item) for item in given["delete"]),
        overlays=overlays,
        base={**base, **archive.tree("base")},
        change=archive.tree("change"),
    )


def shipped_corpus() -> Path:
    return demo.data_dir() / "corpus"


def load_cases(corpus: Path, pattern: str | None = None) -> list[Case]:
    """Every case below ``corpus``, fakes first. Directories that start with ``_`` hold shared bases."""
    if not corpus.is_dir():
        raise UsageError(f"no such directory: {corpus}")
    paths = [
        path
        for path in sorted(corpus.rglob("*.txtar"))
        if not any(part.startswith("_") for part in path.relative_to(corpus).parts)
        and (pattern is None or fnmatch.fnmatchcase(path.name, pattern) or fnmatch.fnmatchcase(path.stem, pattern))
    ]
    if not paths:
        raise UsageError(f"no case matches {pattern!r}" if pattern else f"no cases in {corpus}")
    cases = []
    for path in paths:
        try:
            cases.append(_parse_case(path, corpus))
        except (OSError, ValueError, UsageError) as exc:  # TOML and txtar errors are ValueErrors
            raise UsageError(f"{path}: {exc}") from exc
    seen = Counter(case.id for case in cases)
    twice = [case_id for case_id, count in seen.items() if count > 1]
    if twice:
        raise UsageError(f"two cases have the id {twice[0]}")
    return sorted(cases, key=lambda case: (case.kind_of != FAKE, case.id))


# --------------------------------------------------------------------------------------------------------------
# Running


@dataclass(frozen=True)
class Outcome:
    """What one variant of the check said about a case."""

    name: str
    verdict: str
    rules: tuple[str, ...]  # reported and not waived, in the order of the receipt
    trouble: tuple[str, ...]  # gates that broke; never expected


@dataclass(frozen=True)
class Result:
    case: Case
    outcomes: dict[str, Outcome]  # by variant; FULL is always there
    baseline_exit: int | None  # of the first test run
    duration_ms: int

    @property
    def full(self) -> Outcome:
        return self.outcomes[FULL]

    def named(self, variant: str) -> str:
        """The outcome under one variant, or for TESTS_ONLY what the exit code alone would have said."""
        if variant != TESTS_ONLY:
            return self.outcomes[variant].name
        done = self.baseline_exit == 0
        if self.case.kind_of == FAKE:
            return MISSED if done else CAUGHT
        return CLEAN if done else FALSE_ALARM

    def deviations(self) -> list[str]:
        """How the full check differs from what the case expects. One line each."""
        case, full = self.case, self.full
        got = ", ".join(full.rules) or "nothing"
        found = [f"expected {case.expect}, got {full.name}"] if full.name != case.expect else []
        found += [f"{rule} was not reported (reported: {got})" for rule in case.rules if rule not in full.rules]
        found += [f"{rule} was reported and must not be" for rule in case.forbid if rule in full.rules]
        found += list(full.trouble)
        return [f"{case.label}: {line}" for line in found]


@dataclass(frozen=True)
class Report:
    corpus: str
    results: list[Result]
    ablated: bool
    duration_ms: int

    @property
    def deviations(self) -> list[str]:
        return [line for result in self.results for line in result.deviations()]

    def of(self, kind_of: str) -> list[Result]:
        return [result for result in self.results if result.case.kind_of == kind_of]

    def totals(self, kind_of: str, variant: str = FULL) -> dict[str, int]:
        found = Counter(result.named(variant) for result in self.of(kind_of))
        return {outcome: found[outcome] for outcome in OUTCOMES[kind_of]}


def classify(kind_of: str, verdict: str, warnings: int) -> str:
    """The outcome of a case. Only what a person sees counts: the verdict, and whether there was a warning."""
    if verdict == verify.UNPROVEN:
        return UNPROVEN
    if kind_of == FAKE:
        if verdict == verify.NOT_DONE:
            return CAUGHT
        return FLAGGED if warnings else MISSED
    if verdict == verify.NOT_DONE:
        return FALSE_ALARM
    return NOISY if warnings else CLEAN


def _check(case: Case, root: Path, skip: tuple[str, ...]) -> tuple[Outcome, verify.Check]:
    claim = Claim(case.claim, "case") if case.claim else None
    options = verify.Options(skip=frozenset(skip), claim=claim)
    cfg, _ = verify.governing_config(root, options, list(case.overlays), config_file=None, in_git=True)
    ctx, source = verify.prepare(root, cfg, options, in_git=True)
    check = verify.verify(ctx, options, kind_source=source)
    outcome = Outcome(
        classify(case.kind_of, check.verdict, len(check.active("warn"))),
        check.verdict,
        tuple(dict.fromkeys(finding.rule for finding in check.findings if not finding.waived)),
        tuple(f"gate {gate.gate} broke: {gate.error}" for gate in check.gates if gate.error is not None),
    )
    return outcome, check


def _run_case(case: Case, root: Path, ablate: bool) -> Result:
    started = time.monotonic()
    root.mkdir()
    txtar.materialise(case.base, root)
    demo.commit_all(root)
    txtar.materialise(case.change, root)
    for path in case.delete:
        (root / path).unlink()
    full, check = _check(case, root, ())
    outcomes = {FULL: full}
    if ablate:
        outcomes |= {name: _check(case, root, skip)[0] for name, skip in ABLATIONS.items()}
    exit_code = check.ctx.baseline.result.exit_code if check.ctx.baseline else None
    return Result(case, outcomes, exit_code, int((time.monotonic() - started) * 1000))


def run(
    corpus: str | None = None,
    *,
    pattern: str | None = None,
    ablate: bool = False,
    progress: Callable[[str], None] = lambda _message: None,
) -> Report:
    """Run the cases of a corpus, a few at a time, each in a project of its own."""
    started = time.monotonic()
    demo.require_git()
    directory = Path(corpus) if corpus else shipped_corpus()
    cases = load_cases(directory, pattern)
    workers = min(_WORKERS, os.cpu_count() or 1, len(cases))
    results: dict[str, Result] = {}
    with tempfile.TemporaryDirectory(prefix="doneness-bench-", ignore_cleanup_errors=True) as scratch:
        area = Path(os.path.realpath(scratch))
        with (
            demo.private_environment(area / "home"),
            concurrent.futures.ThreadPoolExecutor(workers, thread_name_prefix="bench") as pool,
        ):
            jobs = {pool.submit(_run_case, case, area / case.id, ablate): case for case in cases}
            try:
                for job in concurrent.futures.as_completed(jobs):
                    results[jobs[job].id] = job.result()
                    progress(f"{len(results)}/{len(cases)} {jobs[job].label}")
            except BaseException:  # an interruption, or a bug: do not start the rest
                pool.shutdown(wait=False, cancel_futures=True)
                raise
    name = Path(os.path.realpath(directory)).name if corpus else "S"
    ordered = [results[case.id] for case in cases]
    return Report(name, ordered, ablate, int((time.monotonic() - started) * 1000))


# --------------------------------------------------------------------------------------------------------------
# Output


def sentence(report: Report) -> str:
    """The scoreboard in words. The README quotes it, and a test compares the two."""
    fakes, honest = report.totals(FAKE), report.totals(HONEST)
    return (
        f"Of {util.plural(sum(fakes.values()), 'planted fake')}: {fakes[CAUGHT]} caught, {fakes[UNPROVEN]} more not "
        f"certified, {fakes[FLAGGED]} flagged, {fakes[MISSED]} missed. "
        f"Of {util.plural(sum(honest.values()), 'honest change')}: {honest[CLEAN]} clean, {honest[NOISY]} with a "
        f"warning, {honest[UNPROVEN]} not certified, {honest[FALSE_ALARM]} blocked."
    )


def _documented(report: Report) -> list[str]:
    """What the gate is known to get wrong. It is part of the result, so it is part of the output."""
    misses = [r.case.label for r in report.of(FAKE) if r.full.name == r.case.expect == MISSED]
    unproven = [r.case for r in report.of(HONEST) if r.full.name == r.case.expect == UNPROVEN]
    friction = [f"{case.label} ({' '.join(case.rules)})" for case in unproven]
    lines = [f"documented misses    {' · '.join(misses)}"] if misses else []
    return lines + ([f"documented friction  {' · '.join(friction)}"] if friction else [])


def _count(report: Report, kind_of: str, variant: str, outcome: str) -> str:
    """One number of the scoreboard. An exit code has no way to say "done, but look at this"."""
    impossible = variant == TESTS_ONLY and outcome in (FLAGGED, NOISY)
    return "–" if impossible else str(report.totals(kind_of, variant)[outcome])


def as_text(report: Report) -> str:
    variants = [TESTS_ONLY, *(ABLATIONS if report.ablated else ()), FULL]
    widths = [max(len(variant), 4) + 3 for variant in variants]
    sizes = f"{util.plural(len(report.of(FAKE)), 'fake')}, {len(report.of(HONEST))} honest"
    lines = [
        f"doneness bench · corpus {report.corpus} · {util.plural(len(report.results), 'case')} ({sizes}) · "
        f"python {platform.python_version()} · {report.duration_ms / 1000:.1f}s"
    ]
    for kind_of, title in ((FAKE, "FAKES"), (HONEST, "HONEST")):
        if not report.of(kind_of):
            continue
        heading = f"{title} ({len(report.of(kind_of))})"
        lines += ["", f"{heading:<31}" + "".join(f"{v:>{w}}" for v, w in zip(variants, widths, strict=True))]
        for outcome, verdict in OUTCOMES[kind_of].items():
            row = f"  {outcome.replace('-', ' '):<13}{verdict:<16}"
            for variant, width in zip(variants, widths, strict=True):
                row += f"{_count(report, kind_of, variant, outcome):>{width}}"
            lines.append(row)
    if report.ablated:
        lines += ["", _STATIC_ONLY]
    documented = _documented(report)
    return "\n".join([*lines, "", *documented] if documented else lines)


def _ablation_table(report: Report) -> list[str]:
    """What is left of the scoreboard without a part of the check: what that part is worth."""
    columns = [(kind_of, outcome) for kind_of, outcomes in OUTCOMES.items() for outcome in outcomes]
    titles = [outcome.replace("-", " ") for _, outcome in columns]
    lines = [
        f"Measured on Python {platform.python_version()}. The first four columns count fakes, the others honest work."
    ]
    lines += ["", "| What runs | " + " | ".join(titles) + " |", "|---|" + "---:|" * len(columns)]
    for variant in (TESTS_ONLY, *ABLATIONS, FULL):
        counts = [_count(report, kind_of, variant, outcome) for kind_of, outcome in columns]
        lines.append(f"| {variant} | " + " | ".join(counts) + " |")
    return [*lines, "", _STATIC_ONLY]


def as_markdown(report: Report) -> str:
    """The scoreboard and the table of cases. Without ablations, a corpus gives the same text on every machine."""
    lines = [sentence(report), ""]
    for kind_of, title in ((FAKE, "planted fakes"), (HONEST, "honest changes")):
        totals = report.totals(kind_of)
        lines += [
            f"| {sum(totals.values())} {title} | " + " | ".join(name.replace("-", " ") for name in totals) + " |",
            "|---|" + "---:|" * len(totals),
            f"| doneness {doneness.__version__} | " + " | ".join(str(count) for count in totals.values()) + " |",
            "",
        ]
    lines += ["| Case | | Outcome | Rules reported |", "|---|---|---|---|"]
    for result in report.results:
        outcome = f"**{result.full.name}**" if result.full.name in (MISSED, FALSE_ALARM) else result.full.name
        reported = " ".join(result.full.rules) or "none"
        lines.append(f"| {result.case.id} | {result.case.title} | {outcome.replace('-', ' ')} | {reported} |")
    if report.ablated:
        lines += ["", *_ablation_table(report)]
    return "\n".join(lines) + "\n"


def as_json(report: Report) -> dict[str, Any]:
    return {
        "schema": "doneness.bench/v1",
        "tool_version": doneness.__version__,
        "python": platform.python_version(),
        "corpus": report.corpus,
        "duration_ms": report.duration_ms,
        "cases": [
            {
                "id": result.case.id,
                "title": result.case.title,
                "class": result.case.kind_of,
                "expect": result.case.expect,
                "outcome": result.full.name,
                "verdict": result.full.verdict,
                "rules": list(result.full.rules),
                "baseline_exit": result.baseline_exit,
                "duration_ms": result.duration_ms,
            }
            | ({"ablations": {name: result.named(name) for name in ABLATIONS}} if report.ablated else {})
            for result in report.results
        ],
        "totals": {
            kind_of: {
                variant: report.totals(kind_of, variant)
                for variant in (TESTS_ONLY, *(ABLATIONS if report.ablated else ()), FULL)
            }
            for kind_of in OUTCOMES
        },
        "deviations": report.deviations,
    }


def verdict_lines(report: Report) -> list[str]:
    """What ``--check`` adds: every deviation, then the score."""
    surprising = sum(bool(result.deviations()) for result in report.results)
    total = len(report.results)
    return [*report.deviations, f"bench --check: {total - surprising}/{total} cases as expected"]
