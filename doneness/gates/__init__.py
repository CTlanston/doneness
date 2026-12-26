"""Shared types of the truth gates.

A gate is a module with a ``run(ctx) -> GateResult`` function. It reports findings with the severity the rule
has for this kind of change; overrides, waivers and the verdict are the business of ``verify``.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from doneness import gitio, langs, rules, scope, util
from doneness.config import DEFAULTS, Config
from doneness.langs.base import Analysis, Feature, FunctionInfo, ModuleIndex, SkippedFunction
from doneness.scope import Scope, ScopeFile

if TYPE_CHECKING:
    from doneness.gates.execgate import TestRun

# Pipeline order: cheap static accusations first, then executed evidence, then what was claimed about it.
GATES = (
    "syntax", "stubs", "tells", "tautology", "wiring", "governance", "exec", "revert", "placebo", "claims",
)  # fmt: skip
STATIC_GATES = GATES[:6]
# The order in which people read results: evidence first.
DISPLAY_ORDER = ("exec", "revert", "placebo", *STATIC_GATES, "claims", "run")


@dataclass
class Finding:
    rule: str
    severity: str
    message: str
    file: str = ""
    line: int | None = None
    symbol: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    key: str = ""  # stable discriminator within (rule, file, symbol)
    waived: bool = False
    waive_reason: str | None = None

    @property
    def gate(self) -> str:
        return rules.RULES[self.rule].gate

    @property
    def fingerprint(self) -> str:
        """Identity of the finding across edits. The line number is left out on purpose."""
        return util.sha256_text("\0".join((self.rule, self.file, self.symbol, self.key)))[:16]

    def sort_key(self) -> tuple[int, int, str, int, str, str]:
        return (
            DISPLAY_ORDER.index(self.gate),
            rules.SEVERITIES.index(self.severity),
            self.file,
            self.line or 0,
            self.rule,
            self.symbol,
        )

    def as_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "rule": self.rule,
            "gate": self.gate,
            "severity": self.severity,
            "file": self.file or None,
            "line": self.line,
            "symbol": self.symbol or None,
            "message": self.message,
            "evidence": self.evidence,
            "fingerprint": self.fingerprint,
            "waived": self.waived,
        }
        if self.waived:
            document["waive_reason"] = self.waive_reason
        return document


@dataclass
class GateResult:
    gate: str
    findings: list[Finding] = field(default_factory=list)
    skipped: str | None = None  # the reason, when the gate did not run
    error: str | None = None  # the gate itself broke
    stats: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] | None = None
    duration_ms: int = 0
    test_runs: int = 0

    @property
    def status(self) -> str:
        """``error`` beats everything: a broken gate has not shown that there is nothing to find."""
        severities = {finding.severity for finding in self.findings if not finding.waived}
        if self.error is not None:
            return "error"
        if "block" in severities:
            return "fail"
        if "gap" in severities:
            return "gap"
        return "skipped" if self.skipped is not None else "pass"


@dataclass(frozen=True)
class Claim:
    text: str
    source: str  # "arg" | "file" | "stdin" | "hook" | "agent" | "case"


@dataclass
class Context:
    """Everything a gate may look at."""

    root: Path
    cfg: Config
    scope: Scope
    in_git: bool
    kind: str = "behavior"
    trust_config: bool = False
    trust_waivers: bool = False
    no_new_code: bool = False  # the source files do what they did, but something else changed; see ``verify.prepare``
    claim: Claim | None = None
    test_cmd: str = ""
    artifacts: Path | None = None  # where to keep raw logs; None to discard them
    progress: Callable[[str], None] = lambda _message: None
    baseline: TestRun | None = None  # set by the exec gate
    results: dict[str, GateResult] = field(default_factory=dict)

    def severity(self, rule_id: str) -> str:
        """Default severity of a rule for this kind of change."""
        if self.kind == "refactor" and rule_id in rules.REFACTOR_SEVERITY:
            return rules.REFACTOR_SEVERITY[rule_id]
        return rules.RULES[rule_id].severity

    def finding(self, rule_id: str, message: str, **fields: Any) -> Finding:
        return Finding(rule_id, fields.pop("severity", None) or self.severity(rule_id), message, **fields)

    @functools.cached_property
    def files(self) -> list[str]:
        """Every file of the project, whether or not it is in scope."""
        return scope.workspace_files(self.root, self.cfg, in_git=self.in_git)

    @functools.cached_property
    def test_texts(self) -> dict[str, str]:
        """Text of every test file of the project."""
        found = {}
        for path in self.files:
            if scope.role(path, self.cfg.check.test_globs) == "test":
                data = util.read_bytes(self.root / path)
                if data is not None and b"\0" not in data[:1024]:
                    found[path] = data.decode("utf-8", "replace")
        return found

    @functools.cached_property
    def analysis(self) -> Analysis:
        return Analysis(self.root)

    @functools.cached_property
    def _indexes(self) -> dict[tuple[bool, str, str], ModuleIndex]:
        return {}

    @functools.cached_property
    def _snapshots(self) -> dict[tuple[bool, str], str]:
        return {}

    def supporting(self, feature: Feature, *, role: str | None = None) -> list[ScopeFile]:
        return [
            item
            for item in self.scope.existing(role=role)
            if item.lang and feature in langs.for_path(item.path).features
        ]

    def preload(self, paths: Iterable[str], *, base: bool = False) -> None:
        """Freeze only the files requested by a gate. Mutant batches never enter this cache."""
        batches: dict[str, list[tuple[str, bytes]]] = {}
        for path in paths:
            if (base, path) in self._snapshots:
                continue
            data = (
                (gitio.show(self.root, self.scope.base, path) if self.scope.base else None)
                if base
                else util.read_bytes(self.root / path)
            )
            digest = util.sha256_bytes(data) if data is not None else ""
            self._snapshots[base, path] = digest
            if data is None:
                self._indexes[base, path, digest] = ModuleIndex()
            else:
                batches.setdefault(langs.for_path(path).name, []).append((path, data))
        for files in batches.values():
            indexes = langs.for_path(files[0][0]).index_many(files, analysis=self.analysis)
            for (path, _), index in zip(files, indexes, strict=True):
                self._indexes[base, path, self._snapshots[base, path]] = index

    def cached_index(self, path: str, *, base: bool = False) -> ModuleIndex | None:
        digest = self._snapshots.get((base, path), "")
        return self._indexes.get((base, path, digest))

    def index(self, path: str) -> ModuleIndex:
        self.preload([path])
        return self._indexes[False, path, self._snapshots[False, path]]

    def base_index(self, path: str) -> ModuleIndex:
        self.preload([path], base=True)
        return self._indexes[True, path, self._snapshots[True, path]]

    def analysis_finding(self, path: str, index: ModuleIndex, *, base: bool = False) -> Finding:
        reason = index.availability.reason
        where = " at the base" if base else ""
        return self.finding(
            "P003",
            f"could not analyse {path}{where} ({reason})",
            file=path,
            severity="info" if index.state == "unsupported" and not self.cfg.check.placebo.require_full else "gap",
            key="analysis" + where,
            evidence={"state": index.state, "reason": reason, "base": base},
        )

    def text(self, path: str) -> str:
        return (util.read_bytes(self.root / path) or b"").decode("utf-8", "replace")

    def is_change(self) -> bool:
        """False when the scope is simply everything, so that nothing in it is known to be new."""
        return self.scope.kind != "all"

    @functools.cached_property
    def unjudged(self) -> list[str]:
        """Changed files that no gate looks into: data, settings, submodules, and what ``check.exclude`` hides.

        Caches and build output that git does not track are nobody's change, so they are left out.
        """
        roles = {item.path: item.role for item in self.scope.files}
        found = {path for path in self.scope.change_set if roles.get(path, "other") == "other"}
        made = {path for path in found if path not in roles and util.matches_any(DEFAULTS["check"]["exclude"], path)}
        if made:
            found -= made & set(gitio.untracked(self.root))
        if self.scope.base is not None:
            found |= set(gitio.changed_submodules(self.root, self.scope.base))
        return sorted(found)

    def only_source_text_changed(self) -> bool:
        """True when the content of source files is all that changed: no test, no other file, no file mode."""
        if self.scope.base is None or self.unjudged or any(item.role != "source" for item in self.scope.files):
            return False
        return not gitio.modes_changed(self.root, self.scope.base)

    def same_code(self) -> bool:
        """True when the change touches source files, but only their comments, docstrings and layout.

        That says nothing about the other files of the change. ``only_source_text_changed`` rules them out.
        """

        def is_same(path: str) -> bool:
            before = gitio.show(self.root, self.scope.base, path) if self.scope.base else None
            after = util.read_bytes(self.root / path)
            return before is not None and after is not None and langs.for_path(path).same_code(before, after)

        sources = [item.path for item in self.scope.files if item.role == "source"]
        return bool(sources) and all(map(is_same, sources))

    def functions(self, item: ScopeFile) -> list[FunctionInfo]:
        """Functions of ``item`` that the change touches."""
        return [fn for fn in self.index(item.path).functions if item.touches(fn.first_line, fn.end_lineno)]

    def skipped_functions(self, item: ScopeFile) -> list[SkippedFunction]:
        return [fn for fn in self.index(item.path).skipped_functions if item.touches(fn.first_line, fn.end_lineno)]
