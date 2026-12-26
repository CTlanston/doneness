"""The gate pipeline: runs the gates in order, applies policy to their findings, and reaches a verdict."""

from __future__ import annotations

import contextlib
import importlib
import time
import traceback
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from doneness import gitio, ledger, patch, rules, scope, slots, util
from doneness.config import CONFIG_NAME, Config, build, load, parse_toml
from doneness.errors import EXIT_NOT_DONE, EXIT_OK, EXIT_UNPROVEN, ConfigError, DonenessError, UsageError
from doneness.gates import GATES, STATIC_GATES, Claim, Context, Finding, GateResult

DONE = "DONE"
NOT_DONE = "NOT_DONE"
UNPROVEN = "UNPROVEN"

EXIT_CODES = {DONE: EXIT_OK, NOT_DONE: EXIT_NOT_DONE, UNPROVEN: EXIT_UNPROVEN}

EXECUTION_GATES = ("exec", "revert", "placebo")
NO_CHANGES = "no changes in scope"

_MODULES = {name: name for name in GATES} | {"exec": "execgate"}


@dataclass(frozen=True)
class Options:
    """How one check is to be run. Policy lives in the config; this is about the occasion."""

    selection: scope.Selection = scope.Selection()
    only: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()
    trust_config: bool = False
    trust_waivers: bool = False
    claim: Claim | None = None
    agent_turn: bool = False  # an agent ends its turn with this: a claim to be done, even if it says nothing
    cwd: Path | None = None  # what relative --changed paths are relative to


@dataclass
class Check:
    """The outcome of one check."""

    ctx: Context
    gates: list[GateResult]
    kind_source: str = "default"
    extra: list[Finding] = field(default_factory=list)  # added by the run loop
    unproven: list[str] = field(default_factory=list)  # reasons that rule out DONE by themselves
    notices: list[str] = field(default_factory=list)
    duration_ms: int = 0

    @property
    def findings(self) -> list[Finding]:
        """All findings in display order. A finding's number is its 1-based position here."""
        found = [finding for gate in self.gates for finding in gate.findings] + self.extra
        return sorted(found, key=Finding.sort_key)

    def active(self, severity: str) -> list[Finding]:
        return [finding for finding in self.findings if finding.severity == severity and not finding.waived]

    def gate(self, name: str) -> GateResult:
        return next(gate for gate in self.gates if gate.gate == name)

    @property
    def verdict(self) -> str:
        if self.active("block"):
            return NOT_DONE
        if self.active("gap") or self.unproven or any(gate.status == "error" for gate in self.gates):
            return UNPROVEN
        return DONE

    @property
    def reasons(self) -> list[str]:
        blocking, gaps = len(self.active("block")), len(self.active("gap"))
        found = [util.plural(blocking, "blocking finding")] if blocking else []
        found += [util.plural(gaps, "gap")] if gaps else []
        found += self.unproven
        found += [f"gate {gate.gate} broke: {gate.error}" for gate in self.gates if gate.error is not None]
        return found

    @property
    def test_runs(self) -> int:
        return sum(gate.test_runs for gate in self.gates)

    def add(self, finding: Finding) -> None:
        """Add a finding that takes more than one check to see. The same policy applies to it."""
        self.extra += _apply_policy(self.ctx, [finding])


def check_gate_names(names: list[str]) -> frozenset[str]:
    unknown = [name for name in names if name not in GATES]
    if unknown:
        raise UsageError(f"unknown gate: {', '.join(unknown)} (gates are {', '.join(GATES)})")
    return frozenset(names)


# --------------------------------------------------------------------------------------------------------------
# Policy


def _waiver_reason(ctx: Context, finding: Finding) -> str | None:
    """The reason of the inline waiver that covers this finding, if there is one."""
    if finding.gate in rules.NOT_WAIVABLE_GATES or not finding.file:
        return None
    index = ctx.index(finding.file)
    if index.state != "ok":
        return None
    for fn in index.functions:
        if fn.qualname == finding.symbol and fn.lineno == finding.line and finding.rule in fn.waivers:
            return fn.waivers[finding.rule]
    for waiver in index.waivers:
        if finding.rule not in waiver.rules:
            continue
        if finding.line is not None:
            covered = waiver.covers(finding.line)
        else:  # a finding about the whole file is waived at its top; a finding about nothing here is not
            covered = not finding.symbol and waiver.line <= index.header_end
        if covered:
            return waiver.reason
    return None


def _apply_policy(ctx: Context, findings: list[Finding]) -> list[Finding]:
    """Overrides first, then --strict, then waivers."""
    kept = []
    for finding in findings:
        word = ctx.cfg.check.severity.get(finding.rule)
        if word == "off":
            continue
        # The gate has looked at this very edit, or a person has spoken with --trust-config or --trust-waivers.
        accepted = finding.gate == "governance" and finding.severity == "info"
        if word and not accepted:
            finding.severity = word
        if ctx.cfg.check.strict and finding.severity in ("warn", "gap"):
            finding.severity = "block"
        reason = _waiver_reason(ctx, finding)
        if reason is not None:
            finding.waived, finding.waive_reason = True, reason
        kept.append(finding)
    return kept


# --------------------------------------------------------------------------------------------------------------
# Pipeline


def _not_run(name: str, options: Options, results: dict[str, GateResult], ctx: Context) -> str | None:
    """Why a gate is not run at all, or None to run it."""
    if name in options.skip:
        return "flag"
    if options.only and name not in options.only:
        return "not-selected"
    if not ctx.scope.files and not (name == "governance" and ctx.scope.change_set):
        return "no-changes"
    objections = any(results[gate].status == "fail" for gate in STATIC_GATES if gate in results)
    if ctx.cfg.check.fail_fast and name in ("revert", "placebo") and objections:
        return "fail-fast"
    return None


def _run_gate(name: str, ctx: Context) -> GateResult:
    """Run one gate. A gate that raises is reported as broken; the others still run."""
    module = importlib.import_module(f"doneness.gates.{_MODULES[name]}")
    started = time.monotonic()
    try:
        result: GateResult = module.run(ctx)
        result.findings = _apply_policy(ctx, result.findings)
    except Exception as exc:
        detail = str(exc) if isinstance(exc, DonenessError) else f"{type(exc).__name__}: {exc}"
        if not isinstance(exc, DonenessError):
            ctx.progress(traceback.format_exc())
        result = GateResult(name, error=util.Redactor(ctx.root)(util.one_line(detail, 300)))
    result.duration_ms = int((time.monotonic() - started) * 1000)
    return result


def verify(ctx: Context, options: Options, *, kind_source: str = "default") -> Check:
    """Run the pipeline on a prepared context."""
    started = time.monotonic()
    for name in GATES:
        reason = _not_run(name, options, ctx.results, ctx)
        ctx.results[name] = GateResult(name, skipped=reason) if reason else _run_gate(name, ctx)
    check = Check(ctx, [ctx.results[name] for name in GATES], kind_source)
    # Test-only changes also require proof, even if there are no placebo candidates.
    if check.gate("tautology").skipped not in ("flag", "not-selected"):
        for item in ctx.scope.files:
            if item.role != "test":
                continue
            for base in (False, True):
                index = ctx.cached_index(item.path, base=base)
                if index and index.state != "ok" and index.unprobeable != "declaration-only":
                    check.add(ctx.analysis_finding(item.path, index, base=base))
                    break
    if not ctx.scope.files:
        check.unproven.append(NO_CHANGES)
    elif check.gate("exec").skipped in ("flag", "not-selected"):
        # A check that executed nothing cannot say DONE.
        check.unproven.append("exec gate skipped")
    check.duration_ms = int((time.monotonic() - started) * 1000)
    return check


def prepare(
    root: Path,
    cfg: Config,
    options: Options,
    *,
    in_git: bool,
    resolved: scope.Scope | None = None,
    artifacts: Path | None = None,
    progress: Callable[[str], None] | None = None,
) -> tuple[Context, str]:
    """Build the context for a check. Returns it with the source of the change kind."""
    found = resolved or scope.resolve(root, cfg, options.selection, in_git=in_git, cwd=options.cwd)
    kind, source = scope.change_kind(cfg.check.kind)
    ctx = Context(
        root=root,
        cfg=cfg,
        scope=found,
        in_git=in_git,
        kind=kind,
        trust_config=options.trust_config,
        trust_waivers=options.trust_waivers,
        claim=options.claim,
        test_cmd=scope.find_test_command(root, cfg, in_git=in_git)[0],
        artifacts=artifacts,
    )
    if progress is not None:
        ctx.progress = progress
    # Without new code there is nothing that a test could notice. But whoever says that work was done has to show it.
    # And the source files cannot speak for whatever else has changed: a test, a data file, a setting.
    if source == "default" and options.claim is None and not options.agent_turn and ctx.same_code():
        if ctx.only_source_text_changed():
            ctx.kind, source = "refactor", "same-code"
        else:
            ctx.no_new_code = True
    return ctx, source


def governing_config(
    root: Path, options: Options, overlays: list[dict], *, config_file: str | None, in_git: bool
) -> tuple[Config, str | None]:
    """The config that may judge this change, and a notice when it is not the one in the work tree.

    A change never brings its own judge. That holds for a config it broke as well: the version at the base still
    applies, and the invalid one is an error only if it is not part of the change.
    """
    if config_file or not in_git:
        return load(root, config_file, overlays), None

    def rebuild(data: bytes | None) -> Config:
        if data is None:
            return build(None, overlays)
        name = f"{CONFIG_NAME} at the base"
        return build(parse_toml(data, name), overlays, source=name)

    invalid = None
    try:
        cfg = load(root, None, overlays)
    except ConfigError as exc:
        if options.trust_config:
            raise
        cfg, invalid = rebuild(None), exc
    cfg, notice = scope.judged_by(root, cfg, options.selection, rebuild, trust=options.trust_config)
    if invalid is not None and notice is None:
        raise invalid
    return cfg, notice


# --------------------------------------------------------------------------------------------------------------
# The workspace


def workspace_root(directory: Path) -> tuple[Path, bool]:
    """The git top level that contains ``directory``, else the directory itself; and whether it is in git."""
    top = gitio.toplevel(directory)
    return (top, True) if top is not None else (directory, False)


@contextlib.contextmanager
def exclusive(root: Path, warn: Callable[[str], None]) -> Iterator[None]:
    """Hold the workspace for the block. What a run that died left behind is put right first."""
    with slots.workspace_lock(root):
        recovery = patch.recover(root)
        if recovery is not None:
            found = {"restored": recovery.restored, "conflicts": recovery.conflicts}
            ledger.workspace_ledger(root).append("journal.recovered", found)
            warn(recovery.describe())
        yield
