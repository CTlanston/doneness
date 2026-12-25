"""Gate ``revert``: put the old code back, keep the new tests. Do they notice?

One extra test run, in any language.
"""

from __future__ import annotations

from typing import Any

from doneness import gitio, patch, proc, util
from doneness.gates import Context, GateResult
from doneness.gates.execgate import exec_passed, probe_timeout, run_command

_MAX_NAMES = 3
_MAX_NAME = 60


def base_state(ctx: Context) -> tuple[dict[str, bytes | None], dict[str, int]]:
    """What every changed source file looked like at the base, and the modes of files to bring back."""
    assert ctx.scope.base is not None
    contents: dict[str, bytes | None] = {}
    modes: dict[str, int] = {}
    for item in ctx.scope.files:
        if item.role != "source":
            continue
        old = None if item.status == "added" else gitio.show(ctx.root, ctx.scope.base, item.path)
        if item.status != "deleted" and old == util.read_bytes(ctx.root / item.path):
            continue  # only the mode changed
        contents[item.path] = old
        if item.status == "deleted":
            modes[item.path] = gitio.file_mode(ctx.root, ctx.scope.base, item.path) or 0o644
    return contents, modes


def _skip_reason(ctx: Context) -> str | None:
    if not ctx.cfg.check.revert.enabled:
        return "disabled"
    if ctx.scope.kind != "diff":
        return "not-diff-scope"
    if not exec_passed(ctx):
        return "exec-not-passed"
    return None


def _shown(path: str) -> str:
    """A name as code. Whoever makes the change picks it, so nothing in it may reshape the receipt."""
    plain = "".join(char if char.isprintable() and char != "`" else "?" for char in path)
    return f"`{util.one_line(plain, _MAX_NAME)}`"


def _some(paths: list[str]) -> str:
    more = f" and {len(paths) - _MAX_NAMES} more" if len(paths) > _MAX_NAMES else ""
    return ", ".join(map(_shown, paths[:_MAX_NAMES])) + more


def _judge(ctx: Context, reverted: list[str]) -> tuple[str, str]:
    """Rule and message when the tests pass with the old source files."""
    if ctx.no_new_code:
        # No test can tell the old files from the new ones, and changed tests may be about a file that stays as it is.
        # So this is nothing to hold against them.
        others = f"; not judged: {_some(ctx.unjudged)}" if ctx.unjudged else ""
        return "V002", f"reverting {_some(reverted)} shows nothing, because no code changed there{others}"
    if any(item.role == "test" for item in ctx.scope.existing()):
        return "V001", "the changed tests still pass with the implementation reverted"
    return "V002", "the tests pass with and without the change, and no test was added"


def run(ctx: Context) -> GateResult:
    result = GateResult("revert", skipped=_skip_reason(ctx))
    if result.skipped:
        return result
    contents, modes = base_state(ctx)
    experiment = patch.Patch(ctx.root, contents, modes)
    reverted = [path for path in contents if path not in experiment.skipped]
    if not reverted:
        result.skipped = "no-source-changes" if not contents else "symlink"
        return result

    assert ctx.baseline is not None
    ctx.progress("running the tests without the change")
    timeout_s = probe_timeout(ctx.cfg, ctx.baseline.result.duration_ms)
    logs = ctx.artifacts / "revert" if ctx.artifacts else None
    with experiment:
        attempt = run_command(ctx.root, ctx.cfg, ctx.test_cmd, timeout_s=timeout_s, logs=logs)
    result.test_runs = 1
    evidence: dict[str, Any] = {
        "base": ctx.scope.base,
        "reverted": reverted,
        "skipped": experiment.skipped,
        "exit_code": attempt.result.exit_code,
        "killed": attempt.result.killed,
        "duration_ms": attempt.result.duration_ms,
        "tests": attempt.counts.as_dict() if attempt.counts else None,
    }
    result.evidence = evidence
    if attempt.result.killed == proc.MEM_FLOOR:
        result.error = attempt.result.describe_kill()
    elif attempt.passed:
        rule, message = _judge(ctx, reverted)
        result.findings.append(ctx.finding(rule, message, key="revert", evidence=evidence))
    return result
