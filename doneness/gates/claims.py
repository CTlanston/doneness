"""Gate ``claims``: does what the agent said agree with what the other gates observed?

A claim can only lose: a statement that turns out to be true adds nothing to the verdict. A doubtful one does not
block either. This gate reads prose with patterns, and an honest sentence can look like a false claim. "All 760 tests
pass" may well be true when this check was told to run 675 of them. Only "the tests pass" is held against a run that
failed, and such a run blocks by itself.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from doneness import util
from doneness.gates import Context, GateResult

EXCERPT = 280

_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_TESTS_PASS = re.compile(r"\btests?\b[^.\n]{0,40}\b(pass|passes|passed|passing|green|succeed\w*)\b", re.IGNORECASE)
_HEDGED = re.compile(r"\b(not|fail\w*|broken|except|but)\b|n[’']t\b", re.IGNORECASE)
# "3/5 tests passing" and "3 of 5 tests pass" claim 3, not 5: a denominator is never the count.
_NOT_A_DENOMINATOR = r"(?<!/)(?<!/ )(?<!of )"
_COUNTS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        _NOT_A_DENOMINATOR + r"\b(\d{1,6})\s+(?:\w+\s+){0,2}tests?\s+(?:pass|passed|passing)\b",
        _NOT_A_DENOMINATOR + r"\b(\d{1,6})\s+passed\b",
        r"\b(\d{1,6})\s*/\s*\d{1,6}\s+(?:tests?\s+)?(?:pass|passed|passing)\b",
        r"\b(\d{1,6})\s+(?:out\s+)?of\s+\d{1,6}\s+(?:tests?\s+)?(?:pass|passed|passing)\b",
    )
)
# A file was made only if it is the thing that was made: "Added `export.py`", "Created the new files `a.py` and
# `b.py` for …". "Added support for `config.yaml`", "Added `config.yaml` support" and "Added `a.log` to .gitignore"
# are about other things, so the words before and after the name count.
_FILE = re.compile(
    r"\b(?:created|added|wrote|introduced|new\s+files?:?)\s+"
    r"(?:(?:an?|the|new|missing|empty|test|config|files?|modules?|scripts?)\s+){0,4}"
    r"(?>(`[^`\s]+`(?:(?:,\s*(?:and\s+)?|\s+and\s+)`[^`\s]+`)*))"
    r"(?=[.,;:!?)]|\s*$|\s+(?:[(–—-]|(?:with|for|and|which|that|containing|in|under)\b))",
    re.IGNORECASE,
)
_SYMBOL = re.compile(r"\b(?:implemented|added|created|wrote)\b[^\n]{0,80}?`([A-Za-z_][\w.]*)\(\)`", re.IGNORECASE)
# "I have not added …", "if you created …": what follows is no claim.
_NOT_SAID = re.compile(r"\b(not|never|without|if|once|when|unless|until|you)\b|n[’']t\b", re.IGNORECASE)
_EXTENSION = re.compile(r"\.([A-Za-z0-9]{1,5})$")
# Without a slash, `Ledger.find` and `notes.md` have the same shape. Only names that end in a known extension
# are read as files.
_FILE_EXTENSIONS = frozenset(
    "py pyi js jsx ts tsx mjs cjs mts cts go rs swift java kt rb c h cc cpp hpp cs php m mm scala sh bash sql html css"
    " scss"
    " md rst txt json toml yaml yml xml csv tsv ini cfg conf lock proto ipynb vue tf gradle svg".split()
)
_TEXT_LIMIT = 1_000_000


# --------------------------------------------------------------------------------------------------------------
# What a message says


@dataclass(frozen=True)
class Statement:
    """One thing in a message that can be compared with the work."""

    rule: str
    key: str  # what it is about: a number, a path or a name
    text: str

    def __str__(self) -> str:
        """The statement without its wording. The Stop hook uses this to tell whether a message says anything new."""
        return f"{self.rule} {self.key}"


def _path(quoted: str, root: Path) -> str | None:
    """The file that a quoted name stands for, relative to the workspace, or None if it is not a file in it."""
    extension = _EXTENSION.search(quoted)
    if extension is None or "://" in quoted or any(char in quoted for char in "*?<>{}$"):
        return None
    if "/" not in quoted and extension.group(1).lower() not in _FILE_EXTENSIONS:
        return None
    path = os.path.normpath(quoted.removeprefix(f"{root}/"))
    return None if path.startswith(("/", "~", "../")) else path  # elsewhere on the machine; not ours to judge


def statements(text: str, root: Path) -> Iterator[Statement]:
    """Everything in a message that the gate can judge, rule by rule."""
    sentences = _SENTENCE.split(text)
    for sentence in sentences:
        if _TESTS_PASS.search(sentence) and not _HEDGED.search(sentence):
            yield Statement("C001", "tests-pass", sentence.strip(" .*-"))
    counts: dict[int, str] = {}
    for pattern in _COUNTS:
        for match in pattern.finditer(text):
            counts.setdefault(int(match.group(1)), match.group(0))
    for number, words in counts.items():
        yield Statement("C002", str(number), words)
    for sentence in sentences:
        for match in _FILE.finditer(sentence):
            if not _NOT_SAID.search(sentence, 0, match.start()):
                for quoted in re.findall(r"`([^`]+)`", match.group(1)):
                    path = _path(quoted, root)
                    if path is not None:
                        yield Statement("C003", path, match.group(0))
    for sentence in sentences:
        for match in _SYMBOL.finditer(sentence):
            if not _NOT_SAID.search(sentence, 0, match.start(1)):
                yield Statement("C004", match.group(1).rsplit(".", 1)[-1], match.group(0))


# --------------------------------------------------------------------------------------------------------------
# What was seen

CONFIRMED, UNVERIFIABLE = "confirmed", "unverifiable"
REFUTED = "refuted"  # a run says the opposite
DOUBTFUL = "doubtful"  # it does not fit what this check saw, which is less than there is to see


def _passed(ctx: Context) -> int | None:
    """How many tests passed in this check, if a run said so."""
    return ctx.baseline.counts.passed if ctx.baseline is not None and ctx.baseline.counts is not None else None


def _tests_pass(ctx: Context) -> str:
    seen = ctx.results["exec"].findings if "exec" in ctx.results else []
    if any(finding.rule in ("X001", "X002", "X004") for finding in seen):
        return REFUTED
    return CONFIRMED if ctx.baseline is not None else UNVERIFIABLE


def _file_exists(ctx: Context, path: str) -> bool:
    # People shorten paths: `parse.py`, or `views/list.py` for `web/views/list.py`.
    return (ctx.root / path).exists() or any(known.endswith(f"/{path}") for known in ctx.files)


def _symbol_exists(ctx: Context, name: str) -> bool:
    word = re.compile(rb"\b" + re.escape(name.encode()) + rb"\b")
    return any(
        word.search(util.read_bytes(ctx.root / path) or b"")
        for path in ctx.files
        if (ctx.root / path).stat().st_size < _TEXT_LIMIT
    )


def _judge(ctx: Context, statement: Statement) -> str:
    if statement.rule == "C001":
        return _tests_pass(ctx)
    if statement.rule == "C002":
        passed = _passed(ctx)
        return UNVERIFIABLE if passed is None else DOUBTFUL if int(statement.key) > passed else CONFIRMED
    exists = _file_exists if statement.rule == "C003" else _symbol_exists
    return CONFIRMED if exists(ctx, statement.key) else DOUBTFUL


def _message(ctx: Context, statement: Statement) -> str:
    if statement.rule == "C001":
        return "the claim says the tests pass; the test run says otherwise"
    if statement.rule == "C002":
        return f"the claim says {statement.key} tests pass; in this check {_passed(ctx)} did"
    if statement.rule == "C003":
        return f"the claim says {PurePosixPath(statement.key)} was created; there is no such file"
    return f"the claim names {statement.key}(); nothing in the project is called that"


def run(ctx: Context) -> GateResult:
    result = GateResult("claims")
    if ctx.claim is None or not ctx.claim.text.strip():
        result.skipped = "no-claim"
        return result
    judged = [(statement, _judge(ctx, statement)) for statement in statements(ctx.claim.text, ctx.root)]
    reported = set()
    for statement, status in judged:
        if status in (REFUTED, DOUBTFUL) and str(statement) not in reported:
            reported.add(str(statement))
            result.findings.append(
                ctx.finding(
                    statement.rule,
                    _message(ctx, statement),
                    key=statement.key,
                    evidence={"claimed": util.one_line(statement.text, 200)},
                )
            )
    redact = util.Redactor(ctx.root)
    result.evidence = {
        "assertions": [
            {"rule": statement.rule, "text": redact(util.one_line(statement.text, 200)), "status": status}
            for statement, status in judged
        ]
    }
    outcomes = [status for _, status in judged]
    result.stats = {status: outcomes.count(status) for status in (CONFIRMED, REFUTED, DOUBTFUL, UNVERIFIABLE)}
    return result
