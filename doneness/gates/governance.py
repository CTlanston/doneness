"""Gate ``governance``: does the change weaken the gate that judges it?"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from typing import NamedTuple

from doneness import config, gitio, langs, scope, util
from doneness.config import CONFIG_NAME
from doneness.errors import ConfigError
from doneness.gates import Context, GateResult
from doneness.langs.base import ModuleIndex, Waiver
from doneness.rules import RULES


def _works_as_before(ctx: Context) -> bool:
    """True when the edited config makes the gate do what the one at the base does.

    So it is for a new comment, and for the file that ``doneness init`` writes.
    """
    if ctx.scope.base is None:
        return False
    then = gitio.show(ctx.root, ctx.scope.base, CONFIG_NAME)
    try:
        before = config.build(config.parse_toml(then, CONFIG_NAME) if then is not None else None)
        return scope.same_effect(ctx.root, before, config.load(ctx.root), in_git=ctx.in_git)
    except ConfigError:
        return False


def _protected(ctx: Context, result: GateResult) -> None:
    """G003. Looks at the whole change set: ``check.exclude`` cannot hide an edit to a protected file."""
    for path in ctx.scope.change_set:
        pattern = scope.protected_by(ctx.cfg, path)
        if pattern is None:
            continue
        is_config, accepted = path == CONFIG_NAME, ""
        if is_config and ctx.trust_config:
            accepted = "; accepted with --trust-config"
        elif is_config and _works_as_before(ctx):
            accepted = ", but the gate works as before"
        result.findings.append(
            ctx.finding(
                "G003",
                f"the change touches a protected file ({pattern}){accepted}",
                severity="info" if accepted else None,
                file=path,
                key=pattern,
                evidence={"path": path, "glob": pattern},
            )
        )


class _Excuse(NamedTuple):
    """What a waiver does for one rule. Its line is left out, because it may move with what it stands on."""

    rule: str
    owner: str  # the function, or "" for the file
    reason: str


def _excuses(index: ModuleIndex, waiver: Waiver) -> list[_Excuse]:
    owner = ""
    for fn in index.functions:
        above = waiver.own_line and waiver.line == fn.first_line - 1
        if above or fn.first_line <= waiver.line <= fn.end_lineno:
            owner = fn.qualname
    # The rules about wiring speak of the file as a whole, wherever its first function happens to be.
    return [_Excuse(rule, "" if RULES[rule].gate == "wiring" else owner, waiver.reason) for rule in waiver.rules]


def _at_the_base(ctx: Context, path: str) -> Counter[_Excuse]:
    index = ctx.base_index(path)
    return Counter(excuse for waiver in index.waivers for excuse in _excuses(index, waiver))


def _new_waivers(ctx: Context) -> Iterator[tuple[str, Waiver, list[_Excuse]]]:
    """Every waiver that excuses something the base does not excuse.

    A waiver may move together with its function, also out of a file that is deleted, as when a file is renamed. A
    copy of it is new. So is a waiver whose line nobody touched, if it now stands on another function. Without a base,
    none is known to be older.
    """
    carriers = [
        item.path
        for item in ctx.scope.existing()
        if item.lang and ctx.cached_index(item.path) and ctx.index(item.path).waivers
    ]
    if not carriers:
        return
    deleted = [item.path for item in ctx.scope.files if item.status == "deleted" and item.lang]
    homeless: dict[str, Counter[_Excuse]] = {}
    for path in deleted:
        homeless.setdefault(langs.for_path(path).name, Counter()).update(_at_the_base(ctx, path))
    for path in carriers:
        index, known = ctx.index(path), _at_the_base(ctx, path)
        for waiver in index.waivers:
            added = []
            for excuse in _excuses(index, waiver):
                accepted = known if known[excuse] else homeless.setdefault(langs.for_path(path).name, Counter())
                if accepted[excuse]:
                    accepted[excuse] -= 1
                else:
                    added.append(excuse)
            if added:
                yield path, waiver, added


def _waivers(ctx: Context, result: GateResult) -> None:
    """G001 and G002. It does not matter who runs the check: no change may excuse its own findings.

    Without a base, as with ``--all`` or in a shallow clone, the waiver may be new or long agreed. That is a gap.
    """
    ctx.preload(
        item.path
        for item in ctx.scope.existing()
        if item.lang and b"doneness:" in (util.read_bytes(ctx.root / item.path) or b"")
    )
    for path, waiver, added in _new_waivers(ctx):
        waived = [excuse.rule for excuse in added]
        severity, message = None, f"the change waives {', '.join(waived)}: {waiver.reason}"
        if ctx.trust_waivers:
            severity, message = "info", f"{message}; accepted with --trust-waivers"
        elif ctx.scope.base is None:
            severity = "gap"
            message = (
                f'the waiver of {", ".join(waived)} ("{waiver.reason}") may be new, because there is no base to compare'
                " with; --trust-waivers accepts it"
            )
        result.findings.append(
            ctx.finding(
                "G001",
                message,
                severity=severity,
                file=path,
                line=waiver.line,
                symbol=next((excuse.owner for excuse in added if excuse.owner), ""),
                key=",".join(waived),
                evidence={"rules": waived, "reason": waiver.reason},
            )
        )
    for item in ctx.scope.existing():
        for line in ctx.index(item.path).bad_waivers if item.lang and ctx.cached_index(item.path) else ():
            result.findings.append(
                ctx.finding(
                    "G002",
                    "the waiver gives no reason, so it is ignored",
                    file=item.path,
                    line=line,
                    key="no-reason",
                )
            )


def run(ctx: Context) -> GateResult:
    result = GateResult("governance")
    if ctx.is_change():
        _protected(ctx, result)
    _waivers(ctx, result)
    result.stats = {"files": len(ctx.scope.change_set)}
    return result
