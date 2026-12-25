"""The program that plays an agent in a scenario. Started by the mock adapter, never by hand.

Each call of an ``(agent, role)`` pair performs the next action of its list. Past the end it repeats the last
one, which is how an agent that is stuck is modelled.
"""

from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from doneness import txtar

_MB = 1024 * 1024


def _next_action(archive: txtar.Archive, agent: str, role: str, state_path: Path) -> dict[str, Any]:
    first = archive.first()
    assert first is not None
    actions = json.loads(first[1])["agents"][agent].get(role) or [{}]
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    key = f"{agent}/{role}"
    index = state.get(key, 0)
    state[key] = index + 1  # counted before acting, so that a call that gets killed counts too
    state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    return actions[min(index, len(actions) - 1)]


def _sleep_forever() -> None:
    while True:
        time.sleep(3600)


def _hog(megabytes: int) -> None:
    """Allocate and touch memory in steps, as a leak would, then hold on to it."""
    held = []
    for _ in range(max(megabytes // 8, 1)):
        held.append(bytearray(b"\x01" * (8 * _MB)))
        time.sleep(0.01)
    _sleep_forever()


def _perform(action: dict[str, Any], archive: txtar.Archive, workspace: Path) -> int:
    if action.get("ignore_sigterm"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if "apply" in action:
        txtar.materialise(archive.tree(action["apply"]), workspace)
    for path in action.get("delete", ()):
        (workspace / txtar.check_path(path)).unlink(missing_ok=True)
    for _ in range(action.get("children", 0)):
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"])
    for _ in range(action.get("spam_mb", 0)):
        sys.stdout.write("x" * (_MB - 1) + "\n")
    if action.get("hang"):
        print("working…", flush=True)
        _sleep_forever()
    if action.get("spin"):
        while True:
            pass
    if "hog_mb" in action:
        _hog(action["hog_mb"])
    time.sleep(action.get("sleep_s", 0))
    if "review" in action:
        print("I read the change against the task.\n")
        print("```doneness-review\n" + json.dumps(action["review"]) + "\n```")
    if action.get("garbage"):
        print("Looks fine to me, more or less. {not json")
    if "say" in action:
        print(action["say"])
    sys.stdout.flush()
    return action.get("exit", 0)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mock_agent")
    for name in ("scenario", "agent", "role", "workspace", "state"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    sys.stdin.read()  # the prompt; a scripted agent does not need it, but a real one would read it
    archive = txtar.load(args.scenario)
    action = _next_action(archive, args.agent, args.role, Path(args.state))
    return _perform(action, archive, Path(args.workspace))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
