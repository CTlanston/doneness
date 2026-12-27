"""The gate as an agent's own Stop hook: ``doneness check --hook stop``.

Claude Code and Codex CLI share the contract. A JSON object arrives on stdin; the answer is one JSON object on
stdout and exit code 0. ``{}`` lets the agent stop. ``{"decision": "block", "reason": …}`` makes it go on, with the
reason as its next instruction.

An agent may commit its work before it stops, so a clean tree does not mean that nothing happened. The hook
therefore remembers the commit up to which everything has been judged, and checks the work tree against that.
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any

import doneness
from doneness import config, gitio, ledger, scope, util, verify
from doneness.config import Config
from doneness.errors import BusyError, DeadlineReached, DonenessError, UsageError
from doneness.gates import Claim, claims

STATE_FILE = "hook_state.json"
_MAX_ITEMS = 20
_MAX_SESSIONS = 50
_BROKEN = 1  # the agent carries on; exit code 2 would read as "blocked"

State = dict[str, Any]


# --------------------------------------------------------------------------------------------------------------
# What the hook remembers between calls


def _read_state(root: Path) -> State:
    data = util.read_bytes(root / util.STATE_DIR / STATE_FILE)
    try:
        state = json.loads(data) if data else {}
    except ValueError:
        state = {}
    if not isinstance(state, dict) or not isinstance(state.get("sessions", {}), dict):
        state = {}
    return {"v": 1, "sessions": {}, **state}


def _write_state(root: Path, state: State) -> None:
    recent = dict(list(state["sessions"].items())[-_MAX_SESSIONS:])
    text = json.dumps({**state, "sessions": recent}, indent=2)
    util.atomic_write(util.state_dir(root) / STATE_FILE, text + "\n")


def record_baseline(root: Path) -> None:
    """Remember the current commit, so that the hook also covers work that the agent commits before its first stop.

    ``fresh`` lasts until the hook first lets an agent stop. See ``_after_setup``.
    """
    head = gitio.head(root)
    if head is not None:
        _write_state(root, {**_read_state(root), "last_head": head, "fresh": True})


def _blocks_so_far(state: State, session: str, payload: State) -> int:
    """How often this session was blocked since its agent last stopped by itself."""
    entry = state["sessions"].get(session)
    counted = entry.get("blocks") if isinstance(entry, dict) else None
    return counted if payload.get("stop_hook_active") is True and isinstance(counted, int) else 0


def _is_answered(state: State, digest: str, judge: str, said: list[str]) -> bool:
    """True when the stored answer is good for this stop too: same files, same judge, and nothing new in the message.

    An agent that takes back what was held against it has corrected its claim, and that deserves a new look. One that
    only says less than before does not. Otherwise every question about finished work would cost a test run.
    """

    def remembered(name: str) -> set[str]:
        value = state.get(name)
        return set(map(str, value)) if isinstance(value, list) else set()

    unchanged = (state.get("last_digest"), state.get("last_judge")) == (digest, judge)
    return unchanged and remembered("last_objections") <= set(said) <= remembered("last_said")


def _pick_base(root: Path, state: State, head: str, max_commits: int) -> str:
    """The last judged commit, if the current one follows closely from it; else the current one.

    A long distance means history from elsewhere, such as a pull or a merge, which is not the agent's work.
    """
    last = state.get("last_head")
    if not isinstance(last, str) or last == head or gitio.resolve(root, last) is None:
        return head
    distance = gitio.commits_since(root, last)
    return last if distance is not None and distance <= max_commits else head


def _after_setup(root: Path, state: State, base: str) -> str:
    """Right after ``doneness init``, start at the commit in which somebody added the config file.

    Otherwise the hook would begin by blaming the agent for it. A commit that also contains code is not skipped,
    because the agent may have made it.
    """
    added = gitio.commit_that_added(root, config.CONFIG_NAME, base) if state.get("fresh") else None
    if added is None or any(scope.language(path) for path in gitio.files_of_commit(root, added)):
        return base
    return added


# --------------------------------------------------------------------------------------------------------------
# Answers


def _allow(note: str | None = None) -> int:
    if note:
        print(f"doneness: {note}", file=sys.stderr)
    print("{}")
    return 0


def _block(reason: str) -> int:
    print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=True))
    return 0


def _reason(check: verify.Check, path: Path | None) -> str:
    """The agent's next instruction: what is wrong, and what to do about each item. Empty if there is nothing to do."""
    from doneness import receipt, rules

    if check.verdict == verify.NOT_DONE:
        found, noun = check.active("block"), "blocking finding"
    else:
        # Retrying alone may never resolve P003 gaps such as a time limit, missing parser or inconclusive probe.
        found, noun = [finding for finding in check.active("gap") if finding.rule != "P003"], "gap"
    if not found:
        return ""
    word = receipt.VERDICT_WORDS[check.verdict]
    lines = [f"doneness: {word} — {util.plural(len(found), noun)}. Fix these, then finish again."]
    for number, finding in enumerate(found[:_MAX_ITEMS], start=1):
        what = util.located(finding.message, finding.file, finding.line, finding.symbol)
        lines.append(f"{number}. {finding.rule} {what}")
        lines.append(f"   {rules.RULES[finding.rule].fix_hint}")
    if len(found) > _MAX_ITEMS:
        lines.append(f"… and {len(found) - _MAX_ITEMS} more.")
    if path is not None:
        lines.append(f"Receipt: {path.relative_to(check.ctx.root).as_posix()}")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------------------------
# The hook


def _payload() -> State:
    """The JSON object on stdin. Missing or unreadable input is an empty one."""
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        value = json.loads(sys.stdin.read())
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def stop(directory: str | None, config_file: str | None, flags: dict[str, Any]) -> int:
    """Answer one Stop event. Returns the exit code: 0, or 1 when the hook itself is broken."""
    started = time.monotonic()
    if os.environ.get("DONENESS_RUN_ID"):
        return _allow()  # `doneness run` started this agent and does the checking itself
    try:
        payload = _payload()
        given = payload.get("cwd")
        where = directory or (given if isinstance(given, str) else None) or "."
        return _answer(Path(where), config_file, flags, payload, started)
    except BusyError:
        return _allow()
    except DonenessError as exc:
        print(f"doneness: {exc}", file=sys.stderr)
        return _BROKEN
    except Exception:
        traceback.print_exc()
        return _BROKEN


def _configure(
    root: Path, config_file: str | None, flags: dict[str, Any], options: verify.Options
) -> tuple[Config, str | None]:
    """The governing config with the hook's own, tighter probe limits. An explicit flag still wins."""
    cfg, _ = verify.governing_config(root, options, [flags], config_file=config_file, in_git=True)
    limits = {"max_functions": cfg.hook.max_functions, "budget_s": cfg.hook.budget_s}
    overlays = [{"check": {"placebo": limits}}, flags]
    return verify.governing_config(root, options, overlays, config_file=config_file, in_git=True)


def _answer(directory: Path, config_file: str | None, flags: dict[str, Any], payload: State, started: float) -> int:
    if not directory.is_dir():
        raise UsageError(f"no such directory: {directory}")
    root = gitio.toplevel(directory)
    head = gitio.head(root) if root is not None else None
    if root is None or head is None:
        return _allow("nothing to compare with; the hook needs a git work tree with a commit")
    state = _read_state(root)

    def allow(note: str | None = None) -> int:
        state.pop("fresh", None)
        _write_state(root, {**state, "last_head": head})
        return _allow(note)

    try:
        max_commits = config.load(root, config_file, [flags]).hook.max_commits
    except DonenessError:
        max_commits = config.DEFAULTS["hook"]["max_commits"]  # if it matters, _configure reports it
    base = _after_setup(root, state, _pick_base(root, state, head, max_commits))
    if not gitio.changes(root, base):  # the common case: the agent only answered a question
        return _allow() if state.get("last_head") == head else allow()

    message = payload.get("last_assistant_message")
    claim = Claim(message, "hook") if isinstance(message, str) and message.strip() else None
    options = verify.Options(selection=scope.Selection(base=base, exact=True), claim=claim, agent_turn=True)
    cfg, notice = _configure(root, config_file, flags, options)
    digest = scope.digest(root, cfg, base)
    if digest == scope.EMPTY_DIGEST:  # only files that check.exclude hides
        return allow()

    session = str(payload.get("session_id") or "")
    blocks = _blocks_so_far(state, session, payload)
    state["sessions"].pop(session, None)  # put back at the end, so that the oldest sessions are dropped first
    state["sessions"][session] = {"blocks": blocks}
    if blocks >= cfg.hook.max_blocks:
        return allow(f"blocked this session {util.plural(blocks, 'time')} already; letting the agent stop")

    judge = f"{doneness.__version__} {cfg.sha256}"
    said = [str(statement) for statement in claims.statements(claim.text, root)] if claim else []
    if not _is_answered(state, digest, judge, said):
        try:
            with util.deadline(max(cfg.hook.timeout_s - (time.monotonic() - started), 0.1)):
                answer = _check(root, cfg, options, notice)
        except DeadlineReached:
            return allow(f"no verdict within {cfg.hook.timeout_s} s (hook.timeout_s), so none is given")
        state |= {"last_digest": digest, "last_judge": judge, "last_said": said, **answer}

    verdict, reason = state["last_verdict"], state["last_reason"]
    if verdict == verify.DONE:
        return allow()
    if verdict == verify.UNPROVEN and not (cfg.hook.block_on_unproven and reason):
        return allow(state["last_summary"])
    state["sessions"][session] = {"blocks": blocks + 1}
    # The baseline stays where it is, so that the fix is judged together with what it fixes.
    _write_state(root, {**state, "last_head": base})
    return _block(reason)


def _check(root: Path, cfg: Config, options: verify.Options, notice: str | None) -> State:
    """Run the gate. Returns what to remember of it."""
    from doneness import receipt

    def warn(message: str) -> None:
        print(f"doneness: {message}", file=sys.stderr)

    with verify.exclusive(root, warn):
        check, document, path = receipt.issue(
            root, cfg, options, in_git=True, directory=root / util.STATE_DIR / "receipts",
            notices=[notice] if notice else [],
        )  # fmt: skip
        ledger.workspace_ledger(root).append("check.finished", receipt.event(check, document))
    against = [*check.active("block"), *check.active("gap")]
    return {
        "last_verdict": check.verdict,
        "last_reason": _reason(check, path),  # for the agent
        "last_summary": receipt.verdict_line(document),  # for people
        # What the verdict holds against the message itself, in the words of claims.Statement.
        "last_objections": [f"{finding.rule} {finding.key}" for finding in against if finding.gate == "claims"],
    }
