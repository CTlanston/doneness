"""Receipts: the record of one check, in three renderings, and the means to verify and replay it.

A receipt is written to be shared. The paths of the workspace and of the home directory are replaced in it, and it
adds no host name or environment variable of its own. What the tests print is quoted, though, whatever it says. There
is no float in it, so that its hash is the same wherever it is recomputed.
"""

from __future__ import annotations

import codecs
import json
import platform
import re
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any, TextIO

import doneness
from doneness import gitio, langs, ledger, patch, rules, util, verify
from doneness.config import Config
from doneness.errors import UsageError
from doneness.gates import STATIC_GATES
from doneness.gates.claims import EXCERPT
from doneness.gates.execgate import display, probe_timeout, run_command

RECEIPT_SCHEMA = "doneness.receipt/v1"
RUN_SCHEMA = "doneness.run/v1"

Document = dict[str, Any]


class Malformed(UsageError):
    """The file is there, but it does not hold a receipt or run record."""

    def __init__(self, path: Path):
        super().__init__("not a doneness receipt or run record, or damaged")
        self.path = path


def tool_info() -> dict[str, str]:
    return {
        "name": "doneness",
        "version": doneness.__version__,
        "python": platform.python_version(),
        "platform": sys.platform,
    }


# --------------------------------------------------------------------------------------------------------------
# Building


def digest_of(document: Document) -> str:
    """Hash of the whole document with its own digest left blank."""
    blank = {**document, "integrity": {"algo": "sha256", "digest": ""}}
    return util.sha256_bytes(util.canonical_json(blank))


def seal(document: Document) -> Document:
    document["integrity"] = {"algo": "sha256", "digest": digest_of(document)}
    return document


def redacted(value: Any, redact: util.Redactor) -> Any:
    """Copy a document with every string in it redacted."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: redacted(item, redact) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redacted(item, redact) for item in value]
    return value


def build(check: verify.Check, receipt_id: str) -> Document:
    ctx = check.ctx
    redact = util.Redactor(ctx.root)
    claim = None
    if ctx.claim is not None:
        assertions = (check.gate("claims").evidence or {}).get("assertions", [])
        claim = {
            "source": ctx.claim.source,
            "sha256": util.sha256_text(ctx.claim.text),
            "excerpt": util.one_line(redact(ctx.claim.text), EXCERPT),
            "assertions": assertions,
        }
    git = None
    if ctx.in_git:
        git = {"head": gitio.head(ctx.root), "branch": gitio.branch(ctx.root), "dirty": gitio.is_dirty(ctx.root)}
    sources = ctx.supporting("functions", role="source")
    functions: int | None = 0
    for item in sources:
        index = ctx.cached_index(item.path)
        if index is None and "syntax" in langs.for_path(item.path).features:
            index = ctx.index(item.path)
        if index is None or index.state != "ok":
            functions = None
            break
        functions = (functions or 0) + len(ctx.functions(item)) + len(ctx.skipped_functions(item))
    findings = check.findings
    count = {word: sum(f.severity == word and not f.waived for f in findings) for word in rules.SEVERITIES}
    document: Document = {
        "schema": RECEIPT_SCHEMA,
        "id": receipt_id,
        "created_at": util.iso_seconds(),
        "tool": tool_info(),
        "workspace": {"name": ctx.root.name, "git": git},
        "scope": {
            "kind": ctx.scope.kind,
            "resolution": ctx.scope.resolution,
            "summary": ctx.scope.summary,
            "base": ctx.scope.base,
            "files": [
                {
                    "path": item.path,
                    "status": item.status,
                    "role": item.role,
                    "lang": item.lang,
                    "changed_lines": [list(span) for span in item.ranges],
                    "sha256": item.sha256,
                }
                for item in ctx.scope.files
            ],
            "functions": functions,
        },
        "change_kind": {"value": ctx.kind, "source": check.kind_source},
        "claim": claim,
        "config": {
            "test_cmd": ctx.test_cmd,
            "strict": ctx.cfg.check.strict,
            "severity_overrides": dict(ctx.cfg.check.severity),
            "source": ctx.cfg.source,
            "sha256": ctx.cfg.sha256,
        },
        "gates": [
            {
                "gate": gate.gate,
                "status": gate.status,
                "duration_ms": gate.duration_ms,
                "skipped_reason": gate.skipped,
                "error": gate.error,
                "stats": gate.stats,
            }
            for gate in check.gates
        ],
        "evidence": {name: check.gate(name).evidence for name in ("exec", "revert", "placebo")},
        "findings": [finding.as_dict() for finding in findings],
        "notices": check.notices,
        "summary": {
            "verdict": check.verdict,
            "reasons": check.reasons,
            **count,
            "waived": sum(finding.waived for finding in findings),
            "test_runs": check.test_runs,
            "duration_ms": check.duration_ms,
        },
    }
    return seal(redacted(util.without_floats(document), redact))


def save(document: Document, directory: Path, stem: str | None = None, markdown: str | None = None) -> Path:
    """Write the JSON and Markdown renderings side by side; return the path of the Markdown one."""
    stem = stem or document["id"]
    try:
        directory.mkdir(parents=True, exist_ok=True)
        util.atomic_write(directory / f"{stem}.json", util.pretty_json(document) + "\n")
        util.atomic_write(directory / f"{stem}.md", markdown or as_markdown(document))
    except OSError as exc:
        raise UsageError(f"cannot write to {directory}: {exc.strerror or exc}") from exc
    return directory / f"{stem}.md"


def issue(
    root: Path,
    cfg: Config,
    options: verify.Options,
    *,
    in_git: bool,
    directory: Path | None,
    resolved: Any = None,
    notices: list[str] | None = None,
    amend: Callable[[verify.Check], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> tuple[verify.Check, Document, Path | None]:
    """Run one check and record it. With ``directory=None`` nothing is written."""
    receipt_id = util.new_id("rcpt")
    artifacts = None
    if directory is not None:
        artifacts = directory / f"{receipt_id}.logs"
        try:
            artifacts.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise UsageError(f"cannot write to {directory}: {exc.strerror or exc}") from exc
    ctx, kind_source = verify.prepare(
        root, cfg, options, in_git=in_git, resolved=resolved, artifacts=artifacts, progress=progress
    )
    check = verify.verify(ctx, options, kind_source=kind_source)
    check.notices += notices or []
    if amend is not None:
        amend(check)
    document = build(check, receipt_id)
    path = save(document, directory) if directory is not None else None
    if artifacts is not None and not any(artifacts.iterdir()):
        artifacts.rmdir()
    return check, document, path


def event(check: verify.Check, document: Document) -> Document:
    """What the ledger records about a finished check."""
    return {
        "receipt_id": document["id"],
        "digest": document["integrity"]["digest"],
        "verdict": check.verdict,
        "open": [finding.fingerprint for finding in (*check.active("block"), *check.active("gap"))],
    }


# --------------------------------------------------------------------------------------------------------------
# Phrases shared by the renderings

_BRIEF = {
    "B002": "ignores its parameters, returns a literal",
    "G002": "waiver without a reason",
    "G003": "protected file changed",
    "P002": "no test executes it",
    "P004": "tests notice only one of two stubs",
    "P005": "tests run it, nothing checks it",
    "T001": "asserts nothing",
    "T002": "asserts only constants",
    "T003": "skipped",
    "T004": "asserts only on a mock",
    "T005": "has no body",
    "T006": "swallows its own assertion",
    "T007": "was removed",
    "W001": "nothing imports it",
    "W002": "only tests import it",
}
_STUB = {
    "docstring-only": "only a docstring",
    "pass": "body is `pass`",
    "ellipsis": "body is `...`",
    "not-implemented": "raise NotImplementedError",
    "return-notimplemented": "return NotImplemented",
    "return-none": "return None",
}
VERDICT_WORDS = {verify.DONE: "DONE", verify.NOT_DONE: "NOT DONE", verify.UNPROVEN: "UNPROVEN"}
_SKIP_WORDS = {
    "disabled": "disabled in the config",
    "flag": "skipped by a flag",
    "not-selected": "not selected",
    "no-claim": "no claim given",
    "not-diff-scope": "skipped: there is no base to go back to",
    "exec-not-passed": "skipped: the tests must pass first",
    "no-source-changes": "skipped: no source file changed",
    "no-candidates": "skipped: no changed function to probe",
    "no-changes": "skipped: nothing changed",
    "fail-fast": "skipped: a static gate already blocks",
    "budget": "skipped: one test run already exceeds the budget",
    "symlink": "skipped: the changed files are symlinks",
}


def tests_phrase(document: Document) -> str:
    """ "4 tests ran, 4 passed", or what can be said instead."""
    evidence = document["evidence"]["exec"]
    if evidence is None:
        return "no test run"
    counts = evidence["tests"]
    if evidence["killed"]:
        return "the test run was stopped"
    if counts is None or counts["total"] is None:
        return f"exit code {evidence['exit_code']}, number of tests unknown"
    parts = [f"{util.plural(counts['total'], 'test')} ran", f"{counts['passed']} passed"]
    broken = (counts["failed"] or 0) + (counts["errors"] or 0)
    parts += [f"{broken} failed"] if broken else []
    parts += [f"{counts['skipped']} skipped"] if counts["skipped"] else []
    return ", ".join(parts)


def _survived_revert(document: Document) -> bool:
    """True if the recorded run without the change passed, by the same measure as ``TestRun.passed``."""
    run = document["evidence"]["revert"]
    counts = run["tests"] or {}
    failures = (counts.get("failed") or 0) + (counts.get("errors") or 0)
    return run["exit_code"] == 0 and run["killed"] is None and not failures


def revert_phrase(document: Document) -> str:
    """What the recorded run without the change showed. No finding says it when the change is a refactoring."""
    if _survived_revert(document):
        return "tests pass with and without the change"
    stopped = document["evidence"]["revert"]["killed"] is not None
    return f"tests {'do not finish' if stopped else 'fail'} without the change"


def placebo_phrase(document: Document) -> str:
    evidence = document["evidence"]["placebo"]
    if evidence is None:
        return ""
    stats = evidence["stats"]
    phrase = f"{stats['verified']} of {stats['candidates']} changed functions verified"
    return phrase + (f" · {stats['unprobed']} not probed" if stats["unprobed"] else "")


def brief(finding: Document, document: Document) -> str:
    """A few words for one line of terminal output."""
    rule, evidence = finding["rule"], finding["evidence"]
    message: str = finding["message"]
    if rule == "P001":
        counts = (document["evidence"]["exec"] or {}).get("tests") or {}
        ratio = f"{counts['passed']}/{counts['total']} " if counts.get("total") else ""
        return f"stubbed out → {ratio}tests still pass"
    if rule == "P002" and evidence.get("mutant_words"):
        return "tests still pass when it throws"
    if rule == "B001":
        context = evidence.get("context") if finding["severity"] == "warn" else None
        doubt = "" if context is None else ", as before" if context == "unchanged" else ", maybe on purpose"
        return (evidence.get("brief") or _STUB.get(evidence.get("form", ""), message)) + doubt
    if rule == "B003":
        return "“" + util.one_line(evidence["line_text"], 46) + "”"
    if rule == "G001":
        unsure = "; may be new, no base to compare with" if finding["severity"] == "gap" else ""
        return "waives " + ", ".join(evidence["rules"]) + unsure
    return _BRIEF.get(rule, message)


def symbol_of(finding: Document) -> str:
    """The symbol as people say it: a test by its own name, a method with its class."""
    symbol = finding["symbol"] or ""
    return symbol.rpartition(".")[2] if finding["gate"] == "tautology" else symbol


def _location(finding: Document) -> str:
    if not finding["file"]:
        return ""
    return f"{finding['file']}:{finding['line']}" if finding["line"] else finding["file"]


def seconds(duration_ms: int) -> str:
    return f"{duration_ms / 1000:.2f}s" if duration_ms < 10_000 else f"{duration_ms / 1000:.0f}s"


def counts_phrase(summary: Document) -> str:
    """ "3 blocking · 2 gaps", or the reasons when no finding explains the verdict."""
    parts = [f"{summary['block']} blocking"] if summary["block"] else []
    parts += [util.plural(summary["gap"], "gap")] if summary["gap"] else []
    if not parts and summary["verdict"] == verify.UNPROVEN:
        parts = list(summary["reasons"])
    parts += [util.plural(summary["warn"], "warning")] if summary["warn"] else []
    parts += [f"{summary['waived']} waived"] if summary["waived"] else []
    return " · ".join(parts)


# --------------------------------------------------------------------------------------------------------------
# Terminal

_COLOURS = {
    "✔": "32", "✘": "31", "?": "33", "!": "33", "–": "2",
    "DONE": "1;32", "NOT_DONE": "1;31", "UNPROVEN": "1;33",
}  # fmt: skip
_MAX_PER_GATE = 6
_SHOWN = ("block", "gap", "warn")


class Style:
    """Wraps text in colour codes, or leaves it alone."""

    def __init__(self, colour: bool = False):
        self._colour = colour

    def __call__(self, text: str, name: str) -> str:
        code = _COLOURS.get(name, name)
        return f"\x1b[{code}m{text}\x1b[0m" if self._colour else text


def _showed_nothing(gate: Document, document: Document) -> bool:
    """True for a probe that is quiet only because the kind of the change, or the config, plays its result down.

    Tests that pass without the change are what a refactoring wants. For any other change they are no evidence.
    """
    if gate["gate"] == "revert":
        return document["change_kind"]["value"] != "refactor" and _survived_revert(document)
    return gate["gate"] == "placebo" and document["evidence"]["placebo"]["stats"]["verified"] == 0


def _marker(gate: Document, shown: list[Document], document: Document) -> str:
    if gate["status"] in ("fail", "gap", "skipped", "error"):
        return {"fail": "✘", "gap": "?", "skipped": "–", "error": "?"}[gate["status"]]
    if any(finding["severity"] == "warn" and not finding["waived"] for finding in shown):
        return "!"
    return "–" if _showed_nothing(gate, document) else "✔"


def _gate_text(gate: Document, document: Document) -> str:
    if gate["status"] == "error":
        return f"the gate broke: {gate['error']}"
    if gate["skipped_reason"]:
        return _SKIP_WORDS.get(gate["skipped_reason"], f"skipped: {gate['skipped_reason']}")
    if gate["gate"] == "exec":
        return tests_phrase(document) if document["evidence"]["exec"] else ""
    if gate["gate"] == "revert":
        return revert_phrase(document)
    if gate["gate"] == "placebo":
        return placebo_phrase(document)
    if gate["gate"] == "claims":
        return f"{util.plural(gate['stats'].get('confirmed', 0), 'statement')} confirmed"
    return ""


def gate_lines(document: Document, style: Style | None = None) -> list[str]:
    """The middle part of the terminal rendering: one block per gate worth showing."""
    style = style or Style()
    numbered = list(enumerate(document["findings"], start=1))
    shown = [(n, f) for n, f in numbered if f["severity"] in _SHOWN]
    placed = [f for _, f in shown if f["file"]]
    where = max((len(_location(f)) for f in placed), default=0)
    what = max((len(symbol_of(f)) for f in placed), default=0)
    lines, quiet = [], []

    def words(finding: Document) -> str:
        return brief(finding, document) + (" (waived)" if finding["waived"] else "")

    why = max((len(words(f)) for f in placed if len(words(f)) <= 48), default=0)

    def one(number: int, finding: Document) -> str:
        text = words(finding)
        if finding["file"]:
            text = f"{_location(finding):<{where}}  {symbol_of(finding):<{what}}  {text:<{why}}"
        return f"#{number:<2} {text}  {finding['rule']}"

    by_name = {gate["gate"]: gate for gate in document["gates"]}
    for name in ("exec", "revert", "placebo", *STATIC_GATES, "claims"):
        gate = by_name[name]
        mine = [(n, f) for n, f in shown if f["gate"] == name]
        if name in STATIC_GATES and not mine and gate["status"] != "error":
            if gate["status"] == "pass" and name != "syntax":
                quiet.append(name)
            continue
        if name == "claims" and quiet:
            lines.append(f"  {style('✔', '✔')} {'static':<10} {' · '.join(quiet)}")
        marker = _marker(gate, [f for _, f in mine], document)
        time = seconds(gate["duration_ms"]) if name in verify.EXECUTION_GATES and not gate["skipped_reason"] else ""
        text = _gate_text(gate, document)
        single = len(mine) == 1 and name != "placebo"
        if single:
            text = one(*mine[0])
        head = f"  {style(marker, marker)} {name:<10} {text}"
        width = 88 + len(style(marker, marker)) - 1
        lines.append(f"{head:<{width}} {time}".rstrip())
        if not single:
            lines += [f"       {one(n, f)}" for n, f in mine[:_MAX_PER_GATE]]
        if len(mine) > _MAX_PER_GATE:
            lines.append(f"       … {len(mine) - _MAX_PER_GATE} more in the receipt")
        if any(f["rule"] in ("X001", "X005") for _, f in mine):
            tail = next(f["evidence"].get("output_tail", "") for _, f in mine if f["rule"] in ("X001", "X005"))
            lines += [style(f"       | {line}", "2") for line in tail.split("\n")[-8:] if line.strip()]
    extra = [(n, f) for n, f in shown if f["gate"] == "run"]
    lines += [f"  {style('✘', '✘')} {'run':<10} {one(n, f)}" for n, f in extra]
    return lines


def headline(document: Document) -> str:
    files, summary = document["scope"]["files"], document["scope"]["summary"]
    functions = document["scope"]["functions"]
    text = f"doneness {document['tool']['version']} · {util.plural(len(files), 'file')} {summary}"
    text += f" · {util.plural(functions, 'function')} in scope" if functions else ""
    if document["change_kind"]["value"] != "refactor":
        return text
    text += " · judged as a refactoring"
    return text + (", because the code is the same" if document["change_kind"]["source"] == "same-code" else "")


def verdict_line(document: Document, style: Style | None = None) -> str:
    style = style or Style()
    verdict = document["summary"]["verdict"]
    counts = counts_phrase(document["summary"])
    return style(VERDICT_WORDS[verdict], verdict) + (f" · {counts}" if counts else "")


def as_text(document: Document, path: str | None = None, style: Style | None = None, command: str = "doneness") -> str:
    """The terminal rendering, about 25 lines at most."""
    style = style or Style()
    lines = [headline(document)]
    lines += [f"  note       {notice}" for notice in document["notices"]]
    if document["claim"]:
        lines.append(f'  claim      "{util.one_line(document["claim"]["excerpt"], 90)}"')
    lines += ["", *gate_lines(document, style), ""]
    lines.append(verdict_line(document, style) + (f" · receipt {path}" if path else ""))
    number = first_replayable(document)
    if number is not None and path:
        lines.append(f"replay any experiment:  {command} replay --finding {number}")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------------------------------------------
# Markdown


def _cell(text: str) -> str:
    return util.one_line(text, 400).replace("|", "\\|")


def _fenced(text: str) -> list[str]:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return [fence + "text", text, fence]


def _sentence(finding: Document, document: Document) -> str:
    message, symbol = finding["message"], finding["symbol"]
    if symbol:
        message = message.replace(symbol, f"`{symbol}`")
    if not message.startswith("`"):
        message = message[:1].upper() + message[1:]
    counts = (document["evidence"]["exec"] or {}).get("tests") or {}
    if finding["rule"] == "P001" and counts.get("total"):
        sentinel = " and with a sentinel object" if len(finding["evidence"]["runs"]) > 2 else ""
        shown = finding["evidence"].get("mutant_words", {}).get("A", "return None")
        message += f" ({counts['passed']}/{counts['total']} passed with `{shown}`{sentinel})"
    return message + "."


def _markdown_finding(number: int, finding: Document, document: Document) -> str:
    """One bullet. Not a numbered list: renderers count for themselves, and ``--finding`` needs our numbers."""
    rule = rules.RULES[finding["rule"]]
    where = f" — `{_location(finding)}`" if finding["file"] else ""
    symbol = f" `{finding['symbol']}`" if finding["symbol"] else ""
    lines = [f"- **#{number} {rule.id} {rule.name}**{where}{symbol}", _sentence(finding, document)]
    if finding["waived"]:
        lines.append(f"Waived: {finding['waive_reason']}")
    else:
        lines.append(f"Fix: {rule.fix_hint}")
        if finding["rule"] in rules.REPLAYABLE:
            lines.append(f"Replay: `doneness replay {document['id']} --finding {number}`")
    return "  \n  ".join(lines)  # two spaces at the end of a line break it


def as_markdown(document: Document) -> str:
    """The rendering that people paste into pull requests."""
    summary, scope_, evidence = document["summary"], document["scope"], document["evidence"]
    verdict = VERDICT_WORDS[summary["verdict"]]
    counts = counts_phrase(summary)
    rows = [("Verdict", f"**{verdict}**" + (f" — {counts}" if counts else ""))]
    base = f" (`{scope_['base'][:7]}`)" if scope_["base"] and scope_["base"][:7] not in scope_["summary"] else ""
    functions = f" · {util.plural(scope_['functions'], 'function')}" if scope_["functions"] else ""
    rows.append(("Scope", f"{util.plural(len(scope_['files']), 'file')} {scope_['summary']}{base}{functions}"))
    if document["change_kind"]["value"] == "refactor":
        same_code = document["change_kind"]["source"] == "same-code"
        why = " (only comments, docstrings or layout changed)" if same_code else ""
        rows.append(("Kind", f"refactoring{why}, so tests that notice nothing are only a warning"))
    if document["claim"]:
        rows.append(("Claim", f'"{_cell(document["claim"]["excerpt"])}"'))
    run = evidence["exec"]
    if run:
        outcome = f"exit {run['exit_code']}" if run["killed"] is None else f"stopped ({run['killed']})"
        phrase = f"{outcome} · {tests_phrase(document)} · {run['duration_ms']} ms"
        rows.append(("Tests", f"`{_cell(run['cmd'])}` → {phrase}"))
    if evidence["placebo"]:
        stats = evidence["placebo"]["stats"]
        runs = util.plural(stats["runs"], "run")
        rows.append(("Placebo", f"{placebo_phrase(document)} · {runs} · {stats['duration_ms']} ms"))
    overrides = document["config"]["severity_overrides"]
    if overrides:
        changed = ", ".join(f"{rule} = {word}" for rule, word in sorted(overrides.items()))
        rows.append(("Overrides", _cell(changed)))
    rows.append(("Receipt", f"`{document['id']}` · sha256 `{document['integrity']['digest'][:16]}…`"))

    lines = [f"# doneness receipt — {verdict}", "", "| | |", "|---|---|"]
    lines += [f"| {name} | {text} |" for name, text in rows]
    lines += [f"\n> {notice}" for notice in document["notices"]]
    numbered = list(enumerate(document["findings"], start=1))
    sections = (
        ("Blocking", [(n, f) for n, f in numbered if f["severity"] == "block" and not f["waived"]]),
        ("Gaps", [(n, f) for n, f in numbered if f["severity"] == "gap" and not f["waived"]]),
        ("Warnings", [(n, f) for n, f in numbered if f["severity"] == "warn" and not f["waived"]]),
        ("Notes", [(n, f) for n, f in numbered if f["severity"] == "info" and not f["waived"]]),
        ("Waived", [(n, f) for n, f in numbered if f["waived"]]),
    )
    for title, entries in sections:
        if entries:
            lines += ["", f"## {title}", ""]
            lines += [_markdown_finding(number, finding, document) for number, finding in entries]
    if run and run["output_tail"]:
        lines += ["", "## Evidence", "", "<details><summary>Test run (baseline)</summary>", ""]
        lines += [*_fenced(run["output_tail"]), "", "</details>"]
    lines += ["", "## Gates", "", "| Gate | Status | Time | Notes |", "|---|---|---:|---|"]
    for gate in document["gates"]:
        note = gate["error"] or gate["skipped_reason"] or ""
        lines.append(f"| {gate['gate']} | {gate['status']} | {gate['duration_ms']} ms | {_cell(note)} |")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------------------------------------------
# Finding and loading documents


def _load(path: Path) -> Document:
    data = util.read_bytes(path)
    if data is None:
        raise UsageError(f"cannot read {path}")
    try:
        document = json.loads(data)
        known = document["schema"] in (RECEIPT_SCHEMA, RUN_SCHEMA)
    except (ValueError, KeyError, TypeError):
        known = False
    if not known:
        raise Malformed(path)
    return document


def find(root: Path, reference: str | None, *, receipts_only: bool = False) -> tuple[Path, Document]:
    """Resolve REF: a path, a receipt id, a run id, or None for the most recent."""
    state = root / util.STATE_DIR
    if reference is None:
        found = [*state.glob("receipts/rcpt_*.json"), *state.glob("runs/*/receipts/rcpt_*.json")]
        found += [] if receipts_only else state.glob("runs/*/RUN.json")
        if not found:
            raise UsageError("no receipt here yet; run `doneness check` first")
        # The record of a run follows its last receipt so closely that both can carry the same time.
        path = max(found, key=lambda item: (item.stat().st_mtime_ns, item.name == "RUN.json"))
    elif Path(reference).is_file():
        path = Path(reference)
    elif re.fullmatch(r"rcpt_\w+", reference):
        found = [*state.glob(f"receipts/{reference}.json"), *state.glob(f"runs/*/receipts/{reference}.json")]
        path = found[0] if found else Path()
    elif re.fullmatch(r"run_\w+", reference):
        path = state / "runs" / reference / "RUN.json"
    else:
        path = Path()
    if path.suffix == ".md":  # the path that `check` prints
        path = path.with_suffix(".json")
    if not path.is_file():
        raise UsageError(f"no such receipt: {reference}")
    document = _load(path)
    if receipts_only and document["schema"] == RUN_SCHEMA:
        checked = [entry["check"]["receipt_id"] for entry in document["rounds"] if entry["check"]]
        if not checked:
            raise UsageError(f"{reference} has no receipt")
        path = path.parent / "receipts" / f"{checked[-1]}.json"
        document = _load(path)
    return path, document


# --------------------------------------------------------------------------------------------------------------
# Verification


def _verify_run(path: Path, document: Document) -> list[str]:
    """Problems with a run record beyond its own digest: its ledger, its artifacts and its receipts."""
    problems = []
    folder = path.parent
    recorded = document["ledger"]
    chain = ledger.audit(folder / recorded["path"])
    if not chain.ok:
        problems.append(f"{recorded['path']}: event {chain.bad_seq} {chain.problem}")
    elif len(chain.events) < recorded["events"]:
        problems.append(f"{recorded['path']}: {recorded['events']} events recorded, {len(chain.events)} found")
    elif recorded["events"] and chain.events[recorded["events"] - 1]["hash"] != recorded["head"]:
        problems.append(f"{recorded['path']}: does not end in the recorded hash")
    for entry in document["rounds"]:
        for step in entry["steps"]:
            for artifact in step["artifacts"].values():
                if util.sha256_file(folder / artifact["path"]) != artifact["sha256"]:
                    problems.append(f"{artifact['path']}: content does not match its hash")
        if entry["check"]:
            name = f"receipts/{entry['check']['receipt_id']}.json"
            try:
                receipt = _load(folder / name)
            except UsageError:
                problems.append(f"{name}: missing or unreadable")
                continue
            if digest_of(receipt) != entry["check"]["digest"]:
                problems.append(f"{name}: content does not match its hash")
    return problems


def problems_in(path: Path, document: Document) -> list[str]:
    """Everything that does not add up in a receipt or run record. Empty means valid."""
    try:
        expected = document["integrity"]["digest"]
        found = [] if digest_of(document) == expected else ["content does not match its digest"]
        return found + (_verify_run(path, document) if document["schema"] == RUN_SCHEMA else [])
    except (KeyError, TypeError, AttributeError) as exc:
        return [f"malformed document ({type(exc).__name__}: {exc})"]


def require_intact(path: Path, document: Document) -> None:
    """Refuse a receipt that somebody edited. Its command would be run, so this comes before anything else."""
    problems = problems_in(path, document)
    if problems:
        raise UsageError(f"this receipt was edited or damaged, so nothing in it is run: {problems[0]}")


# --------------------------------------------------------------------------------------------------------------
# Replay


class _Indented:
    """A byte sink that writes decoded, indented lines to a text stream. Shared by two threads."""

    def __init__(self, out: TextIO, prefix: str = "  "):
        self._out, self._prefix = out, prefix
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._lock = threading.Lock()
        self._at_line_start = True

    def write(self, data: bytes) -> int:
        with self._lock:
            for line in self._decoder.decode(data).splitlines(keepends=True):
                self._out.write((self._prefix if self._at_line_start and line.strip() else "") + line)
                self._at_line_start = line.endswith("\n")
        return len(data)

    def flush(self) -> None:
        self._out.flush()

    def end_line(self) -> None:
        if not self._at_line_start:
            self._out.write("\n")


def first_replayable(document: Document) -> int | None:
    """Number of the first finding that records an experiment."""
    return next(
        (n for n, finding in enumerate(document["findings"], start=1) if finding["rule"] in rules.REPLAYABLE), None
    )


def pick(document: Document, selector: str | None) -> tuple[int, Document]:
    """Find an experiment by its number or fingerprint; without either, the first one in the receipt."""
    findings = document["findings"]
    if selector is None:
        number = first_replayable(document)
        if number is None:
            raise UsageError("this receipt records no experiment that found something")
        return number, findings[number - 1]
    for number, finding in enumerate(findings, start=1):
        if selector in (str(number), finding["fingerprint"]):
            if finding["rule"] not in rules.REPLAYABLE:
                raise UsageError(f"finding {selector} is {finding['rule']}, which is not an experiment")
            return number, finding
    raise UsageError(f"this receipt has no finding {selector} (it has {len(findings)})")


def _plan_stub(root: Path, finding: Document) -> tuple[dict[str, bytes | None], str, str]:
    evidence = finding["evidence"]
    path, name = evidence["file"], evidence["symbol"]
    if util.sha256_file(root / path) != evidence["file_sha256"]:
        raise UsageError(f"{path} changed since this receipt was written")
    wanted = "C" if finding["rule"] == "P002" else None
    run = next(run for run in evidence["runs"] if run["outcome"] == "survived" and wanted in (None, run["mutant"]))
    start, end = evidence["span"]
    source = (root / path).read_bytes()
    content = source[:start] + run["replacement"].encode("utf-8") + source[end:]
    words = evidence.get("mutant_words", {})
    if run["mutant"] == "C" and "C" in words:
        return {path: content}, f"{path}: body of {name} → {words['C']}", f"with {name} throwing"
    if run["mutant"] == "C":
        return {path: content}, f"{path}: body of {name} → raise", f"with {name} raising"
    shown = words.get("A", "return None") if run["mutant"] == "A" else run["replacement"]
    return {path: content}, f"{path}: body of {name} → {shown}", f"with {name} gutted"


def _plan_revert(root: Path, finding: Document, document: Document) -> tuple[dict[str, bytes | None], str, str]:
    evidence = finding["evidence"]
    recorded = {item["path"]: item for item in document["scope"]["files"]}
    if gitio.resolve(root, evidence["base"]) is None:
        raise UsageError(f"the base commit {evidence['base'][:12]} is not in this repository")
    changes: dict[str, bytes | None] = {}
    for path in evidence["reverted"]:
        item = recorded[path]
        if util.sha256_file(root / path) != item["sha256"]:
            raise UsageError(f"{path} changed since this receipt was written")
        changes[path] = None if item["status"] == "added" else gitio.show(root, evidence["base"], path)
    return changes, f"{', '.join(changes)} → as at the base", "without the change"


def replay(root: Path, cfg: Config, document: Document, finding: Document, out: TextIO) -> bool:
    """Run one recorded experiment again with live output. True when it ends the way the receipt says.

    The command is the one in the receipt. So a receipt that somebody edited is refused before anything is run.
    """
    require_intact(root, document)
    if finding["rule"].startswith("V"):
        changes, what, condition = _plan_revert(root, finding, document)
        template = document["config"]["test_cmd"]
    else:
        changes, what, condition = _plan_stub(root, finding)
        template = document["evidence"]["placebo"]["cmd"]
    baseline_ms = document["evidence"]["exec"]["duration_ms"]
    sink = _Indented(out)
    sinks: tuple[IO[bytes], IO[bytes]] = (sink, sink)  # type: ignore[assignment]

    experiment = patch.Patch(root, changes)
    if experiment.skipped:
        raise UsageError(f"cannot patch {', '.join(experiment.skipped)}")
    out.write(f"  patching {what}\n")
    with experiment:
        out.write(f"  $ {display(template)}\n")
        out.flush()
        run = run_command(root, cfg, template, timeout_s=probe_timeout(cfg, baseline_ms), sinks=sinks)
        sink.end_line()
    out.write(f"  restored {', '.join(changes)} (sha256 verified)\n")
    if run.passed:
        out.write(f"  reproduced: the tests pass {condition}.\n")
    else:
        why = run.result.describe_kill() or f"exit code {run.result.exit_code}"
        out.write(f"  not reproduced: the receipt says the tests pass {condition}; now they fail ({why}).\n")
    return run.passed
