"""An append-only JSONL file in which every event commits to the one before it.

This makes edits and deletions evident. It does not prevent them: whoever can write the file can recompute the
whole chain.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from doneness import util

GENESIS = "0" * 64
FILE_NAME = "ledger.jsonl"


def _event_hash(event: dict[str, Any]) -> str:
    return util.sha256_bytes(util.canonical_json({key: value for key, value in event.items() if key != "hash"}))


@dataclass
class Audit:
    """What replaying a ledger found."""

    events: list[dict[str, Any]] = field(default_factory=list)
    bad_seq: int | None = None  # position of the first event that breaks the chain
    problem: str | None = None
    torn: bool = False  # the last line was cut off by a crash; not a failure

    @property
    def ok(self) -> bool:
        return self.bad_seq is None

    @property
    def head(self) -> str:
        return self.events[-1]["hash"] if self.events else GENESIS


def audit(path: Path) -> Audit:
    """Replay the chain. Stops at the first event that does not fit."""
    result = Audit()
    lines = (util.read_bytes(path) or b"").split(b"\n")
    complete, rest = lines[:-1], lines[-1]
    result.torn = bool(rest)
    for number, line in enumerate(complete, start=1):
        try:
            event = json.loads(line)
            valid = event["hash"] == _event_hash(event)
            sequence, previous = event["seq"], event["prev"]
        except (ValueError, KeyError, TypeError):
            result.bad_seq, result.problem = number, "not a valid event"
            break
        if sequence != number:
            result.bad_seq, result.problem = number, f"expected seq {number}, found {sequence}"
        elif previous != result.head:
            result.bad_seq, result.problem = number, "does not follow from the event before it"
        elif not valid:
            result.bad_seq, result.problem = number, "content does not match its hash"
        if result.bad_seq is not None:
            break
        result.events.append(event)
    return result


class Ledger:
    """Appends to one ledger file. The caller holds the workspace lock, so there is one writer at a time."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._drop_torn_line()
        last = self._last_event()
        self.count: int = last["seq"] if last else 0
        self.head: str = last["hash"] if last else GENESIS

    def _drop_torn_line(self) -> None:
        """Cut off the remains of an append that a crash interrupted. It never was an event."""
        data = util.read_bytes(self.path)
        if data and not data.endswith(b"\n"):
            os.truncate(self.path, data.rfind(b"\n") + 1)

    def _last_event(self) -> dict[str, Any] | None:
        lines = (util.read_bytes(self.path) or b"").splitlines()
        if not lines:
            return None
        try:
            event = json.loads(lines[-1])
            return {"seq": int(event["seq"]), "hash": str(event["hash"])}
        except (ValueError, KeyError, TypeError):
            # Damaged by hand. Keep counting, so that the audit points at the damage and not at us.
            return {"seq": len(lines), "hash": GENESIS}

    def append(self, kind: str, data: dict[str, Any], *, run: str | None = None) -> dict[str, Any]:
        event: dict[str, Any] = {
            "v": 1,
            "seq": self.count + 1,
            "ts": util.iso_millis(),
            "run": run,
            "type": kind,
            "data": data,
            "prev": self.head,
        }
        event["hash"] = _event_hash(event)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
        with os.fdopen(fd, "wb") as handle:
            handle.write(util.canonical_json(event) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.count, self.head = event["seq"], event["hash"]
        return event


def workspace_ledger(root: Path) -> Ledger:
    return Ledger(util.state_dir(root) / FILE_NAME)
