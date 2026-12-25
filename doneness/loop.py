"""The supervised loop of ``doneness run``: author, check, review, decide.

One agent writes. The gate checks what it wrote, and an agent from another vendor reviews what passes. The author
then fixes what was found. An author that cannot get past the same blocker swaps roles with the reviewer, and if
that does not help either, a person gets a short brief. Nothing in this module judges code.
"""

from __future__ import annotations

import datetime
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from doneness import adapters, config, gitio, ledger, patch, proc, prompts, receipt, rules, scope, slots, util, verify
from doneness.adapters.base import AUTHOR, REVIEWER, Adapter, AgentRequest
from doneness.adapters.mock import Scenario
from doneness.config import CONFIG_NAME, Config
from doneness.errors import (
    EXIT_ABORTED,
    EXIT_ESCALATED,
    EXIT_OK,
    EXIT_SIGINT,
    EXIT_SIGTERM,
    Terminated,
    UsageError,
)
from doneness.gates import Claim, Finding
from doneness.prompts import Blocker, OpenItem, Review

DONE = "DONE"
ESCALATED = "ESCALATED"
ABORTED = "ABORTED"

_STATES = {"done": DONE, "escalate": ESCALATED, "abort": ABORTED}  # by the action that ends a run
_EXIT_CODES = {DONE: EXIT_OK, ESCALATED: EXIT_ESCALATED, ABORTED: EXIT_ABORTED}
_MAX_DIFF_FILES = 400
_MAX_LABELS = 4

Document = dict[str, Any]


@dataclass
class Outcome:
    exit_code: int
    document: Document  # the run record
    path: Path  # of its Markdown rendering


class _End(Exception):
    """Leaves the loop in a final state."""

    def __init__(self, action: str, reason: str):
        super().__init__(action, reason)
        self.state = _STATES[action]
        self.reason = reason


@dataclass
class _Step:
    """One finished agent step."""

    ok: bool
    final: str
    killed: str | None
    failure: str  # in words, when it is not ok


# --------------------------------------------------------------------------------------------------------------
# Start-up checks


def prepare(
    directory: Path,
    task: str,
    *,
    overlays: list[dict[str, Any]],
    config_file: str | None = None,
    scenario: Scenario | None = None,
    allow_dirty: bool = False,
    say: Callable[[str], None] = lambda _line: None,
    warn: Callable[[str], None] = lambda _line: None,
    progress: Callable[[str], None] = lambda _line: None,
    style: receipt.Style | None = None,
) -> Loop:
    """Check everything that can be checked before an agent costs time or money. Nothing is changed yet."""
    root = gitio.toplevel(directory)
    if root is None:
        raise UsageError("run needs a git work tree, because it verifies a change")
    base = gitio.head(root)
    if base is None:
        raise UsageError("run needs a commit to compare with; commit the current state first")
    if (root / util.STATE_DIR / patch.JOURNAL).exists():
        with verify.exclusive(root, warn):
            pass  # what a crashed experiment left behind would look like uncommitted work

    cfg = config.load(root, config_file, overlays)
    changed = [change.path for change in gitio.changes(root, base)]
    dirty = any(not util.matches_any(cfg.check.exclude, path) for path in changed)
    if dirty and not allow_dirty:
        raise UsageError("the work tree has uncommitted changes; commit or stash them, or pass --allow-dirty")
    protected = [path for path in changed if util.matches_any([CONFIG_NAME, *cfg.check.protected], path)]
    if protected:
        raise UsageError(f"{', '.join(protected)}: a protected file must not have uncommitted changes; commit first")
    if not task.strip():
        raise UsageError("no task; pass --task TEXT or --task-file FILE")

    author = adapters.resolve(cfg.run.author, cfg, scenario)
    reviewer = adapters.resolve(cfg.run.reviewer, cfg, scenario) if cfg.run.review else None
    for adapter in (author, reviewer):
        if adapter is not None and not adapter.available()[0]:
            raise UsageError(f"{adapter.name}: the agent's command was not found on PATH")
    if reviewer is not None and author.family == reviewer.family and not cfg.run.allow_same_family:
        raise UsageError(
            f"author {author.name} is from family {author.family!r}, and so is reviewer {reviewer.name} "
            f"({reviewer.family!r}); choose another vendor, or pass --allow-same-family"
        )
    return Loop(
        root, cfg, task, author, reviewer, base=base, dirty=dirty,
        say=say, warn=warn, progress=progress, style=style or receipt.Style(),
    )  # fmt: skip


# --------------------------------------------------------------------------------------------------------------
# The loop


class Loop:
    """One run, from the first author step to the run record."""

    def __init__(
        self,
        root: Path,
        cfg: Config,
        task: str,
        author: Adapter,
        reviewer: Adapter | None,
        *,
        base: str,
        dirty: bool,
        say: Callable[[str], None],
        warn: Callable[[str], None],
        progress: Callable[[str], None],
        style: receipt.Style,
    ):
        self.root, self.cfg, self.task = root, cfg, task
        self.author, self.reviewer = author, reviewer
        self.base, self._dirty = base, dirty
        self._say, self._warn, self._progress, self._style = say, warn, progress, style
        self._names = max(len(adapter.name) for adapter in (author, reviewer or author))

        self.rounds: list[Document] = []
        self.swaps: list[Document] = []
        self.killed_groups: list[int] = []
        self._fix_fail: dict[str, int] = {}  # how often in a row this author was asked to fix it and did not
        self._open: dict[str, OpenItem] = {}
        self._blockers: dict[str, tuple[Blocker, OpenItem]] = {}  # raised by a reviewer, not known to be fixed
        self._first_file: dict[str, str] = {}  # blocker id -> file it was first reported for
        self._executed: int | None = None  # tests executed, as of the last check that did not lose any
        self._steps = self._agent_steps = self._test_runs = self._peak_rss_kb = 0
        self._line_open = False

    def run(self) -> Outcome:
        """Play the run to its end. Raises BusyError if the workspace or the machine is taken."""
        guard = self.cfg.guard
        count = guard.max_concurrent_runs

        def waiting() -> None:
            self._warn(f"all {util.plural(count, 'run slot')} on this machine in use; waiting")

        with verify.exclusive(self.root, self._warn), slots.run_slot(count, guard.slot_wait_s, waiting=waiting):
            self._start()
            try:
                prompt = prompts.author_first(self.task, self.cfg.check.protected)
                while True:
                    prompt = self._round(prompt)
            except _End as end:
                state, reason, code = end.state, end.reason, _EXIT_CODES[end.state]
            except KeyboardInterrupt:
                state, reason, code = ABORTED, "interrupted", EXIT_SIGINT
            except Terminated:
                state, reason, code = ABORTED, "interrupted", EXIT_SIGTERM
            with util.signals_deferred():
                return self._finish(state, reason, code)

    def _start(self) -> None:
        self.id = util.new_id("run")
        self.folder = util.state_dir(self.root) / "runs" / self.id
        self.folder.mkdir(parents=True)
        self._ledger = ledger.Ledger(self.folder / ledger.FILE_NAME)
        self._created_at, self._started = util.iso_seconds(), time.monotonic()
        self._roles = {"author": _role(self.author), "reviewer": _role(self.reviewer)}
        run, guard = self.cfg.run, self.cfg.guard
        self._limits = {name: run[name] for name in ("max_rounds", "swap_after", "max_swaps", "max_minutes")}
        self._event(
            "run.started",
            {
                "task_sha256": util.sha256_text(self.task),
                "base": self.base,
                "roles": self._roles,
                "config_sha256": self.cfg.sha256,
                "limits": {**self._limits, **{name: guard[name] for name in ("step_timeout_s", "max_rss_mb")}},
            },
        )

    @property
    def _entry(self) -> Document:
        return self.rounds[-1]

    def _event(self, kind: str, data: Document) -> None:
        self._ledger.append(kind, util.without_floats(data), run=self.id)

    def _end(self, action: str, reason: str) -> NoReturn:
        self._record_decision(action, reason, stuck=False)
        raise _End(action, reason)

    def _record_decision(self, action: str, reason: str, *, stuck: bool) -> None:
        self._entry["decision"] = {"action": action, "reason": reason, "stuck": stuck}
        self._event(
            "decision", {"round": len(self.rounds), "action": action, "reason": reason, "fix_fail": self._fix_fail}
        )

    def _time_left(self) -> float:
        """Seconds left in the run. Called before every step, and ends the run when there are none."""
        left: float = self.cfg.run.max_minutes * 60 - (time.monotonic() - self._started)
        if left <= 0:
            self._end("escalate", "time-budget")
        return left

    # ---------------------------------------------------------------------------------------------- one round

    def _round(self, prompt: str) -> str:
        """Play one round. Returns the prompt for the next one, or raises _End."""
        self.rounds.append(
            {
                "round": len(self.rounds) + 1,
                "author": self.author.name,
                "reviewer": self.reviewer.name if self.reviewer else None,
                "steps": [],
                "check": None,
                "review": None,
                "decision": None,
            }
        )
        before = self._digest()
        message = self._write(prompt)
        unchanged = self._digest() == before
        check, document = self._check(message)

        if check.verdict == verify.DONE:
            self._say_check(document, "")
            if self.reviewer is None:
                self._end("done", "gate-only")
            review = self._review(document)
            if review.approved:
                self._end("done", "approved")
            self._note_blockers(review)
            items = {fingerprint: item for fingerprint, (_, item) in self._blockers.items()}
            self._count(items, unseen=set())
            self._say_line("review", f"{self._mark('✘')} reject   {self._labels(items)}", self._reviewer_name())
        else:
            cause = _beyond_the_author(check)
            if cause is not None:
                self._say_check(document, cause)
                self._open = {finding.fingerprint: _item(finding) for finding in check.active("gap")}
                self._end("escalate", f"unproven:{cause}")
            items = _items(check)
            # The reviewer has not seen this state, so whether its blockers are gone is not known.
            pending = {fingerprint: item for fingerprint, (_, item) in self._blockers.items()}
            self._count({**items, **pending}, unseen=set(pending) - set(items))
            self._say_check(document, self._labels(items))
        return self._decide(unchanged)

    def _digest(self) -> str:
        return scope.digest(self.root, self.cfg, self.base)

    def _reviewer_name(self) -> str:
        assert self.reviewer is not None
        return self.reviewer.name

    # ---------------------------------------------------------------------------------------------- agent steps

    def _write(self, prompt: str) -> str:
        """The author's turn. Returns its final message."""
        retries = self.cfg.run.adapter_retries
        attempt = 1
        while True:
            step = self._agent_step(AUTHOR, self.author, prompt, attempt)
            if step.ok:
                fixing = f"fixing {util.plural(len(self._open), 'open item')}   " if self._open else ""
                self._say_line("author", f'{fixing}"{_closing_line(step.final)}"', self.author.name)
                return step.final
            self._say_failure("author", self.author.name, step, attempt, retries)
            if attempt > retries:
                self._end("abort", f"guard:{step.killed}" if step.killed else "adapter-failed")
            attempt += 1

    def _review(self, document: Document) -> Review:
        """The reviewer's turn. It is shown the change and the evidence, and never what the author said."""
        reviewer = self.reviewer
        assert reviewer is not None
        before = self._digest()
        previous = [
            f"- {blocker.id}" + (f" ({blocker.file})" if blocker.file else "") + f": {blocker.summary}"
            for blocker, _ in self._blockers.values()
        ]
        change, summary = change_text(self.root, self.cfg, self.base), _check_summary(document)
        retries = self.cfg.run.adapter_retries
        attempt = 1
        while True:
            prompt = prompts.reviewer(self.task, change, summary, previous, reminder=attempt > 1)
            step = self._agent_step(REVIEWER, reviewer, prompt, attempt)
            review = prompts.parse_review(step.final) if step.ok else None
            if review is not None:
                break
            if step.ok:
                step.failure = "no readable verdict in the reply"
            self._say_failure("review", reviewer.name, step, attempt, retries)
            if attempt > retries:
                self._end("escalate", "review-failed")
            attempt += 1
        if self._digest() != before:
            self._say_line("review", f"{self._mark('✘')} the reviewer changed the workspace", reviewer.name)
            self._end("escalate", "reviewer-modified-workspace")
        if review.approved:
            self._say_line("review", f"{self._mark('✔')} approve", reviewer.name)
            self._blockers = {}
            self._record_review(review)
        return review

    def _agent_step(self, role: str, adapter: Adapter, prompt: str, attempt: int) -> _Step:
        """Run one agent under the supervisor and keep everything it was told and said."""
        left = self._time_left()
        self._steps += 1
        self._agent_steps += 1
        number = self._steps
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", adapter.name).strip("-")
        folder = self.folder / "steps" / f"{number:02d}-{role}-{slug}"
        folder.mkdir(parents=True)
        (folder / "prompt.md").write_text(prompt, encoding="utf-8", errors="backslashreplace")
        self._event(
            "step.started",
            {
                "step": number, "kind": role, "adapter": adapter.name, "family": adapter.family,
                "round": len(self.rounds), "attempt": attempt, "prompt_sha256": util.sha256_file(folder / "prompt.md"),
            },
        )  # fmt: skip
        self._progress(f"{role} {adapter.name} is working")

        request = AgentRequest(role, prompt, self.root, len(self.rounds), folder)
        invocation = adapter.build(request)
        guard = self.cfg.guard
        result = proc.run_supervised(
            invocation.argv,
            cwd=invocation.cwd,
            env={
                **util.base_env(),
                **invocation.env_extra,
                "DONENESS_RUN_ID": self.id,
                "DONENESS_ROLE": role,
                "DONENESS_ROUND": str(len(self.rounds)),
            },
            stdin_bytes=invocation.stdin,
            limits=proc.Limits(
                wall_s=min(guard.step_timeout_s, left),
                idle_s=guard.idle_timeout_s or None,
                max_rss_kb=guard.max_rss_mb * 1024 or None,
                min_free_kb=guard.min_free_mb * 1024 or None,
                max_output_bytes=guard.max_output_mb * 1024 * 1024,
                kill_grace_s=guard.kill_grace_s,
                poll_s=guard.poll_interval_s,
            ),
            stdout_path=folder / "stdout.log",
            stderr_path=folder / "stderr.log",
        )
        stdout = proc.captured(folder / "stdout.log", result, result.stdout_tail).decode("utf-8", "replace")
        stderr = proc.captured(folder / "stderr.log", result, result.stderr_tail).decode("utf-8", "replace")
        parsed = adapter.parse(request, result.exit_code, stdout, stderr)
        ok = parsed.ok and result.killed is None
        (folder / "final.md").write_text(parsed.final_message, encoding="utf-8", errors="backslashreplace")

        self._peak_rss_kb = max(self._peak_rss_kb, result.peak_rss_kb)
        artifacts = {
            name: {
                "path": (folder / file).relative_to(self.folder).as_posix(),
                "sha256": util.sha256_file(folder / file),
            }
            for name, file in (
                ("prompt", "prompt.md"), ("stdout", "stdout.log"), ("stderr", "stderr.log"), ("final", "final.md"),
            )
        }  # fmt: skip
        self._entry["steps"].append(
            {
                "n": number, "kind": role, "adapter": adapter.name, "family": adapter.family, "attempt": attempt,
                "ok": ok, "exit_code": result.exit_code, "killed": result.killed,
                "duration_ms": result.duration_ms, "peak_rss_kb": result.peak_rss_kb,
                "meta": parsed.meta, "artifacts": artifacts,
            }
        )  # fmt: skip
        if result.killed:
            if result.pgid is not None:
                self.killed_groups.append(result.pgid)
            tripped = {"step": number, "reason": result.killed, "observed": result.observed, "limit": result.limit}
            self._event("guard.tripped", tripped)
        self._event(
            "step.finished",
            {
                "step": number, "ok": ok, "exit_code": result.exit_code, "killed": result.killed,
                "duration_ms": result.duration_ms, "peak_rss_kb": result.peak_rss_kb,
                "stdout_sha256": artifacts["stdout"]["sha256"], "final_sha256": artifacts["final"]["sha256"],
            },
        )  # fmt: skip
        if result.killed:
            failure = f"killed  {result.describe_kill()}"
        elif result.exit_code != 0:
            how = f"exit code {result.exit_code}" if result.signal is None else f"signal {result.signal}"
            failure = f"failed  {how}"
        else:
            failure = "failed  the agent reported an error or gave no final message"
        return _Step(ok, parsed.final_message, result.killed, failure)

    # ---------------------------------------------------------------------------------------------- check

    def _check(self, message: str) -> tuple[verify.Check, Document]:
        self._time_left()
        self._steps += 1
        number, round_ = self._steps, len(self.rounds)
        self._event(
            "step.started",
            {
                "step": number, "kind": "check", "adapter": None, "family": None,
                "round": round_, "attempt": 1, "prompt_sha256": None,
            },
        )  # fmt: skip
        self._progress("checking the change")
        options = verify.Options(
            selection=scope.Selection(base=self.base, exact=True),
            claim=Claim(message, "agent") if message.strip() else None,
            agent_turn=True,
        )
        check, document, _ = receipt.issue(
            self.root, self.cfg, options, in_git=True, directory=self.folder / "receipts",
            amend=self._compare_test_counts, progress=self._progress,
        )  # fmt: skip
        self._test_runs += check.test_runs
        peak = check.ctx.baseline.result.peak_rss_kb if check.ctx.baseline else 0
        self._peak_rss_kb = max(self._peak_rss_kb, peak)
        found = receipt.event(check, document)
        self._entry["check"] = found
        self._event(
            "step.finished",
            {
                "step": number, "ok": True, "exit_code": None, "killed": None, "duration_ms": check.duration_ms,
                "peak_rss_kb": peak, "stdout_sha256": None, "final_sha256": None,
            },
        )  # fmt: skip
        self._event("check.finished", {"round": round_, **found})
        return check, document

    def _compare_test_counts(self, check: verify.Check) -> None:
        """R001: an author must not get rid of a failure by getting rid of the test.

        The number to beat is that of the last check that lost no test. Otherwise a deletion would be reported
        once and forgotten in the round after.
        """
        counts = check.ctx.baseline.counts if check.ctx.baseline else None
        if counts is None or counts.total is None:
            return
        current = counts.total - (counts.skipped or 0)
        if self._executed is not None and current < self._executed:
            check.add(
                check.ctx.finding(
                    "R001",
                    f"{util.plural(self._executed, 'test')} ran before, {current} now",
                    key="test-count",
                    evidence={"previous": self._executed, "current": current},
                )
            )
        else:
            self._executed = current

    # ---------------------------------------------------------------------------------------------- decide

    def _note_blockers(self, review: Review) -> None:
        """Take over the reviewer's list. An id keeps the file it was first reported for, and so its identity."""
        rule = rules.RULES["R002"]
        self._blockers = {}
        for blocker in review.blockers:
            file = self._first_file.setdefault(blocker.id, blocker.file or "")
            finding = Finding("R002", rule.severity, blocker.summary, file=file, key=blocker.id)
            message = blocker.summary + (f" ({blocker.evidence})" if blocker.evidence else "")
            item = OpenItem("R002", message, rule.fix_hint, file=file, name=blocker.id)
            self._blockers[finding.fingerprint] = (blocker, item)
        self._record_review(review)

    def _record_review(self, review: Review) -> None:
        blockers = [
            {
                "id": blocker.id, "rule": "R002", "fingerprint": fingerprint, "file": item.file or None,
                "summary": blocker.summary, "evidence": blocker.evidence,
            }
            for fingerprint, (blocker, item) in self._blockers.items()
        ]  # fmt: skip
        verdict = "approve" if review.approved else "reject"
        self._entry["review"] = {"verdict": verdict, "blockers": blockers, "resolved": list(review.resolved)}
        self._event(
            "review.finished",
            {
                "round": len(self.rounds),
                "verdict": verdict,
                "blockers": [{"id": entry["id"], "fingerprint": entry["fingerprint"]} for entry in blockers],
                "resolved": list(review.resolved),
            },
        )

    def _count(self, items: dict[str, OpenItem], *, unseen: set[str]) -> None:
        """Update what is open and how often the author has failed to fix it.

        An item that was open before has now survived one more attempt; a new one starts at zero. For ``unseen``
        items nobody looked, so their count stays.
        """
        self._fix_fail = {
            fingerprint: self._fix_fail[fingerprint] + (fingerprint not in unseen)
            if fingerprint in self._fix_fail
            else 0
            for fingerprint in items
        }
        self._open = items

    def _decide(self, unchanged: bool) -> str:
        """What happens after a round that did not end the run: fix, swap or escalate."""
        run = self.cfg.run
        worst = max(self._fix_fail.values(), default=0)
        recurring = worst >= run.swap_after
        no_progress = len(self.rounds) >= 2 and unchanged
        if len(self.rounds) >= run.max_rounds:
            self._end("escalate", "max-rounds")
        if time.monotonic() - self._started >= run.max_minutes * 60:
            self._end("escalate", "time-budget")
        items = list(self._open.values())
        if not recurring and not no_progress:
            self._record_decision("fix", "open-items", stuck=False)
            return prompts.author_fix(self.task, items, self.cfg.check.protected)

        reason = "recurring-blocker" if recurring else "no-progress"
        if self.reviewer is None or len(self.swaps) >= run.max_swaps:
            self._record_decision("escalate", reason, stuck=True)
            raise _End("escalate", reason)
        self._record_decision("swap", reason, stuck=True)
        self._swap(reason, worst)
        return prompts.author_fix(self.task, items, self.cfg.check.protected, max(worst, 1))

    def _swap(self, reason: str, worst: int) -> None:
        assert self.reviewer is not None
        stuck = [fingerprint for fingerprint, count in self._fix_fail.items() if count == worst]
        self.author, self.reviewer = self.reviewer, self.author
        entry = {"round": len(self.rounds), "author": self.author.name, "reviewer": self.reviewer.name}
        self.swaps.append({**entry, "reason": reason, "fingerprints": stuck})
        self._event("swap", {**entry, "fingerprints": stuck})
        self._fix_fail = dict.fromkeys(self._open, 0)  # the new author gets as many attempts as the old one
        what = f"could not fix {_label(self._open[stuck[0]], short=True)} in {util.plural(worst, 'attempt')}"
        if reason == "no-progress":
            what = "changed nothing"
        names = f"{self.author.name} now writes, {self.reviewer.name} reviews"
        self._say(f"{'':<9}{self._mark('⇄')} swap   {self.reviewer.name} {what} → {names}")

    # ---------------------------------------------------------------------------------------------- the end

    def _finish(self, state: str, reason: str, code: int) -> Outcome:
        """Write the run record, seal both ledgers with it, and say how it went."""
        duration_ms = int((time.monotonic() - self._started) * 1000)
        if self.rounds and self._entry["decision"] is None:
            self._record_decision("abort", reason, stuck=False)
        if state == DONE:
            self._open = {}
        families = {role["family"] if role else None for role in self._roles.values()}
        document: Document = {
            "schema": receipt.RUN_SCHEMA,
            "id": self.id,
            "created_at": self._created_at,
            "finished_at": util.iso_seconds(),
            "tool": receipt.tool_info(),
            "task": {"sha256": util.sha256_text(self.task), "excerpt": util.one_line(self.task, 280)},
            "base": {"head": self.base, "dirty": self._dirty},
            "config": {"sha256": self.cfg.sha256, **self._limits},
            "roles": {
                **self._roles,
                "independence": "none" if None in families else "cross-family" if len(families) == 2 else "same-family",
            },
            "rounds": self.rounds,
            "swaps": self.swaps,
            "outcome": {
                "state": state,
                "reason": reason,
                "rounds": len(self.rounds),
                "exit_code": code,
                "open": [
                    {
                        "fingerprint": fingerprint,
                        "rule": item.rule,
                        "file": item.file or None,
                        "line": item.line,
                        "symbol": item.symbol or None,
                        "message": item.message,
                    }
                    for fingerprint, item in self._open.items()
                ],
            },
            "totals": {
                "duration_ms": duration_ms,
                "agent_steps": self._agent_steps,
                "test_runs": self._test_runs,
                "peak_rss_kb": self._peak_rss_kb,
                "guard_trips": len([s for entry in self.rounds for s in entry["steps"] if s["killed"]]),
            },
            "ledger": {"path": ledger.FILE_NAME, "events": self._ledger.count, "head": self._ledger.head},
        }  # fmt: skip
        document = receipt.seal(receipt.redacted(util.without_floats(document), util.Redactor(self.root)))
        path = receipt.save(document, self.folder, "RUN", as_markdown(document, self.folder))
        ending = {
            "state": state, "reason": reason, "rounds": len(self.rounds), "exit_code": code,
            "record": document["integrity"]["digest"],
        }  # fmt: skip
        self._event("run.finished", ending)
        head = {"ledger_head": self._ledger.head, "ledger_events": self._ledger.count}
        ledger.workspace_ledger(self.root).append("run.finished", {**ending, **head}, run=self.id)

        self._say("")
        self._say(final_line(document, self._style))
        if state == ESCALATED:
            self._say("")
            self._say("\n".join(brief(document)))
        return Outcome(code, document, path)

    # ---------------------------------------------------------------------------------------------- output

    def _mark(self, marker: str) -> str:
        return self._style(marker, marker)

    def _say_line(self, kind: str, text: str, name: str) -> None:
        opened = len(self._entry["steps"]) == 1 and kind == "author"
        head = f"round {len(self.rounds)}" if opened else ""
        self._say(f"{head:<9}{kind:<6} {name:<{self._names}}   {text}")

    def _say_failure(self, kind: str, name: str, step: _Step, attempt: int, retries: int) -> None:
        ending = f"retry {attempt} of {retries}" if attempt <= retries else "no retries left"
        self._say_line(kind, f"{self._mark('✘')} {step.failure}     {ending}", name)

    def _say_check(self, document: Document, text: str) -> None:
        verdict = document["summary"]["verdict"]
        if verdict == verify.DONE:
            counts = (document["evidence"]["exec"] or {}).get("tests") or {}
            tests = util.plural(counts["total"], "test") if counts.get("total") is not None else "tests pass"
            warnings = document["summary"]["warn"]
            parts = (tests, receipt.placebo_phrase(document), util.plural(warnings, "warning") if warnings else "")
            text = " · ".join(filter(None, parts))
        word = f"{receipt.VERDICT_WORDS[verdict]:<8}"
        self._say(f"{'':<9}{'check':<6} {self._style(word, verdict)}   {text}")

    def _labels(self, items: dict[str, OpenItem]) -> str:
        """The open items in a few words, and how often the worst of them has survived a fix."""
        labels = [_label(item) for item in items.values()]
        more = f" · {len(labels) - _MAX_LABELS} more" if len(labels) > _MAX_LABELS else ""
        worst = max((self._fix_fail[fingerprint] for fingerprint in items), default=0)
        again = f"     same blocker · fix {worst} of {self.cfg.run.swap_after}" if worst else ""
        return " · ".join(labels[:_MAX_LABELS]) + more + again


def _role(adapter: Adapter | None) -> Document | None:
    return {"adapter": adapter.name, "family": adapter.family, "model": adapter.model} if adapter else None


def _closing_line(message: str) -> str:
    """The line that sums up an agent's reply: the last one that starts with "DONE:", else its beginning."""
    closing = [line for line in message.splitlines() if line.strip().startswith("DONE:")]
    return util.one_line(closing[-1] if closing else message, 90)


# --------------------------------------------------------------------------------------------------------------
# Open items


def _item(finding: Finding) -> OpenItem:
    return OpenItem(
        finding.rule,
        finding.message,
        rules.RULES[finding.rule].fix_hint,
        file=finding.file,
        line=finding.line,
        symbol=finding.symbol,
    )


def _items(check: verify.Check) -> dict[str, OpenItem]:
    """What the author has to fix: everything that blocks, and the gaps it can close by itself."""
    found = [*check.active("block"), *(f for f in check.active("gap") if f.rule in rules.FIXABLE_GAPS)]
    items = {finding.fingerprint: _item(finding) for finding in found}
    if not items:
        nothing = OpenItem("no-changes", "Nothing in the workspace has changed yet.", "Make the change.")
        items[util.sha256_text("no-changes")[:16]] = nothing
    return items


def _beyond_the_author(check: verify.Check) -> str | None:
    """Why no edit by the author can turn this verdict into DONE, or None."""
    if check.verdict == verify.NOT_DONE:
        return None
    gap = next((finding.rule for finding in check.active("gap") if finding.rule not in rules.FIXABLE_GAPS), None)
    broken = next((gate.gate for gate in check.gates if gate.error is not None), None)
    return gap or (f"{broken}-gate-error" if broken else None)


def _label(item: OpenItem, *, short: bool = False) -> str:
    """For example ``P001 parse_invoice hollow``."""
    rule = rules.RULES.get(item.rule)
    subject = item.name or item.symbol.rpartition(".")[2] or item.file
    name = rule.name if rule and not short and (rule.gate == "placebo" or not subject) else ""
    return " ".join(filter(None, (item.rule, subject, name)))


# --------------------------------------------------------------------------------------------------------------
# What the reviewer is shown


def _new_file(root: Path, path: str) -> str:
    """An untracked file, written the way git writes an added one."""
    data = util.read_bytes(root / path) or b""
    head = f"diff --git a/{path} b/{path}\nnew file\n"
    if b"\0" in data[:8000]:
        return f"{head}Binary file, {len(data)} bytes\n"
    lines = data.decode("utf-8", "replace").splitlines()
    return f"{head}--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)


def change_text(root: Path, cfg: Config, base: str) -> str:
    """The change as a patch, or as a list of files when the patch would be too long to read in a prompt."""
    changes = [change for change in gitio.changes(root, base) if not util.matches_any(cfg.check.exclude, change.path)]
    limit = cfg.run.diff_max_kb * 1024
    untracked = set(gitio.untracked(root))
    if len(changes) <= _MAX_DIFF_FILES:
        tracked = [change.path for change in changes if change.path not in untracked]
        text = gitio.diff_text(root, base, tracked).decode("utf-8", "replace") if tracked else ""
        text += "".join(_new_file(root, change.path) for change in changes if change.path in untracked)
        if len(text.encode("utf-8", "replace")) <= limit:
            return text
    listing = []
    for change in changes:
        lines = len((util.read_bytes(root / change.path) or b"").splitlines())
        listing.append(f"{change.status:<9} {change.path}" + (f" ({util.plural(lines, 'line')})" if lines else ""))
    head = f"The change is larger than {cfg.run.diff_max_kb} kB. Read these files in the working directory:"
    return "\n".join([head, *listing])


def _check_summary(document: Document) -> str:
    """The verdict, the test counts, the placebo statistics, and every warning."""
    lines = [receipt.verdict_line(document), receipt.tests_phrase(document), receipt.placebo_phrase(document)]
    for finding in document["findings"]:
        if finding["severity"] == "warn" and not finding["waived"]:
            what = util.located(finding["message"], finding["file"], finding["line"], finding["symbol"])
            lines.append(f"warning {finding['rule']} {what}")
    return "\n".join(filter(None, lines))


# --------------------------------------------------------------------------------------------------------------
# Renderings of a run record


def _duration(milliseconds: int) -> str:
    seconds = milliseconds / 1000
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m {rest:02d}s"


def final_line(document: Document, style: receipt.Style | None = None) -> str:
    style = style or receipt.Style()
    outcome, totals = document["outcome"], document["totals"]
    rounds = util.plural(outcome["rounds"], "round")
    colour = {DONE: verify.DONE, ESCALATED: verify.UNPROVEN, ABORTED: verify.NOT_DONE}[outcome["state"]]
    head = style(outcome["state"], colour)
    head += f" in {rounds}" if outcome["state"] == DONE else f" after {rounds}: {outcome['reason']}"
    trips, swaps = totals["guard_trips"], len(document["swaps"])
    parts = [head, util.plural(trips, "guardrail trip")] if trips else [head]
    parts += [util.plural(swaps, "swap")] if swaps or not trips else []
    return " · ".join([*parts, util.plural(totals["agent_steps"], "agent step"), _duration(totals["duration_ms"])])


def brief(document: Document) -> list[str]:
    """What a person needs in order to take over: what is open, who tried what, and where to look."""
    lines = ["  a person is needed"]
    still_open = document["outcome"]["open"]
    if still_open:
        lines += ["", "  still open"]
    for item in still_open:
        lines.append(f"    {item['rule']}  {util.located(item['message'], item['file'], item['line'], item['symbol'])}")
    lines += ["", "  who tried what"]
    for entry in document["rounds"]:
        lines.append(f"    round {entry['round']}  {_round_summary(entry)}")
    checked = [entry["check"]["receipt_id"] for entry in document["rounds"] if entry["check"]]
    if checked:
        folder = f"{util.STATE_DIR}/runs/{document['id']}"
        lines += ["", f"  last receipt  {folder}/receipts/{checked[-1]}.md"]
    return lines


def _round_summary(entry: Document) -> str:
    trips = [step for step in entry["steps"] if not step["ok"]]
    parts = [f"{entry['author']} wrote"]
    parts += [f"{step['kind']} step {step['killed'] or 'failed'}" for step in trips]
    if entry["check"]:
        still_open = len(entry["check"]["open"])
        parts.append(receipt.VERDICT_WORDS[entry["check"]["verdict"]] + (f" ({still_open} open)" if still_open else ""))
    if entry["review"]:
        named = ", ".join(blocker["id"] for blocker in entry["review"]["blockers"])
        parts.append(f"{entry['reviewer']}: {entry['review']['verdict']}" + (f" ({named})" if named else ""))
    decision = entry["decision"]
    if decision and decision["action"] in ("swap", "escalate", "abort"):
        parts.append(f"{decision['action']} ({decision['reason']})")
    return " · ".join(parts)


def as_markdown(document: Document, folder: Path) -> str:
    """``RUN.md``: one screen about the run, then the last receipt."""
    outcome, roles = document["outcome"], document["roles"]
    reviewer = f" · reviewer `{roles['reviewer']['adapter']}`" if roles["reviewer"] else ""
    rows = [
        ("Outcome", f"**{final_line(document)}**"),
        ("Task", util.one_line(document["task"]["excerpt"], 280).replace("|", "\\|")),
        ("Roles", f"author `{roles['author']['adapter']}`{reviewer} · {roles['independence']}"),
        ("Base", f"`{document['base']['head'][:12]}`" + (" (dirty)" if document["base"]["dirty"] else "")),
        ("Record", f"`{document['id']}` · sha256 `{document['integrity']['digest'][:16]}…`"),
    ]
    lines = [f"# doneness run — {outcome['state']}", "", "| | |", "|---|---|"]
    lines += [f"| {name} | {text} |" for name, text in rows]
    lines += ["", "## Rounds", ""]
    lines += [f"- **Round {entry['round']}** — {_round_summary(entry)}" for entry in document["rounds"]]
    if outcome["open"]:
        lines += ["", "## Still open", ""]
        for item in outcome["open"]:
            place = f"{item['file']}:{item['line']}" if item["file"] and item["line"] else item["file"]
            subject = " ".join(f"`{part}`" for part in (place, item["symbol"]) if part)
            lines.append(f"- **{item['rule']}** {subject + ' — ' if subject else ''}{item['message']}")
    checked = [entry["check"]["receipt_id"] for entry in document["rounds"] if entry["check"]]
    if checked:
        text = util.read_bytes(folder / "receipts" / f"{checked[-1]}.md")
        if text is not None:
            lines += ["", "---", "", text.decode("utf-8", "replace").rstrip("\n")]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------------------------------------------
# Reading a run's ledger: `status` and `log`


def find_run(root: Path, run_id: str | None) -> Path:
    """The folder of a run; without an id, that of the latest."""
    runs = root / util.STATE_DIR / "runs"
    if run_id is None:
        found = sorted(runs.glob("run_*"))  # the id starts with the time
        if not found:
            raise UsageError("there is no run here yet")
        return found[-1]
    if not re.fullmatch(r"run_\w+", run_id) or not (runs / run_id).is_dir():
        raise UsageError(f"no such run: {run_id}")
    return runs / run_id


def status(root: Path, run_id: str | None) -> Document:
    """The state of a run, read from its ledger, so that it works while the run is going on."""
    folder = find_run(root, run_id)
    events = ledger.audit(folder / ledger.FILE_NAME).events
    if not events:
        raise UsageError(f"{folder.name} has not started")
    by_kind: dict[str, Document] = {event["type"]: event["data"] for event in events}  # the last of each kind
    started, finished = events[0]["data"], by_kind.get("run.finished")
    roles = {name: (started["roles"][name] or {}).get("adapter") for name in ("author", "reviewer")}
    roles |= {name: by_kind["swap"][name] for name in roles} if "swap" in by_kind else {}
    if finished:
        state, reason = finished["state"], finished["reason"]
    else:
        lock = slots.FileLock(util.state_dir(root) / "lock")
        alone = lock.acquire()
        lock.release()
        # Nobody holds the workspace, and yet there is no ending: the process died.
        state, reason = ("DIED", "no outcome was recorded") if alone else ("RUNNING", None)
    last = util.utc_now().isoformat() if state == "RUNNING" else events[-1]["ts"]
    elapsed = datetime.datetime.fromisoformat(last) - datetime.datetime.fromisoformat(events[0]["ts"])
    checked = by_kind.get("check.finished")
    return {
        "id": folder.name,
        "state": state,
        "reason": reason,
        "round": max((event["data"].get("round", 0) for event in events), default=0),
        "author": roles["author"],
        "reviewer": roles["reviewer"],
        "swaps": sum(event["type"] == "swap" for event in events),
        "last_verdict": checked["verdict"] if checked else None,
        "open": len(checked["open"]) if checked else None,
        "elapsed_ms": int(elapsed.total_seconds() * 1000),
    }


def status_lines(found: Document) -> list[str]:
    verdict = receipt.VERDICT_WORDS[found["last_verdict"]] if found["last_verdict"] else "none yet"
    if found["open"]:
        verdict += f" · {found['open']} open"
    rows = (
        ("run", found["id"]),
        ("state", found["state"] + (f" ({found['reason']})" if found["reason"] else "")),
        ("round", str(found["round"]) + (f" · {util.plural(found['swaps'], 'swap')}" if found["swaps"] else "")),
        ("author", found["author"]),
        ("reviewer", found["reviewer"] or "none"),
        ("last check", verdict),
        ("elapsed", _duration(found["elapsed_ms"])),
    )
    return [f"{name:<11} {value}" for name, value in rows]


def _describe(kind: str, data: Document) -> str:
    """One event in words. Falls back to its data, so that nothing is ever hidden."""
    if kind == "run.started":
        names = [f"{name} {role['adapter']}" for name, role in data["roles"].items() if role]
        return " · ".join([*names, f"base {data['base'][:7]}"])
    if kind == "step.started":
        return f"step {data['step']} · round {data['round']} · {data['kind']} {data['adapter'] or ''}".rstrip()
    if kind == "step.finished":
        how = "ok" if data["ok"] else data["killed"] or f"failed, exit code {data['exit_code']}"
        return f"step {data['step']} · {how} · {_duration(data['duration_ms'])}"
    if kind == "guard.tripped":
        return f"step {data['step']} · {data['reason']} · {data['observed']} over {data['limit']}"
    if kind == "check.finished":
        return f"round {data['round']} · {data['verdict']} · {len(data['open'])} open · {data['receipt_id']}"
    if kind == "review.finished":
        named = ", ".join(blocker["id"] for blocker in data["blockers"])
        return f"round {data['round']} · {data['verdict']}" + (f" · {named}" if named else "")
    if kind == "decision":
        return f"round {data['round']} · {data['action']} · {data['reason']}"
    if kind == "swap":
        return f"round {data['round']} · {data['author']} now writes, {data['reviewer']} reviews"
    if kind == "run.finished":
        return f"{data['state']} · {data['reason']} · {util.plural(data['rounds'], 'round')}"
    return json.dumps(data, ensure_ascii=False)


def describe_event(event: Document) -> str:
    return f"{event['ts'][11:19]}  {event['seq']:>3}  {event['type']:<17} {_describe(event['type'], event['data'])}"
