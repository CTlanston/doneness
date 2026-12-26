"""What a language must provide so that the gates can judge it.

The gates never see a syntax tree. A language turns a file into the plain data below, and turns a function into
replacement bodies for the placebo probe. Everything else (patching, probing, verdicts, receipts) is already
independent of the language, so adding one is a bounded piece of work.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from doneness.rules import RULES

Feature = Literal["syntax", "functions", "tests", "lexical_tests", "probes", "modules"]
State = Literal["ok", "unsupported", "unavailable", "failed", "invalid"]


@dataclass(frozen=True)
class Availability:
    ok: bool = True
    reason: str = ""
    detail: str = ""


@dataclass
class Analysis:
    """Runtime limits belong to one check, never to the shared registry."""

    root: Path
    remaining_s: float = 60
    deadline: float | None = None


@dataclass(frozen=True)
class Smell:
    rule: str
    line: int
    text: str


_WAIVER = re.compile(r"doneness:\s*allow\[([^\]\n]*)\]([^\n]*)")
_REASON = re.compile(r"""\s*reason\s*=\s*"([^"\n]*\S[^"\n]*)\"""")
_RULE_ID = re.compile(r"[A-Z]\d{3}")


@dataclass(frozen=True)
class Waiver:
    """One valid ``doneness: allow[RULE] reason="…"`` comment."""

    line: int
    rules: tuple[str, ...]
    reason: str
    own_line: bool = False  # nothing but the comment on that line, so it speaks for the line below

    def covers(self, line: int) -> bool:
        return self.line == line or (self.own_line and self.line == line - 1)


@dataclass(frozen=True)
class Comment:
    line: int
    text: str
    own_line: bool


# Values of ``FunctionInfo.stub_context``: where a function that does nothing can be finished work.
STUB_CONTEXTS = (
    "method",  # an override that switches something off, a null object, a hook for subclasses
    "decorated",  # the decorator registers, wraps or replaces it
    "conditional",  # inside an `if` or a `try`, as the fallback for a platform or a missing package
    "migration",  # a step of a database migration that has nothing to do
)


@dataclass
class ClassInfo:
    """Enough about a class to know whether a stub in its base is overridden."""

    bases: tuple[str, ...]  # simple names: "Exporter", not "billing.export.Exporter"
    methods: tuple[str, ...]


@dataclass
class FunctionInfo:
    """One entry of the function index."""

    qualname: str  # "Ledger.total"
    name: str
    lineno: int  # line of "def"
    first_line: int  # first decorator line, else lineno
    end_lineno: int
    is_test: bool
    kind: str  # "value" | "procedure" | "generator"
    stub_form: str | None  # see the stubs gate; None when the function has a real body
    exempt_reason: str | None  # why a stub is legitimate here
    constant_return: bool  # a single literal return that reads no parameter
    body_span: tuple[int, int] | None  # byte offsets in the file; None if there is nothing to replace
    body_line_count: int
    class_name: str | None = None  # the enclosing class
    stub_context: str | None = None  # stubs only: what may make it legitimate, though the file cannot tell
    unprobeable: str | None = None  # why the placebo gate must leave the function alone
    signals: tuple[str, ...] = ()  # tests only: "real" | "constant" | "mock", one per assertion
    skip_marker: bool = False  # tests only: skipped unconditionally
    swallows_assertion: bool = False  # tests only: a handler hides a failing assertion
    waivers: dict[str, str] = field(default_factory=dict)  # rule id -> reason
    stub_words: str = ""
    stub_brief: str = ""
    plausible_stub: str = ""
    omit_probe: bool = False
    crash_marker: str = ""
    mutant_words: dict[str, str] = field(default_factory=dict)
    signal_lines: tuple[int, ...] = ()
    skip_line: int | None = None
    shadows_type: bool = False  # the name "type" means something else inside this function


@dataclass(frozen=True)
class SkippedFunction:
    """A function we can locate but cannot analyse independently."""

    name: str
    first_line: int
    end_lineno: int
    reason: str


@dataclass
class ModuleIndex:
    functions: list[FunctionInfo] = field(default_factory=list)
    skipped_functions: list[SkippedFunction] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)  # dotted names, relative ones already resolved
    has_main_guard: bool = False
    classes: dict[str, ClassInfo] = field(default_factory=dict)
    waivers: list[Waiver] = field(default_factory=list)
    bad_waivers: list[int] = field(default_factory=list)  # lines with a waiver that gives no reason
    header_end: int = 1  # last line on which a comment refers to the file as a whole
    parse_error: tuple[int, str] | None = None
    unprobeable: str | None = None  # why no function in this file can be patched by byte offset

    state: State = "ok"
    availability: Availability = Availability()
    digest: str = ""


class BaseSupport:
    tier: str
    source_extensions: tuple[str, ...]
    features: frozenset[Feature] = frozenset()
    strict_probes = False

    def availability(self, root: Path | None = None) -> Availability:
        return Availability()

    def index(self, path: str, source: bytes) -> ModuleIndex:
        raise NotImplementedError

    def index_many(self, files: Sequence[tuple[str, bytes]], *, analysis: Analysis | None = None) -> list[ModuleIndex]:
        return [self.index(path, data) for path, data in files]

    def smells(self, path: str, source: bytes) -> list[Smell]:
        return []


class LanguageSupport(Protocol):
    tier: str
    source_extensions: tuple[str, ...]
    features: frozenset[Feature]
    strict_probes: bool

    def availability(self, root: Path | None = None) -> Availability: ...
    def index_many(
        self, files: Sequence[tuple[str, bytes]], *, analysis: Analysis | None = None
    ) -> list[ModuleIndex]: ...
    def smells(self, path: str, source: bytes) -> list[Smell]: ...

    name: str
    extensions: tuple[str, ...]

    def index(self, path: str, source: bytes) -> ModuleIndex:
        """Describe one file. Never raises for bad source: report it in ``parse_error``."""

    def mutants(self, fn: FunctionInfo) -> dict[str, bytes]:
        """Replacement bodies: ``A`` does nothing, ``C`` raises, ``B`` (optional) returns a sentinel."""

    def same_code(self, before: bytes, after: bytes) -> bool:
        """True when two versions of a file differ in comments, docstrings and layout at most. False if in doubt."""


def scan_waivers(comments: list[Comment]) -> tuple[list[Waiver], list[int]]:
    """Return the valid waivers, and the lines whose waiver lacks a reason."""
    valid, bad = [], []
    for comment in comments:
        for match in _WAIVER.finditer(comment.text):
            rules = tuple(rule for rule in _RULE_ID.findall(match.group(1)) if rule in RULES)
            if not rules:
                continue
            reason = _REASON.match(match.group(2))
            if reason:
                valid.append(Waiver(comment.line, rules, reason.group(1).strip(), comment.own_line))
            else:
                bad.append(comment.line)
    return valid, bad
