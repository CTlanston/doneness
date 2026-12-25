"""Gate ``exec``: run the project's tests, now, and read what they say.

``run_command`` is also what the probes and ``replay`` use, so that every run happens under the same limits and
in the same environment.
"""

from __future__ import annotations

import shlex
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from doneness import proc, util
from doneness.config import Config
from doneness.gates import Context, Finding, GateResult
from doneness.testparse import Counts, parse_junit, parse_output

TAIL_LINES = 40


def _substitute(template: str, python: str) -> str:
    return template.replace("{user_python}", util.user_python()).replace("{python}", python)


def expand(template: str) -> str:
    """The command as it is executed here."""
    return _substitute(template, shlex.quote(sys.executable))


def display(template: str) -> str:
    """The command as people read it: without the path of this machine's interpreter."""
    return _substitute(template, "python")


@dataclass
class TestRun:
    """One execution of a test command. The name is not a test case: see ``__test__``."""

    __test__ = False  # keeps pytest from collecting this class where it is imported

    template: str
    result: proc.ProcResult
    counts: Counts | None
    text: str  # both streams, the one with the runner's summary last
    output_sha256: str

    @property
    def passed(self) -> bool:
        """Exit code 0, not stopped, and no failure in the output that a wrapper may have hidden."""
        return self.result.ok and not self.hidden_failures

    @property
    def hidden_failures(self) -> bool:
        counts = self.counts
        return counts is not None and (counts.failed or 0) + (counts.errors or 0) > 0

    @property
    def green(self) -> bool:
        """Good enough to serve as the baseline of an experiment: passed, and something actually ran."""
        counts = self.counts
        if counts is None or counts.total is None:
            return self.passed
        return self.passed and counts.total > (counts.skipped or 0)

    def tail(self, redact: util.Redactor) -> str:
        return redact(util.tail_lines(util.plain_output(self.text), TAIL_LINES))

    def evidence(self, redact: util.Redactor) -> dict[str, Any]:
        result = self.result
        return {
            "cmd": redact(display(self.template)),
            "exit_code": result.exit_code,
            "killed": result.killed,
            "duration_ms": result.duration_ms,
            "peak_rss_kb": result.peak_rss_kb,
            "sampler": result.sampler,
            "tests": self.counts.as_dict() if self.counts else None,
            "output_sha256": self.output_sha256,
            "output_tail": self.tail(redact),
        }


def limits_for(cfg: Config, timeout_s: float) -> proc.Limits:
    guard = cfg.guard
    return proc.Limits(
        wall_s=timeout_s,
        max_rss_kb=guard.max_rss_mb * 1024 or None,
        min_free_kb=guard.min_free_mb * 1024 or None,
        max_output_bytes=guard.max_output_mb * 1024 * 1024,
        kill_grace_s=guard.kill_grace_s,
        poll_s=guard.poll_interval_s,
    )


def probe_timeout(cfg: Config, baseline_ms: int) -> float:
    """Time allowed for an experiment, given how long the unchanged tests took."""
    return min(max(4 * baseline_ms / 1000 + 10, 15), cfg.check.timeout_s)


def _combine(stdout: str, stderr: str) -> tuple[str, Counts | None]:
    counts = parse_output(stdout)
    parts = (stderr, stdout) if counts else (stdout, stderr)
    text = "\n".join(part.rstrip("\n") for part in parts if part.strip())
    return text, counts or parse_output(stderr) or parse_output(text)


def run_command(
    root: Path,
    cfg: Config,
    template: str,
    *,
    timeout_s: float,
    logs: Path | None = None,
    sinks: tuple[IO[bytes] | None, IO[bytes] | None] = (None, None),
) -> TestRun:
    """Run one test command in the workspace and parse its output.

    ``logs`` is a path prefix: raw output is kept at ``<logs>.stdout.log`` and ``<logs>.stderr.log``.
    """
    junit = root / cfg.check.junit_xml if cfg.check.junit_xml else None
    before = junit.stat().st_mtime_ns if junit is not None and junit.exists() else None
    with (
        tempfile.TemporaryDirectory(prefix="pyc-", ignore_cleanup_errors=True) as pycache,
        tempfile.TemporaryDirectory(prefix="out-", ignore_cleanup_errors=True) as scratch,
    ):
        prefix = logs or Path(scratch) / "run"
        stdout_path, stderr_path = Path(f"{prefix}.stdout.log"), Path(f"{prefix}.stderr.log")
        result = proc.run_supervised(
            ["/bin/sh", "-c", expand(template)],
            cwd=root,
            env=util.suite_env(pycache),
            stdin_bytes=None,
            limits=limits_for(cfg, timeout_s),
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            stdout_sink=sinks[0],
            stderr_sink=sinks[1],
        )
        stdout = proc.captured(stdout_path, result, result.stdout_tail)
        stderr = proc.captured(stderr_path, result, result.stderr_tail)
    text, counts = _combine(stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace"))
    if junit is not None and junit.exists() and junit.stat().st_mtime_ns != before:
        counts = parse_junit(junit.read_bytes()) or counts
    return TestRun(template, result, counts, text, util.sha256_bytes(stdout + stderr))


def exec_passed(ctx: Context) -> bool:
    """True when the exec gate left a baseline that experiments can be compared with."""
    broken = any(finding.rule == "X005" for finding in ctx.results["exec"].findings) if ctx.baseline else True
    return ctx.baseline is not None and ctx.baseline.green and not broken


def _failure_message(run: TestRun) -> str:
    counts, code = run.counts, run.result.exit_code
    if "No module named pytest" in run.text:
        return "pytest is not installed for the project's python; set check.test_cmd"
    if code in (126, 127):
        return f"the test command could not start (exit code {code})"
    how = f"exit code {code}" if code is not None else f"killed by signal {run.result.signal}"
    if counts is not None and counts.total is not None:
        broken = (counts.failed or 0) + (counts.errors or 0)
        if not broken:
            return f"no test failed, but the command did ({how})"
        return f"{broken} of {util.plural(counts.total, 'test')} failed ({how})"
    return f"the test command failed ({how})"


def _judge(ctx: Context, run: TestRun) -> Finding | None:
    """The first matching row decides. "Nothing ran" comes before the exit code, because runners disagree about
    the exit code of an empty run: unittest exits 0 on Python 3.11 and 5 since 3.12.
    """
    counts, result = run.counts, run.result
    tail = run.tail(util.Redactor(ctx.root))
    if result.killed:
        message = f"the test run was stopped: {result.describe_kill()}"
        return ctx.finding("X001", message, key="tests", evidence={"killed": result.killed, "output_tail": tail})
    if counts is not None and counts.total == 0:
        evidence = {"exit_code": result.exit_code, "runner": counts.runner}
        return ctx.finding("X002", "the test command ran no test", key="tests", evidence=evidence)
    if not result.ok:
        evidence = {"exit_code": result.exit_code, "output_tail": tail}
        return ctx.finding("X001", _failure_message(run), key="tests", evidence=evidence)
    if run.hidden_failures:
        assert counts is not None
        broken = util.plural((counts.failed or 0) + (counts.errors or 0), "test")
        message = f"{broken} failed, but the command exited 0"
        evidence = {"exit_code": 0, "exit_code_masked": True, "output_tail": tail}
        return ctx.finding("X001", message, key="tests", evidence=evidence)
    if counts is None or counts.total is None:
        runner = counts.runner if counts else None
        return ctx.finding("X003", "the number of tests is unknown", key="tests", evidence={"runner": runner})
    if counts.skipped == counts.total:
        message = f"all {util.plural(counts.total, 'test')} were skipped"
        return ctx.finding("X004", message, key="tests", evidence={"skipped": counts.skipped})
    return None


def _also(ctx: Context, result: GateResult) -> list[dict[str, Any]]:
    """Extra commands that must exit 0. They run once and are never probed."""
    redact = util.Redactor(ctx.root)
    records = []
    for number, template in enumerate(ctx.cfg.check.also, start=1):
        shown = redact(display(template))
        ctx.progress(f"running {shown}")
        logs = ctx.artifacts / f"also-{number}" if ctx.artifacts else None
        run = run_command(ctx.root, ctx.cfg, template, timeout_s=ctx.cfg.check.timeout_s, logs=logs)
        records.append(
            {
                "cmd": shown,
                "exit_code": run.result.exit_code,
                "killed": run.result.killed,
                "duration_ms": run.result.duration_ms,
            }
        )
        if not run.result.ok:
            how = run.result.describe_kill() or f"exit code {run.result.exit_code}"
            result.findings.append(
                ctx.finding(
                    "X005",
                    f"`{shown}` failed: {how}",
                    key=template,
                    evidence={**records[-1], "output_tail": run.tail(redact)},
                )
            )
    return records


def run(ctx: Context) -> GateResult:
    result = GateResult("exec")
    if not ctx.test_cmd:
        result.findings.append(ctx.finding("X000", "no test command is configured, and none was detected", key="tests"))
        return result
    redact = util.Redactor(ctx.root)
    ctx.progress("running the tests")
    logs = ctx.artifacts / "exec" if ctx.artifacts else None
    baseline = run_command(ctx.root, ctx.cfg, ctx.test_cmd, timeout_s=ctx.cfg.check.timeout_s, logs=logs)
    ctx.baseline = baseline
    result.test_runs = 1
    result.evidence = baseline.evidence(redact)
    finding = _judge(ctx, baseline)
    if finding is not None:
        result.findings.append(finding)
    if ctx.cfg.check.also:
        result.evidence["also"] = _also(ctx, result)
    return result
