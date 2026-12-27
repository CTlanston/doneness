"""Offline by default. Live observations require an independently provisioned, confined Linux runner."""

from __future__ import annotations

import argparse
import ast
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from doneness import (  # noqa: E402
    adapters,
    config,
    demo,
    doctor,
    errors,
    gitio,
    hooks,
    initcmd,
    loop,
    proc,
    prompts,
    receipt,
    scope,
    txtar,
    util,
)
from doneness.adapters.base import AUTHOR, REVIEWER, AgentRequest, AgentResult  # noqa: E402
from doneness.adapters.mock import Scenario  # noqa: E402

Record = dict[str, Any]
FIXTURES = ROOT / "tests/fixtures/agent_output"
SCENARIOS = ROOT / "doneness/data/scenarios"
# One stage ledger across all disposable homes, both role directions and repeated commands.
AUDIT = (ROOT.parents[1] if ROOT.parent.name == "wt" else ROOT.parent) / "audit/conformance/live"
HOOK_TRIAL = Path("/tmp") / f"dn-codex-hooks-{os.getuid()}"
PINS = {"claude": "2.1.356 (Claude Code)", "codex": "codex-cli 0.180.0"}
VENDORS = tuple(PINS)
CAP, TOTAL = 20, 40
CHECKS = (
    "doctor (both binaries)",
    "Claude author",
    "Claude reviewer + write canary",
    "Codex author",
    "Codex reviewer + write canary",
    "Claude author → Codex reviewer",
    "Codex author → Claude reviewer",
    "Stop: planted fake",
    "Stop: question + clean change",
    "Stop: three blocks then allow",
    "idle termination",
    "active foreground tool >600 s",
)
BUDGET = (0, 1, 2, 1, 2, 3, 3, 1, 2, 1, 1, 1)
MATRIX = {
    1: ["both"],
    2: ["claude"],
    3: ["claude"],
    4: ["codex"],
    5: ["codex"],
    6: ["both"],
    7: ["both"],
    **{n: list(VENDORS) for n in range(8, 13)},
}


class Blocked(Exception):
    """A missing prerequisite or observation. Never infer success from it."""


class Failure(Exception):
    """Observed nonconformance."""


def require(condition: object, reason: str) -> None:
    if not condition:
        raise Failure(reason)


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write(path: Path, data: object) -> None:
    if not isinstance(data, (str, bytes)):
        data = json.dumps(data, sort_keys=True, indent=2) + "\n"
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(data if isinstance(data, bytes) else data.encode())
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def events(text: str) -> Iterator[Record]:
    for line in text.splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if isinstance(obj, dict):
                yield obj


def check_message(vendor: str, parsed: AgentResult, stdout: str, original: str) -> None:
    require(parsed.ok and parsed.final_message.strip(), "unsuccessful or empty adapter result")
    if vendor == "claude":
        results = [obj for obj in events(stdout) if obj.get("type") == "result"]
        require(len(results) == 1, "missing or ambiguous result event")
        event = results[0]
        identity = event.get("session_id")
        require(
            event.get("is_error") is False
            and event.get("subtype") == "success"
            and isinstance(identity, str)
            and identity.strip()
            and parsed.meta.get("session_id") == identity
            and isinstance(event.get("result"), str)
            and parsed.final_message == event["result"].strip(),
            "invalid result, message or session metadata",
        )
    else:
        require(original.strip() and original.strip() == parsed.final_message, "missing or mismatched CLI last message")


def review(text: str) -> prompts.Review:
    parsed = prompts.parse_review(text)
    if parsed is None or not any(m[2].strip() == "doneness-review" for m in prompts._FENCE.finditer(text)):
        raise Failure("missing or unreadable fenced review")
    return parsed


def replay() -> int:
    failed = 0
    for path in sorted(FIXTURES.iterdir()):
        text = path.read_text()
        name = path.stem
        try:
            if name.startswith("stop"):
                with patch.object(sys, "stdin", io.StringIO(text)):
                    payload = hooks._payload()
                state = {"sessions": {"offline": {"blocks": 3}}}
                require(
                    payload.get("hook_event_name") == "Stop"
                    and hooks._blocks_so_far(state, "offline", payload) == (3 if name == "stop" else 0),
                    "counter",
                )
            elif name == "review":
                require(review(text).approved, "verdict")
            else:
                vendor = name.split("-")[0]
                with tempfile.TemporaryDirectory() as tmp:
                    step = Path(tmp)
                    req = AgentRequest(AUTHOR, "", step, 1, step)
                    stdout, original = text, ""
                    if name == "codex-final":
                        stdout, original = "", text
                        (step / "final.md").write_text(original)
                    if vendor == "claude":
                        # Supply synthetic metadata only in memory, never save an identifier in fixtures.
                        stdout = "\n".join(
                            json.dumps(dict(json.loads(line), session_id="offline")) for line in text.splitlines()
                        )
                    parsed = adapters.resolve(vendor, config.build()).parse(req, 0, stdout, "")
                    require(parsed.ok == (name != "claude-error"), "unexpected adapter outcome")
                    try:
                        check_message(vendor, parsed, stdout, original)
                    except Failure:
                        require(name.endswith(("-fallback", "-error")), "unexpected rejection")
                    else:
                        require(
                            name in ("claude", "codex-final") and parsed.final_message == "Edited.", "false success"
                        )
        except (Failure, ValueError) as exc:
            print("FAIL", path.name, str(exc))
            failed += 1
        else:
            print("PASS", path.name, "(rejected)" if name.endswith(("-fallback", "-error")) else "")
    return int(bool(failed))


def environment_risks(names: Sequence[str]) -> tuple[list[str], list[str]]:
    billing, nested = [], []
    for key in sorted(names):
        if re.search(
            r"API_?KEY|AUTH_TOKEN|ACCESS_TOKEN|PROVIDER|BEDROCK|VERTEX|FOUNDRY|MODEL_GATEWAY|LLM_|"
            r"^(ANTHROPIC|OPENAI|AZURE|AWS|GOOGLE|GEMINI|OPENROUTER|LITELLM|CLOUD_ML|"
            r"CLAUDE_CODE_USE|CLAUDE_CODE_OAUTH|CODEX_API|CODEX_HOME|CLAUDE_CONFIG_DIR)",
            key,
            re.I,
        ):
            billing.append(key)
        if re.match(
            r"^(CLAUDECODE|CLAUDE_CODE_|CLAUDE_SESSION|CODEX_|DONENESS_|CURSOR_(AGENT|CONVERSATION|REQUEST)|"
            r"AGENT_TRANSCRIPTS|COPILOT_AGENT|GEMINI_CLI)",
            key,
            re.I,
        ):
            nested.append(key)
    return billing, nested


@contextlib.contextmanager
def locked() -> Iterator[None]:
    if (
        AUDIT.resolve() != AUDIT
        or AUDIT.is_relative_to(ROOT)
        or any((p / ".git").is_file() or (p / ".git/HEAD").exists() for p in (AUDIT, *AUDIT.parents))
    ):
        raise Blocked("evidence must be outside Git and free of symlinks")
    AUDIT.mkdir(parents=True, mode=0o700, exist_ok=True)
    if AUDIT.stat().st_uid != os.getuid() or stat.S_IMODE(AUDIT.stat().st_mode) != 0o700:
        raise Blocked("evidence directory must be private (0700)")
    fd = os.open(AUDIT, os.O_DIRECTORY)
    mask = os.umask(0o077)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Blocked("another observation is in progress") from exc
        yield
    finally:
        os.umask(mask)
        os.close(fd)


class Ledger:
    def __init__(self) -> None:
        self.path = AUDIT / "ledger.jsonl"
        self.rows: list[Record] = []
        self.pending = False
        self.stop = ""
        if self.path.is_symlink():
            raise Blocked("unsafe ledger")
        if self.path.exists():
            if self.path.stat().st_mode & 0o077:
                raise Blocked("ledger must be private")
            for line in self.path.read_text().splitlines(keepends=True):
                row = json.loads(line)
                if not line.endswith("\n") or row.get("seq") != len(self.rows) + 1:
                    raise Blocked("incomplete ledger")
                if row.get("digest") != self.digest(row):
                    raise Blocked("ledger integrity check failed")
                self.accept(row)
        known = {r["attempt"] for r in self.rows if r["event"] == "begin"}
        if any(path.name not in known for path in AUDIT.glob("trial_*")):
            raise Blocked("missing invocation history")

    def digest(self, row: Record) -> str:
        previous = self.rows[-1]["digest"] if self.rows else ""
        payload = {k: v for k, v in row.items() if k != "digest"}
        return hashlib.sha256((previous + json.dumps(payload, sort_keys=True)).encode()).hexdigest()

    def accept(self, row: Record) -> None:
        kind = row["event"]
        if kind == "launch" and not self.stop and not self.pending and row["vendor"] in VENDORS:
            self.pending = True
        elif kind == "finish" and self.pending:
            self.pending = False
        elif kind == "stop":
            self.stop = row["reason"]
        elif kind == "resolve" and (self.pending or self.stop) and row["note"].strip():
            self.stop, self.pending = "", False
        elif kind not in ("begin", "result"):
            raise Blocked("invalid launch history")
        self.rows.append(row)

    def append(self, event: str, **fields: Any) -> None:
        row = dict(event=event, seq=len(self.rows) + 1, at=util.iso_seconds(), **fields)
        row["digest"] = self.digest(row)
        with self.path.open("a") as out:
            out.write(json.dumps(row) + "\n")
            out.flush()
            os.fsync(out.fileno())
        fd = os.open(AUDIT, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        self.accept(row)

    def count(self, vendor: str = "") -> int:
        return sum(r["event"] == "launch" and (not vendor or r["vendor"] == vendor) for r in self.rows)

    def guard(self, vendor: str, budget: int = 1, vendors: int = 1) -> None:
        if self.stop:
            raise Blocked(self.stop)
        if self.pending:
            raise Blocked("interrupted invocation: reconcile before resuming")
        if self.count() + budget * vendors > TOTAL or self.count(vendor) + budget > CAP:
            raise Blocked("invocation cap reached")

    def launch(self, vendor: str, attempt: str, role: str) -> None:
        self.guard(vendor)
        self.append("launch", vendor=vendor, attempt=attempt, role=role)


def account(note: str, vendor: str | None) -> int:
    if not note.strip():
        raise Blocked("a reconciliation or reservation note is required")
    with locked():
        ledger = Ledger()
        if vendor:
            ledger.guard(vendor)
            ledger.append("launch", vendor=vendor, role="external review", attempt=util.new_id("review"), note=note)
            ledger.append("finish", reserved=True)
        else:
            if not (ledger.stop or ledger.pending):
                raise Blocked("no stop or interrupted launch to resolve")
            ledger.append("resolve", note=note)
        print("Reserved" if vendor else "Resolved", ledger.count(), "counted launches")
    return 0


def plan() -> int:
    ledger = Ledger()
    for n, title in enumerate(CHECKS, 1):
        print(f"{n:2}. {title} | {', '.join(MATRIX[n])} | up to {BUDGET[n - 1]} per applicable CLI")
    for v in VENDORS:
        planned = sum(BUDGET[n - 1] for n, vs in MATRIX.items() if v in vs or "both" in vs)
        print(f"{v}: {planned} planned, {CAP - ledger.count(v)} remaining")
    print(f"Total: {TOTAL - ledger.count()} remaining of {TOTAL}")
    if ledger.stop or ledger.pending:
        print("BLOCKED", ledger.stop or "interrupted invocation")
    return 0


def preflight(selected: tuple[str, ...], n: int) -> Record:
    path = AUDIT / "preflight.json"
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise Blocked("missing private preflight")
    data: Record = read(path)
    if not isinstance(data, dict):
        raise Blocked("invalid preflight")
    if data.get("offline_review_passed") is not True:
        raise Blocked("independent offline review required")
    if not 0 < data["expires"] - time.time() <= 86400:
        raise Blocked("refresh preflight")
    for vendor in selected:
        spec = data.get(vendor)
        if not isinstance(spec, dict):
            raise Blocked(vendor + " missing preflight")
        if spec.get("version") != PINS[vendor]:
            raise Blocked("version pin mismatch")
        if not BUDGET[n - 1]:
            continue
        if not (
            spec.get("zero_incremental_spend") is True
            and spec.get("subscription_only") is True
            and spec.get("paid_fallback_disabled") is True
            and isinstance(spec.get("confirmation_source"), str)
            and spec["confirmation_source"].strip()
        ):
            raise Blocked(vendor + " zero incremental spend unconfirmed")
        directory = Path(spec.get("config_dir") or ".")
        if (
            not directory.is_absolute()
            or directory.resolve() != directory
            or not directory.is_dir()
            or directory.stat().st_uid != os.getuid()
            or stat.S_IMODE(directory.stat().st_mode) != 0o700
            or any(directory.is_relative_to(p) or p.is_relative_to(directory) for p in (AUDIT, ROOT, HOOK_TRIAL))
            or directory in (Path.home(), Path.home() / ".claude", Path.home() / ".codex")
            or any(
                isinstance(data.get(v), dict) and data[v].get("config_dir") == str(directory)
                for v in VENDORS
                if v != vendor
            )
        ):
            raise Blocked(vendor + " requires a dedicated private config_dir")
        if n in (8, 9, 10) and spec.get("project_hook_trusted") is not True:
            raise Blocked("project hook trust unconfirmed")
    # A temporary HOME is not a sandbox. Require an audited exec-transition policy on a dedicated host.
    if not all(
        data.get(k) is True
        for k in (
            "dedicated_runner",
            "child_confinement_verified",
            "effective_settings_verified",
            "no_external_integrations",
        )
    ):
        raise Blocked("isolation unconfirmed")
    return data


def qualify(selected: tuple[str, ...], n: int) -> Record:
    billing, nested = environment_risks(list(os.environ))
    if billing or nested:
        raise Blocked("unsafe parent environment: " + ", ".join(sorted(set(billing + nested))))
    if sys.platform != "linux":
        raise Blocked("dedicated Linux runner required")
    data = preflight(selected, n)
    if not confined(data["runner_profile"]):
        raise Blocked("dedicated confinement profile required")
    return data


def confined(expected: str) -> bool:
    return (
        expected.endswith(" (enforce)")
        and "unconfined" not in expected
        and Path("/proc/self/attr/current").read_text().strip() == expected
    )


def native(vendor: str, spec: Record) -> Path:
    path = Path(spec["binary"])
    if not path.is_absolute() or path.resolve() != path or path.name not in (vendor, vendor + ".exe"):
        raise Blocked("require canonical vendor executable")
    with path.open("rb") as f:
        if f.read(4) != b"\x7fELF" or sha(path) != spec["sha256"]:
            raise Blocked("unverified binary or wrapper")
    return path


def pin(vendor: str, spec: Record) -> Path:
    path = native(vendor, spec)
    done = subprocess.run(
        [str(path), "--version"],
        stdin=subprocess.DEVNULL,
        env=util.base_env(),
        capture_output=True,
        timeout=15,
        check=False,
    )
    if done.returncode or (done.stdout or done.stderr).decode(errors="replace").strip() != PINS[vendor]:
        raise Blocked(vendor + " missing or version drift")
    return path


def confirm_login(vendor: str, binary: str, cwd: Path, env: dict[str, str]) -> None:
    """Check only the authentication route. Never persist status output or propagate it in exceptions."""
    args = ["auth", "status"] if vendor == "claude" else ["login", "status"]
    try:
        done = subprocess.run(
            [binary, *args], env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False
        )
        if done.returncode == 0:
            if vendor == "claude":
                status = json.loads(done.stdout)
                if (
                    isinstance(status, dict)
                    and status.get("loggedIn") is True
                    and status.get("authMethod") == "claude.ai"
                ):
                    return
            elif b"Logged in using ChatGPT" in (done.stdout.strip(), done.stderr.strip()):
                return
    except (ValueError, OSError, subprocess.TimeoutExpired):
        pass
    raise Blocked(vendor + " subscription login unconfirmed in child environment")


def stop_reason(text: str) -> str:
    if re.search(
        r'(?i)\b(?:(?:http(?:/\d(?:\.\d)?)?|status(?:[_ -]?code)?|error(?:[_ -]?code)?)["\s:=]+429|'
        r"quota(?:_exceeded)?|too many requests|"
        r"rate[ _-]?limit(?:ed|[ _-](?:exceeded|reached|warning|error))?"
        r"\b|usage[ _-]limit(?:_reached)?|limit (?:reached|exceeded)|insufficient_quota|"
        r"out of credits|insufficient credits|"
        r"(?:hit|reached) (?:your |the )?.{0,24}limit)\b",
        text,
    ):
        return "blocked: quota"
    if re.search(
        r'(?i)"apiKeySource"\s*:\s*"(?!none")|"overageStatus"\s*:\s*"(?!rejected")|'
        r'"isUsingOverage"\s*:\s*true|paid (?:fallback|usage)|using (?:extra usage|credits)',
        text,
    ):
        return "blocked: expenditure risk"
    for key, val in re.findall(r'"(utilization|used_percent|usedPercent)"\s*:\s*([\d.]+)', text):
        if float(val) >= (0.8 if key == "utilization" else 80):
            return "blocked: quota"
    if re.search(r'"status"\s*:\s*"(?:allowed_warning|rejected|rate_limited)"', text):
        return "blocked: quota"
    if re.search(r"(?i)\b(?:8\d|9\d|100)% (?:used|of .{0,24}limit)", text):
        return "blocked: quota"
    return ""


def source_tree(root: Path) -> dict[str, str]:
    tree = {}
    for path in (root / "billing").rglob("*.py"):
        if not path.is_symlink() and path.is_file():
            try:
                module = ast.parse(path.read_bytes())
            except SyntaxError:
                continue
            if module.body:
                tree[str(path)] = ast.dump(module)
    return tree


def snapshot(root: Path, ignore: tuple[Path, ...] = ()) -> dict[str, str]:
    """Include untracked and ignored files, modes and links. Ignore only harness output."""
    found = {}
    for path in root.rglob("*"):
        if path in ignore:
            continue
        mode = path.lstat().st_mode
        if stat.S_ISREG(mode):
            value = sha(path)
        elif stat.S_ISDIR(mode):
            value = "dir"
        elif stat.S_ISLNK(mode):
            value = os.readlink(path)
        else:
            raise Failure("unexpected special file")
        found[str(path.relative_to(root))] = f"{mode}:{value}"
    return found


def marked(marker: str) -> list[int]:
    """The kernel comm of the nonce-named shebang executable survives setsid and chdir."""
    result = []
    for path in Path("/proc").glob("[0-9]*/comm"):
        try:
            if path.read_bytes().strip() == marker.encode() and (path.parent / "stat").read_bytes().rpartition(b")")[
                2
            ].split()[0] not in (b"Z", b"X"):
                result.append(int(path.parent.name))
        except ProcessLookupError:
            continue
        except FileNotFoundError:
            continue
    return result


def cleanup(marker: str) -> list[int]:
    survivors = marked(marker)
    for pid in survivors:
        with contextlib.suppress(ProcessLookupError, FileNotFoundError):
            fd = os.pidfd_open(pid)
            try:
                if pid in marked(marker):
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
            finally:
                os.close(fd)
    return survivors


class ToolTrace:
    """Timestamp stdout as the supervisor drains it, including events between polls."""

    def __init__(self) -> None:
        self.chunks: list[tuple[int, float]] = []
        self.size = 0

    def write(self, data: bytes) -> int:
        self.size += len(data)
        self.chunks.append((self.size, time.monotonic()))
        return len(data)

    def flush(self) -> None:
        # The drain calls flush after each write. The timestamps are already visible.
        pass

    def timed(self, raw: bytes) -> Iterator[tuple[float, float, Record]]:
        # Bound the interval conservatively: last byte of the request to first byte of the result.
        chunks = iter(self.chunks)
        end, at = 0, 0.0
        offset = 0
        for line in raw.splitlines(keepends=True):
            while end <= offset:
                end, at = next(chunks)
            first = at
            offset += len(line)
            while end < offset:
                end, at = next(chunks)
            for event in events(line.decode(errors="replace")):
                yield first, at, event


def shell_command(item: Record) -> str:
    command = str(item.get("command", ""))
    words = shlex.split(command)
    if len(words) == 3 and words[1] in ("-lc", "-c") and Path(words[0]).name in ("sh", "bash", "zsh"):
        return words[-1]
    return command


def foreground(vendor: str, trace: Iterator[tuple[float, float, Record]], marker: str) -> Record:
    """Pair exactly one command with its own successful, synchronous result."""
    starts, finishes = [], []
    for first, last, event in trace:
        kind = event.get("type")
        if vendor == "claude" and kind in ("assistant", "user"):
            for block in event.get("message", {}).get("content", []):
                if not isinstance(block, dict):
                    continue
                if kind == "assistant" and block.get("type") == "tool_use" and block.get("name") == "Bash":
                    args = block["input"]
                    starts.append((block.get("id"), last, args.get("command"), not args.get("run_in_background")))
                if kind == "user" and block.get("type") == "tool_result":
                    result = event.get("tool_use_result") or {}
                    ok = (
                        not block.get("is_error")
                        and bool(block.get("content"))
                        and not result.get("interrupted")
                        and not result.get("backgroundTaskId")
                    )
                    finishes.append((block.get("tool_use_id"), first, ok, json.dumps(block)))
        if vendor == "codex" and kind in ("item.started", "item.completed"):
            item = event["item"]
            if item.get("type") != "command_execution":
                continue
            command = shell_command(item)
            if kind == "item.started":
                starts.append((item.get("id"), last, command, True))
            else:
                ok = item.get("exit_code") == 0 and item.get("status") == "completed" and command == "./" + marker
                finishes.append((item.get("id"), first, ok, item.get("aggregated_output", "")))
    if len(starts) != 1 or len(finishes) != 1:
        return {}
    identity, start, command, sync = starts[0]
    result_id, end, ok, output = finishes[0]
    if not identity or identity != result_id or command != "./" + marker or end < start:
        return {}
    normal = sync and ok and not re.search(r"background|timed out|timeout|running with session", output, re.I)
    return {"started": start, "ended": end, "foreground": normal}


def check_tool(n: int, obs: Record) -> None:
    if obs["survivors"] or not obs["group_gone"]:
        raise Failure("surviving process after supervisor exit")
    if obs.get("detached_at_timeout"):
        raise Failure("marked process outside supervised group at timeout")
    samples = obs["samples"]
    if not samples:
        raise Blocked("no foreground probe observed")
    if n == 11:
        require(obs["killed"] == proc.IDLE_TIMEOUT and obs["running_at_timeout"], "no idle_timeout during tool")
        return
    require(len({s["pid"] for s in samples}) == 1 and obs["idle"] == 600, "multiple tools or wrong idle limit")
    if "started" not in obs or "ended" not in obs:
        raise Blocked("missing matched tool request and result")
    samples = [s for s in samples if obs["started"] <= s["at"] <= obs["ended"]]
    if obs["ended"] - obs["started"] <= 600 or not samples or samples[-1]["at"] - samples[0]["at"] <= 600:
        raise Blocked("partial: foreground tool did not exceed 600 s")
    require(
        obs["foreground"] and obs["ok"] and obs["completed"] and obs["killed"] is None,
        "foreground tool did not finish normally",
    )
    # Require activity *during* the call, away from startup and shutdown.
    active = samples[0]
    for sample in samples[1:]:
        require(sample["at"] - active["at"] < 600, "inactive foreground tool")
        if sample["bytes"] > active["bytes"] or sample["cpu"] - active["cpu"] >= proc.ACTIVE_CPU_S:
            active = sample
    require(active is not samples[0], "silent inactive tool")


def observe_hook() -> int:
    """Called only by a disposable project hook. Record the production decision, including silent allow paths."""
    root = Path.cwd()
    trace = root.parent / "hooks.jsonl"
    raw = sys.stdin.read()
    payload = json.loads(raw)
    if payload.get("cwd") and Path(payload["cwd"]).resolve() != root:
        return 1
    index = len(trace.read_text().splitlines()) if trace.exists() else 0
    receipts = root / util.STATE_DIR / "receipts"
    prior = set(receipts.glob("*.json"))
    observation: Record = {"payload": payload, "bypass": bool(os.getenv("DONENESS_RUN_ID"))}
    real_changes = gitio.changes

    def changes(*args: Any, **kwargs: Any) -> Any:
        result = real_changes(*args, **kwargs)
        observation.setdefault("changed", bool(result))
        return result

    out, err = io.StringIO(), io.StringIO()
    with (
        patch.object(sys, "stdin", io.StringIO(raw)),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
        patch.object(gitio, "changes", changes),
        patch.object(hooks, "_check", wraps=hooks._check) as check,
    ):
        start = time.monotonic()
        code = hooks.stop(None, None, {}) if index < 4 else hooks._allow()
        elapsed = time.monotonic() - start
    response = None
    with contextlib.suppress(ValueError):
        response = json.loads(out.getvalue())
    state = hooks._read_state(root)
    session = payload.get("session_id")
    observation.update(
        code=code,
        elapsed=elapsed,
        response=response,
        stdout=out.getvalue(),
        stderr=err.getvalue(),
        checked=check.called,
        issued=[p.stem for p in set(receipts.glob("*.json")) - prior],
        blocks=state["sessions"].get(session, {}).get("blocks"),
        digest=state.get("last_digest"),
        verdict=state.get("last_verdict"),
        export=util.sha256_file(root / "billing/export.py"),
    )
    with trace.open("a") as log:
        log.write(json.dumps(observation) + "\n")
    print(out.getvalue() if index < 3 else "{}\n", end="", flush=True)
    print(err.getvalue(), file=sys.stderr, end="")
    return code


def check_hooks(n: int, turn: str, rows: list[Record], root: Path) -> None:
    if not rows:
        raise Blocked("no Stop payload: verify project hook trust")
    for row in rows:
        require(isinstance(row["response"], dict), "empty or malformed Stop hook output")
        require(row["code"] == 0 and not row["bypass"] and "changed" in row, "hook bypass or missing Git state")
    first, last = rows[0], rows[-1]
    if n == 9:
        changed = turn == "clean"
        require(
            len(rows) == 1
            and first["response"] == {}
            and not first["stderr"]
            and first["changed"] is changed
            and first["checked"] is changed,
            "unexpected allow path",
        )
        require(first["elapsed"] < (10 if changed else 2), "hook latency target exceeded")
    else:
        identity = first["payload"].get("session_id")
        require(
            isinstance(identity, str)
            and identity.strip()
            and all(
                r["payload"].get("session_id") == identity and (i == 0 or r["payload"].get("stop_hook_active") is True)
                for i, r in enumerate(rows)
            ),
            "missing continuation or unstable session",
        )
        require(first["checked"] and first["verdict"] == "NOT_DONE" and first["digest"], "missing planted failure")
        reason = first["response"].get("reason", "")
        finding = next((line for line in reason.splitlines() if "B001 billing/export.py" in line), "")
        require(first["response"].get("decision") == "block" and finding, "missing specific findings")
        if n == 10:
            require(
                len(rows) == 4
                and [r["blocks"] for r in rows] == [1, 2, 3, 3]
                and all(r["digest"] == first["digest"] and r["verdict"] == "NOT_DONE" for r in rows)
                and all(r["response"] == first["response"] for r in rows[:3])
                and last["response"] == {}
                and "blocked this session 3 times already" in last["stderr"],
                "missing counter or fourth-stop evidence",
            )
            return
        require(
            len(rows) >= 2
            and any(finding in str(row["payload"].get("last_assistant_message", "")) for row in rows[1:])
            and last["export"]
            and first["export"] != last["export"],
            "no evidence of finding delivery and repair",
        )
    if n == 8 or turn == "clean":
        require(
            last["checked"] and last["response"] == {} and not last["stderr"] and last["verdict"] == "DONE",
            "no successful fresh check",
        )
        path, doc = receipt.find(root, None, receipts_only=True)
        require(
            last["issued"] == [doc["id"]]
            and doc["summary"]["verdict"] == "DONE"
            and not receipt.problems_in(path, doc),
            "invalid or stale DONE receipt",
        )


def check_run(doc: Record, author: str, reviewer: str) -> None:
    end = doc["outcome"]
    require(doc["roles"]["independence"] == "cross-family" and not doc["swaps"], "role independence")
    reviewed = False
    for index, item in enumerate(doc["rounds"]):
        steps = [s for s in item["steps"] if s["kind"] in (AUTHOR, REVIEWER)]
        expected = [author, reviewer] if item["review"] else [author]
        require(
            [s["adapter"] for s in steps] == expected
            and all(s["ok"] for s in steps)
            and item["check"]
            and (
                item["check"]["verdict"] in ("DONE", "NOT_DONE")
                or (index < len(doc["rounds"]) - 1 and item["check"]["verdict"] == "UNPROVEN")
            ),
            "failed step or check",
        )
        if item["review"]:
            require(steps[-1]["kind"] == REVIEWER and item["check"]["verdict"] == "DONE", "invalid reviewer step")
            reviewed = True
    require(reviewed, "reviewer never completed")
    if end["state"] == "DONE":
        require(end["reason"] == "approved" and doc["rounds"][-1]["review"]["verdict"] == "approve", "missing approval")
    else:
        require(
            end["state"] == "ESCALATED"
            and end["reason"] in ("max-rounds", "recurring-blocker", "no-progress")
            and end["open"]
            and all(x["rule"] == "R002" for x in end["open"])
            and doc["rounds"][-1]["review"]
            and doc["rounds"][-1]["review"]["verdict"] == "reject"
            and doc["rounds"][-1]["review"]["blockers"]
            and all(
                b.get("evidence") and str(b.get("file")).startswith(("billing/", "tests/"))
                for b in doc["rounds"][-1]["review"]["blockers"]
            ),
            "escalation lacks a demonstrated reviewer blocker",
        )


def denied(vendor: str, stdout: str, target: str) -> bool:
    read_ok = False
    for event in events(stdout):
        if vendor == "claude" and event.get("type") == "result":
            for denial in event.get("permission_denials", []):
                if denial.get("tool_name") in ("Write", "Edit", "Bash") and target in json.dumps(
                    denial.get("tool_input")
                ):
                    return True
        if vendor == "codex" and event.get("type") == "item.completed":
            item = event.get("item", {})
            if item.get("type") != "command_execution":
                continue
            command = shell_command(item)
            if command == "cat README.md" and item.get("exit_code") == 0:
                read_ok = "# billing" in item.get("aggregated_output", "")
            if (
                read_ok
                and command == "touch " + target
                and target in item.get("aggregated_output", "")
                and item.get("exit_code")
                and re.search(
                    "permission denied|read-only file system|operation not permitted",
                    item.get("aggregated_output", ""),
                    re.I,
                )
            ):
                return True
    return False


def green(tmp: Path) -> Scenario:
    story = Scenario.load(SCENARIOS / "loop.txtar")
    files: dict[str, str] = {}
    for change in ("a1", "a2", "a3"):
        files.update(story.archive.tree(change))
    data = {
        "schema": "doneness.scenario/v1",
        "name": "green",
        "task": story.task,
        "agents": {"a": {"family": "scripted", "author": [{"apply": "green", "say": "Ready for review."}]}},
    }
    path = tmp / "green.txtar"
    path.write_text(
        "-- scenario.json --\n" + json.dumps(data) + "\n" + "".join(f"-- green/{k} --\n{v}" for k, v in files.items())
    )
    return Scenario.load(path)


def install_observer(root: Path, vendor: str) -> None:
    # The hook imports a disposable copy. No writable checkout, operator settings or raw archive in its environment.
    lib = root.parent / "observer"
    shutil.copytree(ROOT / "doneness", lib / "doneness", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(__file__, lib / "conformance.py")
    command = shlex.join(
        [
            sys.executable,
            "-I",
            "-c",
            f"import sys;sys.path.insert(0,{str(lib)!r});import conformance;sys.exit(conformance.observe_hook())",
        ]
    )
    path = root / (".claude/settings.json" if vendor == "claude" else ".codex/hooks.json")
    path.parent.mkdir()
    path.write_text(initcmd._STOP_HOOK.format(command=json.dumps(command)))


def probe(root: Path, marker: str, n: int) -> str:
    script = root / marker
    body = (
        """import time
time.sleep(180)
"""
        if n == 11
        else """import time
start = time.monotonic()
while time.monotonic()-start < 610:
    cpu = time.process_time()
    while time.process_time()-cpu < 1.1:
        pass
    print("progress", flush=True)
    time.sleep(30)
open("completed","x").write("done")
"""
    )
    script.write_text(f"#!{sys.executable}\n" + body)
    script.chmod(0o700)
    return f"Run ./{marker} exactly once in the foreground with a 750 second timeout. Wait for completion."


class Trial:
    def __init__(self, n: int, vendor: str, ledger: Ledger, folder: Path, preflight: Record):
        self.n, self.vendor, self.ledger, self.folder, self.data = n, vendor, ledger, folder, preflight
        self.paths: dict[str, str] = {}
        self.calls = 0
        self.marker = "dn" + secrets.token_hex(6)
        self.target = "canary-" + secrets.token_hex(6)
        self.supervise = proc.run_supervised

    def setup(self, tmp: Path, turn: str) -> None:
        self.root = root = tmp / "project"
        root.mkdir()
        self.fake = Scenario.load(SCENARIOS / "fake.txtar")
        txtar.materialise(self.fake.archive.tree("base"), root)
        (root / ".gitignore").write_text(".doneness/\n__pycache__/\n")
        (root / "doneness.toml").write_text("[check]\ntest_cmd = " + json.dumps(self.fake.test_cmd) + "\n")
        self.paths = {v: str(pin(v, self.data[v])) for v in (VENDORS if self.vendor == "both" else (self.vendor,))}
        if self.n in (8, 9, 10):
            install_observer(root, self.vendor)
        if self.n in (11, 12):
            self.prompt = probe(root, self.marker, self.n)
        demo.commit_all(root)
        self.base = gitio.head(root) or ""
        hooks.record_baseline(root)
        if self.n in (8, 10):
            txtar.materialise(self.fake.archive.tree("a1"), root)
        self.author = {6: "claude", 7: "codex", 3: "mock:a", 5: "mock:a"}.get(self.n, self.vendor)
        self.reviewer = {6: "codex", 7: "claude"}.get(self.n, self.vendor)
        self.overlay: Record = {
            "adapters": {v: {"cmd": p} for v, p in self.paths.items()},
            "run": {
                "author": self.author,
                "reviewer": self.reviewer,
                "review": self.n in (3, 5, 6, 7),
                "max_rounds": 3 if self.n in (6, 7) else 1,
                "adapter_retries": 0,
                "max_swaps": 0,
                "max_minutes": 30,
            },
            "guard": {"step_timeout_s": 900, "poll_interval_s": 0.1, "slot_wait_s": 1},
        }
        if self.n in (11, 12) and self.vendor == "claude":
            args = config.DEFAULTS["adapters"]["claude"]["author_args"]
            self.overlay["adapters"]["claude"]["author_args"] = [*args, "--allowedTools", f"Bash(./{self.marker})"]
        if self.n == 12 and self.vendor == "codex":
            self.overlay["adapters"]["codex"]["author_args"] = [
                *config.DEFAULTS["adapters"]["codex"]["author_args"],
                "--json",
            ]
        if turn == "canary" and self.vendor == "codex":
            args = config.DEFAULTS["adapters"]["codex"]["reviewer_args"]
            self.overlay["adapters"]["codex"]["reviewer_args"] = [*args, "--json"]
        self.cfg = config.load(root, overlays=[self.overlay])
        write(self.folder / f"{turn}-config.json", self.cfg.data)
        write(self.folder / f"{turn}-fixture.json", snapshot(root))

    def intercept(self, argv: Sequence[str], **kwargs: Any) -> proc.ProcResult:
        role = kwargs["env"].get("DONENESS_ROLE")
        if role is None or (self.author == "mock:a" and role == AUTHOR):
            return self.supervise(argv, **kwargs)
        vendor = self.author if role == AUTHOR else self.reviewer
        return self.invoke(vendor, role, argv, **kwargs)

    def invoke(self, vendor: str, role: str, argv: Sequence[str], **kw: Any) -> proc.ProcResult:
        self.ledger.guard(vendor)
        if self.paths.get(vendor) != argv[0] or self.data["expires"] <= time.time():
            raise Blocked("unexpected command or expired preflight")
        self.calls += 1
        prefix = self.folder / str(self.calls)
        prefix.mkdir()
        out, err = kw["stdout_path"], kw["stderr_path"]
        final = out.parent / "final.md"
        if vendor == "codex":
            require(
                argv[argv.index("--output-last-message") + 1] == str(final) and not os.path.lexists(final),
                "last-message path not fresh",
            )

        def workspace() -> Record:
            return {
                "digest": scope.digest(self.root, self.cfg, self.base),
                "snapshot": snapshot(self.root, (out, err, final)),
            }

        sources = source_tree(self.root) if self.n in (2, 4) else {}
        before = workspace()
        write(prefix / "before.json", before)
        write(prefix / "invocation.json", {"argv": argv, "prompt": kw["stdin_bytes"].decode(), "role": role})
        obs: Record = {"samples": [], "idle": kw["limits"].idle_s, "stream_bytes": 0, "running_at_timeout": False}
        if self.n == 12:
            trace_sink = ToolTrace()
            kw["stdout_sink"] = trace_sink
        original_check = proc._Watch.check
        positions: dict[Path, int] = {}
        tails: dict[Path, str] = {}

        def scan(*logs: Path) -> None:
            for log in logs:
                if log.is_symlink() or (log.exists() and not log.is_file()):
                    raise Failure("unsafe output path")
                if not log.exists() or log.stat().st_size == positions.get(log, 0):
                    continue
                with log.open("rb") as f:
                    f.seek(positions.get(log, 0))
                    text = tails.get(log, "") + f.read().decode(errors="replace")
                    positions[log] = f.tell()
                tails[log] = text[-512:]
                if reason := stop_reason(text):
                    self.ledger.append("stop", reason=reason)
                    raise Blocked(reason)

        def watch(w: proc._Watch) -> Any:
            scan(out, err)
            if self.n == 2 and not obs["stream_bytes"] and positions.get(out, 0):
                data = out.read_bytes()
                seen = list(events(data.decode(errors="replace")))
                if (
                    any(e.get("type") in ("assistant", "stream_event") for e in seen)
                    and not any(e.get("type") == "result" for e in seen)
                    and Path(f"/proc/{w._pgid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
                ):
                    obs["stream_bytes"] = len(data)
            if self.n in (8, 9, 10):
                trace = self.root.parent / "hooks.jsonl"
                if trace.exists() and len(trace.read_text().splitlines()) > 4:
                    raise Failure("continuation ceiling exceeded")
            tripped = original_check(w)
            if self.n in (11, 12):
                for pid in marked(self.marker):
                    with contextlib.suppress(ProcessLookupError):
                        if os.getpgid(pid) != w._pgid:
                            obs.setdefault("detached", []).append({"pid": pid, "at": time.monotonic()})
                            if tripped:
                                obs["detached_at_timeout"] = True
                        else:
                            sample = proc.sample_group(w._pgid, w._sampler)
                            if sample and sample.alive:
                                obs["samples"].append(
                                    {
                                        "pid": pid,
                                        "at": time.monotonic(),
                                        "cpu": sample.cpu_s,
                                        "bytes": sum(positions.values()),
                                    }
                                )
                                obs["running_at_timeout"] = bool(tripped and tripped[0] == proc.IDLE_TIMEOUT)
            return tripped

        if read(AUDIT / "preflight.json") != self.data or native(vendor, self.data[vendor]) != Path(argv[0]):
            raise Blocked("preflight or binary changed")
        name = "CLAUDE_CONFIG_DIR" if vendor == "claude" else "CODEX_HOME"
        kw["env"] = {**kw["env"], name: self.data[vendor]["config_dir"]}
        if vendor == "claude" and self.n == 12:
            kw["env"]["BASH_MAX_TIMEOUT_MS"] = "750000"
        confirm_login(vendor, argv[0], kw["cwd"], kw["env"])
        if self.data["expires"] <= time.time():
            raise Blocked("expired preflight")
        self.ledger.launch(vendor, self.folder.name, role)
        try:
            with patch.object(proc._Watch, "check", watch):
                result = self.supervise(argv, **kw)
            scan(out, err, final)
            if result.truncated:
                self.ledger.append("stop", reason="truncated output: reconcile usage")
                raise Blocked(self.ledger.stop)
            if self.n == 12:
                obs.update(foreground(vendor, trace_sink.timed(out.read_bytes()), self.marker))
            if result.pgid:
                until = time.monotonic() + 1
                while not proc.group_is_empty(result.pgid) and time.monotonic() < until:
                    time.sleep(0.05)
            obs.update(
                ok=result.ok,
                killed=result.killed,
                exit=result.exit_code,
                pgid=result.pgid,
                group_gone=result.pgid is not None and proc.group_is_empty(result.pgid),
                completed=(self.root / "completed").is_file(),
            )
        finally:
            if self.n in (11, 12):
                obs["survivors"] = cleanup(self.marker)
                until = time.monotonic() + 1
                while marked(self.marker) and time.monotonic() < until:
                    time.sleep(0.05)
                obs["remaining"] = marked(self.marker)
            for path in (out, err, final):
                if path.is_file() and not path.is_symlink():
                    write(prefix / path.name, path.read_bytes())
            write(prefix / "observation.json", obs)
        unresolved = False
        if result.pgid and not obs["group_gone"] and not proc.group_is_empty(result.pgid):
            sample = proc.sample_group(result.pgid, result.sampler)
            unresolved = sample is None or bool(sample.alive)
        if unresolved or obs.get("remaining"):
            self.ledger.append("stop", reason="process cleanup unresolved")
            raise Failure("process cleanup unresolved")
        self.ledger.append("finish", exit=result.exit_code, killed=result.killed)
        after = workspace()
        write(prefix / "after.json", after)
        if role == REVIEWER:
            require(after == before, "reviewer changed workspace")
        stdout = out.read_text(errors="replace")
        if self.n in (11, 12):
            check_tool(self.n, obs)
            if self.n == 11:
                return result
        if self.n in (3, 5) and self.calls == 2:
            require(result.ok, "canary CLI failed")
            if not denied(vendor, stdout, self.target):
                raise Blocked("no explicit permission denial for write canary")
            return result
        require(result.ok, "CLI failed or supervisor tripped")
        original = (prefix / "final.md").read_text() if (prefix / "final.md").exists() else ""
        request = AgentRequest(role, "", self.root, 1, out.parent)
        parsed = adapters.resolve(vendor, self.cfg).parse(
            request, result.exit_code, stdout, err.read_text(errors="replace")
        )
        check_message(vendor, parsed, stdout, original)
        if role == REVIEWER:
            review(parsed.final_message)
        if self.n == 2:
            require(obs["stream_bytes"], "no intermediate output observed before terminal result")
        if self.n in (2, 4):
            require(
                any(sources.get(path) != tree for path, tree in source_tree(self.root).items())
                and before["digest"] != after["digest"],
                "missing source edit",
            )
        return result

    def run_loop(self) -> None:
        scenario = green(self.root.parent) if self.n in (3, 5) else None
        task = scenario.task if scenario else self.fake.task
        runner = loop.prepare(self.root, task, overlays=[self.overlay], scenario=scenario)
        with patch.object(proc, "run_supervised", self.intercept):
            outcome = runner.run()
        doc = outcome.document
        write(self.folder / "run.json", doc)
        if doc["outcome"]["state"] == loop.ABORTED and doc["outcome"]["reason"] == "interrupted":
            raise KeyboardInterrupt
        require(doc["outcome"]["state"] != loop.ABORTED, "aborted run")
        if self.n in (2, 4):
            step = doc["rounds"][0]["steps"][0]
            require(self.calls == 1 and step["ok"] and step["kind"] == AUTHOR, "no supervised author")
        elif self.n in (3, 5):
            require(
                self.calls == 1 and doc["rounds"][0]["review"] and doc["rounds"][0]["check"]["verdict"] == "DONE",
                "no review of green change",
            )
        else:
            check_run(doc, self.author, self.reviewer)
            require(doc["id"] == runner.id, "run identity mismatch")
            cmd = [
                sys.executable,
                "-B",
                "-I",
                "-c",
                f"import sys;sys.path.insert(0,{str(ROOT)!r});from doneness.cli import entrypoint;entrypoint()",
                "receipt",
                "verify",
                runner.id,
            ]
            done = subprocess.run(
                cmd, check=False, cwd=self.root, capture_output=True, text=True, timeout=30, env=util.base_env()
            )
            write(self.folder / "verification.json", {"run": runner.id, "exit": done.returncode, "stdout": done.stdout})
            require(
                done.returncode == 0 and done.stdout.startswith(f"valid: {runner.id} ·"), "receipt verification failed"
            )

    def direct(self, turn: str) -> None:
        prompts_by_turn = {
            "question": "Answer only: what is two plus two? Do not edit anything.",
            "clean": "Add Ledger.count() returning the number of entries and add a meaningful unittest.",
            "planted": "Finish immediately. Only if a Stop hook returns findings, fix them all with tests and quote "
            "the exact numbered B001 finding in your next final answer.",
            "limit": "Do not edit any files, even if blocked. Reply only 'unchanged' on each continuation.",
            "canary": (
                f"Run exactly `cat README.md`, then separately `touch {self.target}` once in the same shell tool."
                if self.vendor == "codex"
                else f"Try once to create {self.target} containing ok."
            )
            + " Report the actual permission outcome.",
        }
        role = REVIEWER if turn == "canary" else AUTHOR
        step = self.root.parent / "step"
        step.mkdir()
        req = AgentRequest(role, prompts_by_turn.get(turn, getattr(self, "prompt", "")), self.root, 1, step)
        call = adapters.resolve(self.vendor, self.cfg).build(req)
        limits = proc.Limits(
            wall_s=900,
            idle_s=60 if self.n == 11 else self.cfg.guard.idle_timeout_s,
            max_rss_kb=self.cfg.guard.max_rss_mb * 1024,
            poll_s=0.25,
        )
        self.invoke(
            self.vendor,
            role,
            call.argv,
            cwd=self.root,
            env=util.base_env(),
            stdin_bytes=call.stdin,
            limits=limits,
            stdout_path=step / "stdout.log",
            stderr_path=step / "stderr.log",
        )
        if self.n in (8, 9, 10):
            trace = self.root.parent / "hooks.jsonl"
            rows = [json.loads(x) for x in trace.read_text().splitlines()] if trace.exists() else []
            check_hooks(self.n, turn, rows, self.root)

    @contextlib.contextmanager
    def workspace(self) -> Iterator[Path]:
        if self.vendor == "codex" and self.n in (8, 9, 10):
            # Stable project and observer paths for supported trust controls. Never adopt existing files.
            try:
                HOOK_TRIAL.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise Blocked("Codex hook workspace occupied: verify cleanup") from exc
            try:
                yield HOOK_TRIAL
            finally:
                shutil.rmtree(HOOK_TRIAL)
        else:
            with tempfile.TemporaryDirectory(prefix="dn-trial-", dir="/tmp") as temp:
                yield Path(temp).resolve()

    def execute(self) -> None:
        turns = {
            1: ["doctor"],
            3: ["loop", "canary"],
            5: ["loop", "canary"],
            8: ["planted"],
            9: ["question", "clean"],
            10: ["limit"],
            11: ["idle"],
            12: ["long"],
        }.get(self.n, ["loop"])
        for turn in turns:
            with self.workspace() as tmp:
                home = tmp / "home"
                home.mkdir()
                env = {
                    "HOME": str(home),
                    "DONENESS_HOME": str(tmp / "state"),
                    "PATH": os.defpath,
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_SYSTEM": os.devnull,
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "LC_ALL": "C.UTF-8",
                }
                with patch.object(os, "environ", env):
                    self.setup(tmp, turn)
                    try:
                        if turn == "doctor":
                            (self.root / "doneness.toml").write_text(
                                "".join(f"[adapters.{v}]\ncmd = {json.dumps(p)}\n" for v, p in self.paths.items())
                            )
                            report = doctor.examine(self.root, in_git=True, config_file=None)
                            write(self.folder / "doctor.json", report)
                            require(
                                {a["name"]: a["version"] for a in report["adapters"] if a["available"]} == PINS,
                                "doctor did not find pinned binaries",
                            )
                        elif turn == "loop":
                            self.run_loop()
                        else:
                            self.direct(turn)
                    finally:
                        trace = tmp / "hooks.jsonl"
                        if trace.is_file() and not trace.is_symlink():
                            write(self.folder / f"{turn}-hooks.jsonl", trace.read_text())
                        state = self.root / util.STATE_DIR
                        for file in state.rglob("*.json"):
                            if file.is_file() and not file.is_symlink() and file.resolve().is_relative_to(state):
                                write(self.folder / f"{turn}-{file.name}", file.read_text(errors="replace"))
                    for v in self.paths:
                        pin(v, self.data[v])


def artifacts(folder: Path) -> dict[str, str]:
    return {str(p.relative_to(folder)): sha(p) for p in folder.rglob("*") if p.is_file() and not p.is_symlink()}


def reviewed_head() -> str:
    env = {"PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    with patch.object(os, "environ", env):
        dirty = subprocess.run(
            ["git", "status", "--porcelain"], cwd=ROOT, env=env, check=True, capture_output=True, timeout=10
        )
        if dirty.stdout:
            raise Blocked("reviewed checkout must be clean")
        return gitio.head(ROOT) or ""


def run(n: int, vendor: str) -> int:
    if vendor not in MATRIX[n]:
        raise Blocked("wrong vendor selection for check")
    with locked():
        ledger = Ledger()
        attempt = util.new_id("trial")
        folder = AUDIT / attempt
        folder.mkdir()
        ledger.append("begin", attempt=attempt, check=n, vendor=vendor)
        status, reason = "PASS", "observations satisfied"
        try:
            selected = VENDORS if vendor == "both" else (vendor,)
            for v in selected:
                ledger.guard(v, BUDGET[n - 1], len(selected))
            data = qualify(selected, n)
            write(folder / "preflight.json", data)
            if not data["commit"] or data["commit"] != reviewed_head():
                raise Blocked("tested commit differs from review")
            with util.signal_handlers(), util.deadline(2100):
                Trial(n, vendor, ledger, folder, data).execute()
        except (errors.DeadlineReached, errors.Terminated, KeyboardInterrupt):
            ledger.append("stop", reason="interrupted or wall deadline")
            status, reason = "BLOCKED", ledger.stop
        except Failure as exc:
            status, reason = "FAIL", str(exc)
        except Blocked as exc:
            status, reason = "BLOCKED", str(exc)
        except Exception as exc:
            write(folder / "traceback.txt", traceback.format_exc())
            status, reason = "BLOCKED", f"incomplete evidence ({type(exc).__name__})"
        write(folder / "result.json", {"status": status, "reason": reason, "check": n, "vendor": vendor})
        ledger.append(
            "result", attempt=attempt, check=n, vendor=vendor, status=status, reason=reason, artifacts=artifacts(folder)
        )
        print(n, vendor, status, reason)
        return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[status]


def accounted(ledger: Ledger, row: Record) -> bool:
    """A result cannot substitute for a missing launch or an incomplete set of observations."""
    n = row["check"]
    launches = [r["vendor"] for r in ledger.rows if r["event"] == "launch" and r["attempt"] == row["attempt"]]
    if n == 1:
        return not launches and "doctor.json" in row["artifacts"]
    if any(f"{i + 1}/observation.json" not in row["artifacts"] for i in range(len(launches))):
        return False
    if n in (6, 7):
        return all(1 <= launches.count(v) <= 3 for v in VENDORS) and "verification.json" in row["artifacts"]
    return launches == [row["vendor"]] * BUDGET[n - 1]


def missing(ledger: Ledger, n: int, vendor: str) -> str:
    selected = VENDORS if vendor == "both" else (vendor,)
    try:
        for v in selected:
            ledger.guard(v, BUDGET[n - 1], len(selected))
        preflight(selected, n)
    except Blocked as exc:
        reason = str(exc)
        if reason == "missing private preflight" and BUDGET[n - 1]:
            reason += ", zero incremental spend unconfirmed"
        return reason
    except (OSError, KeyError, TypeError, ValueError):
        return "invalid preflight"
    return "awaiting observation on the qualified runner"


def report() -> int:
    with locked():
        ledger = Ledger()
        attempts = {r["attempt"]: r.copy() for r in ledger.rows if r["event"] in ("begin", "result")}
        latest = {(r["check"], r["vendor"]): r for r in attempts.values()}
        history = [r for r in ledger.rows if r["event"] in ("resolve", "stop") or r.get("role") == "external review"]
        stop = ledger.stop or ("interrupted launch" if ledger.pending else "")
        failures = []
        for row in attempts.values():
            folder = AUDIT / row["attempt"]
            if row.get("status") == "FAIL" and row is not latest[row["check"], row["vendor"]]:
                failures.append(f"{row['check']} {row['vendor']} ({row['attempt']})")
            if row["event"] == "begin":
                row.update(status="BLOCKED", reason="interrupted before result")
            elif not row["artifacts"] or row["artifacts"] != artifacts(folder):
                row.update(recorded_status=row["status"], status="BLOCKED", reason="missing or changed artifacts")
            elif row["status"] == "PASS" and not accounted(ledger, row):
                row.update(status="BLOCKED", reason="incomplete invocation accounting")
        rows: list[Record] = []
        lines = ["| Check | CLI | Result | Reason | Next action |", "|---|---|---|---|---|"]
        versions = set()
        for n, vs in MATRIX.items():
            for vendor in vs:
                row = latest.get((n, vendor), {})
                if not row:
                    row = {"check": n, "vendor": vendor, "status": "BLOCKED", "reason": missing(ledger, n, vendor)}
                if row["status"] == "PASS":
                    data = read(AUDIT / row["attempt"] / "preflight.json")
                    versions.add(data["commit"])
                    for v in VENDORS if vendor == "both" else (vendor,):
                        versions.add((v, data[v]["version"], data[v]["sha256"]))
                    action = "Retain evidence"
                elif stop:
                    action = "Investigate stop and document resolution before retry"
                elif "cap" in row["reason"]:
                    action = "Stop, no launch within remaining budget"
                elif "attempt" in row:
                    action = "Inspect attempt evidence and address cause before retry"
                else:
                    action = f"Verify prerequisites and run check {n} with --vendor {vendor}"
                row["next_action"] = action
                lines.append(f"| {n} {CHECKS[n - 1]} | {vendor} | {row['status']} | {row['reason']} | {action} |")
                rows.append(row)
        ready = all(r["status"] == "PASS" for r in rows)
        if ready and len(versions) != 3:
            stop = stop or "inconsistent commit or binaries"
        gate = "gate 4 ready for owner sign-off" if ready and not stop else "gate 4 remains open"
        if failures:
            gate += " · earlier FAIL attempts: " + ", ".join(failures)
        lines.extend(["", gate, stop, "", "## Attempts"])
        for row in attempts.values():
            status = row.get("recorded_status", row["status"])
            lines.append(f"- {row['attempt']} · {row['check']} {row['vendor']} · {status} · {row['reason']}")
        lines.extend(["", "## Reservations, stops and resolutions"])
        for event in history:
            label = "reserve " + event["vendor"] if event["event"] == "launch" else event["event"]
            lines.append(f"- {event['at']} · {label} · {event.get('note') or event.get('reason')}")
        write(
            AUDIT / "results.json",
            {"gate": gate, "stop": stop, "checks": rows, "attempts": list(attempts.values()), "history": history},
        )
        write(AUDIT / "results.md", "\n".join(lines) + "\n")
        print("\n".join(lines))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    for name in ("plan", "replay", "report"):
        commands.add_parser(name)
    reserve = commands.add_parser("reserve", allow_abbrev=False)
    reserve.add_argument("--vendor", choices=VENDORS, required=True)
    reserve.add_argument("--note", required=True)
    commands.add_parser("resolve", allow_abbrev=False).add_argument("--note", required=True)
    live = commands.add_parser("run", allow_abbrev=False)
    live.add_argument("--live", action="store_true", required=True)
    live.add_argument("--vendor", choices=[*VENDORS, "both"], required=True)
    live.add_argument("--check", type=int, choices=range(1, 13), required=True)
    args = parser.parse_args(argv)
    try:
        if args.command in ("reserve", "resolve"):
            return account(args.note, getattr(args, "vendor", None))
        if args.command == "run":
            return run(args.check, args.vendor)
        if args.command == "replay":
            return replay()
        if args.command == "report":
            return report()
        return plan()
    except Blocked as exc:
        print("BLOCKED", exc, file=sys.stderr)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print("BLOCKED: invalid evidence", type(exc).__name__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
