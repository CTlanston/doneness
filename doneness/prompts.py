"""What the agents are told, and how the reviewer's answer is read."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from doneness import util

_AUTHOR_FIRST = """\
You are the author for this task. Work in the current directory.

TASK
{task}

RULES
- Make the change, and add or update tests that would fail if the change were wrong.
- Run the tests yourself before you finish.
- Do not edit: {protected}.
- After you stop, your work is verified mechanically: stubbed functions, tests that cannot fail,
  code that no test executes, and modules that nothing imports are all detected.

When you are finished, end your reply with one line that starts with "DONE:" followed by a short,
factual summary of what you changed and how you verified it.
"""

_AUTHOR_FIX = """\
You are the author for this task. Work in the current directory. The previous attempt was checked
and is not done yet.

TASK
{task}

STILL OPEN ({count})
{items}

RULES
- Fix the cause of each item. If an item is about a test, make that test able to fail.
- Do not delete, skip or weaken tests. Do not add "doneness: allow" comments. Do not edit: {protected}.
- Run the tests yourself before you finish.
{swap_note}
End your reply with one line that starts with "DONE:" and a short, factual summary.
"""

_SWAP_NOTE = (
    "Another agent attempted these fixes {times} without success. Its changes are in the working tree; "
    "re-read the code before deciding what to keep.\n"
)

_REVIEWER = """\
You are an independent reviewer. A different model wrote this change. Do not modify any file.

TASK THE AUTHOR WAS GIVEN
{task}

THE CHANGE
{diff}

MECHANICAL VERIFICATION (already passed)
{check_summary}

PREVIOUSLY REPORTED BLOCKERS
{previous}

Decide whether you would merge this change for this task. Look for requirements it does not meet,
behaviour special-cased to satisfy the tests, edge cases the task implies but the change ignores,
and anything unsafe. Ignore style.

Explain your reasoning, then finish with exactly one fenced block:

```doneness-review
{{"verdict": "approve or reject",
 "blockers": [{{"id": "kebab-case-id", "file": "path or null", "summary": "one sentence",
               "evidence": "how to see it"}}],
 "resolved": ["ids of previously reported blockers that are now fixed"]}}
```

Reuse the same id for a blocker you reported before. A "reject" needs at least one blocker.
"""

_REMINDER = """
Your previous reply did not end with a valid doneness-review block, so it could not be read. Reply again,
and finish with exactly one fenced block in the format above.
"""


def _fill(template: str, **values: str) -> str:
    """Fill ``{name}`` in one pass, so that braces inside a task or a diff are never interpreted."""

    def replace(match: re.Match[str]) -> str:
        token = match.group()
        return token[0] if token in ("{{", "}}") else values[token[1:-1]]

    return re.sub(r"\{\{|\}\}|\{\w+\}", replace, template)


@dataclass(frozen=True)
class OpenItem:
    """Something that keeps the change from being done, as shown to the agent that has to fix it."""

    rule: str
    message: str
    fix_hint: str
    file: str = ""
    line: int | None = None
    symbol: str = ""
    name: str = ""  # a reviewer's own id for it

    def render(self, number: int) -> str:
        what = util.located(self.message, self.file, self.line, self.symbol)
        return f"{number}. [{self.rule}] {what}\n   {self.fix_hint}"


def author_first(task: str, protected: Iterable[str]) -> str:
    return _fill(_AUTHOR_FIRST, task=task.strip(), protected=", ".join(protected))


def author_fix(task: str, items: list[OpenItem], protected: Iterable[str], failed_attempts: int = 0) -> str:
    """The fix prompt. ``failed_attempts`` is set after a swap: how often the other agent tried."""
    return _fill(
        _AUTHOR_FIX,
        task=task.strip(),
        count=str(len(items)),
        items="\n".join(item.render(number) for number, item in enumerate(items, start=1)),
        protected=", ".join(protected),
        swap_note=_SWAP_NOTE.format(times=util.plural(failed_attempts, "time")) if failed_attempts else "",
    )


def reviewer(task: str, diff: str, check_summary: str, previous: list[str], *, reminder: bool = False) -> str:
    """The review prompt. The author's own message is deliberately not a parameter."""
    text = _fill(
        _REVIEWER,
        task=task.strip(),
        diff=diff.strip(),
        check_summary=check_summary.strip(),
        previous="\n".join(previous) or "none",
    )
    return text + (_REMINDER if reminder else "")


# --------------------------------------------------------------------------------------------------------------
# The reviewer's answer


@dataclass(frozen=True)
class Blocker:
    id: str
    summary: str
    file: str | None = None
    evidence: str = ""


@dataclass(frozen=True)
class Review:
    approved: bool
    blockers: tuple[Blocker, ...] = ()
    resolved: tuple[str, ...] = field(default=())


_FENCE = re.compile(r"^(`{3,}|~{3,})[ \t]*([^\n`]*)\n(.*?)^\1[ \t]*$", re.MULTILINE | re.DOTALL)
_REVIEW_FENCE = "doneness-review"


def _verdict_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) and "verdict" in value else None


def _find_verdict(text: str) -> dict[str, Any] | None:
    fences = [(match.group(2).strip(), match.group(3)) for match in _FENCE.finditer(text)]
    meant = [body for info, body in fences if info == _REVIEW_FENCE]
    if meant:
        # If the block that is meant to be the answer is broken, do not guess from a draft further up.
        return _verdict_object(meant[-1])
    for _, body in reversed(fences):
        found = _verdict_object(body)
        if found is not None:
            return found
    decoder = json.JSONDecoder()
    for start in sorted((match.start() for match in re.finditer(r"\{", text)), reverse=True):
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(value, dict) and "verdict" in value:
            return value
    return None


def kebab(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower())[:48].strip("-")


def _blocker(entry: Any) -> Blocker | None:
    if not isinstance(entry, dict) or not isinstance(entry.get("summary"), str) or not entry["summary"].strip():
        return None
    summary = util.one_line(entry["summary"], 400)
    given = entry.get("id")
    identity = kebab(given) if isinstance(given, str) else ""
    given = entry.get("file")
    path = given.strip().removeprefix("./") if isinstance(given, str) else ""
    return Blocker(
        id=identity or kebab(" ".join(summary.split()[:6])) or "blocker",
        summary=summary,
        file=path if path.lower() not in ("", "null", "none") else None,
        evidence=util.one_line(str(entry.get("evidence") or ""), 400),
    )


def parse_review(text: str) -> Review | None:
    """Read the reviewer's verdict, or None when there is no valid one. When in doubt it is not an approval."""
    answer = _find_verdict(text)
    if answer is None or answer["verdict"] not in ("approve", "reject"):
        return None
    listed = answer.get("blockers") or []
    if not isinstance(listed, list):
        return None
    parsed = [_blocker(entry) for entry in listed]
    if None in parsed:
        return None
    blockers = {blocker.id: blocker for blocker in parsed if blocker is not None}
    if answer["verdict"] == "reject" and not blockers:
        return None
    resolved = answer.get("resolved")
    names = [kebab(name) for name in resolved if isinstance(name, str)] if isinstance(resolved, list) else []
    return Review(approved=not blockers, blockers=tuple(blockers.values()), resolved=tuple(names))
