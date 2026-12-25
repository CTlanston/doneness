"""The command line: argument parsing, exit codes, and the guard around everything else.

Modules are imported inside the commands that need them. A Stop hook runs on every turn of an agent, so what a
command does not use should not cost it any time.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import sys
import traceback
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import doneness
from doneness import errors, util
from doneness.errors import DonenessError, UsageError

if TYPE_CHECKING:
    from doneness.gates import Claim
    from doneness.verify import Options

EPILOG = """\
exit codes: 0 done · 1 not done · 2 usage · 3 unproven · 4 escalated · 5 aborted · 70 internal error · 75 busy

new here?   doneness demo      sixty seconds, offline, no API key
"""

# Which configuration key each flag sets. A flag that is not given leaves its key alone.
_FLAG_KEYS = {
    "test_cmd": "check.test_cmd",
    "kind": "check.kind",
    "strict": "check.strict",
    "fail_fast": "check.fail_fast",
    "test_timeout": "check.timeout_s",
    "max_probes": "check.placebo.max_functions",
    "probe_budget": "check.placebo.budget_s",
    "require_full_probe": "check.placebo.require_full",
    "author": "run.author",
    "reviewer": "run.reviewer",
    "review": "run.review",
    "allow_same_family": "run.allow_same_family",
    "max_rounds": "run.max_rounds",
    "swap_after": "run.swap_after",
    "max_swaps": "run.max_swaps",
    "max_minutes": "run.max_minutes",
    "step_timeout": "guard.step_timeout_s",
    "idle_timeout": "guard.idle_timeout_s",
    "max_rss_mb": "guard.max_rss_mb",
    "min_free_mb": "guard.min_free_mb",
    "slot_wait": "guard.slot_wait_s",
}


# --------------------------------------------------------------------------------------------------------------
# Output


class _LastingStream(io.FileIO):
    """Standard output or error whose reader may leave early, as in ``doneness run | head``.

    Whoever read it has seen enough. That must not stop a run, change an exit code or end in a traceback.
    """

    def write(self, data: Any) -> int:
        try:
            return super().write(data)
        except BrokenPipeError:
            return len(data)


def _lasting(stream: Any) -> Any:
    try:
        stream.flush()
        raw = _LastingStream(stream.fileno(), "w", closefd=False)
    except (AttributeError, OSError, ValueError):  # closed, or captured by whoever called main()
        return stream
    # A terminal that cannot show "✔" is not a reason to fail either.
    return io.TextIOWrapper(
        io.BufferedWriter(raw), encoding=stream.encoding, errors="replace", line_buffering=stream.line_buffering
    )


@contextlib.contextmanager
def _lasting_streams() -> Iterator[None]:
    before = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = (_lasting(stream) for stream in before)
    try:
        yield
    finally:
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(AttributeError, OSError, ValueError):
                stream.flush()
        sys.stdout, sys.stderr = before


def _print(text: str = "") -> None:
    print(text, flush=True)


def _print_json(value: Any) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    _print(util.pretty_json(value))


def _warn(message: str) -> None:
    print(f"doneness: {message}", file=sys.stderr)


def _colour(args: argparse.Namespace) -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR") and not args.no_color


class _Progress:
    """Says on stderr what is going on: line by line with -v, on one changing line on a terminal, or not at all."""

    def __init__(self, args: argparse.Namespace):
        self._verbose = args.verbose
        self._live = sys.stderr.isatty() and not args.quiet and not args.verbose

    def __call__(self, message: str) -> None:
        if self._verbose:
            print(f"… {message}", file=sys.stderr, flush=True)
        elif self._live:
            print(f"\r\x1b[K… {util.one_line(message, 76)}", end="", file=sys.stderr, flush=True)

    def clear(self) -> None:
        if self._live:
            print("\r\x1b[K", end="", file=sys.stderr, flush=True)


def _shown(path: Path) -> str:
    """A path as short as it can be typed from here."""
    relative = os.path.relpath(path)
    return str(path) if relative.startswith("..") else relative


# --------------------------------------------------------------------------------------------------------------
# Input shared by several commands


def _directory(args: argparse.Namespace, path: str | None = None) -> Path:
    given = Path(args.directory or ".") / (path or ".")
    if given.is_file():
        raise UsageError(f"{given} is a file; to check listed files use --changed {path or given}")
    if not given.is_dir():
        raise UsageError(f"no such directory: {given}")
    return Path(os.path.realpath(given))


def _workspace(args: argparse.Namespace, path: str | None = None) -> tuple[Path, bool]:
    from doneness import verify

    return verify.workspace_root(_directory(args, path))


def _overlay(args: argparse.Namespace) -> dict[str, Any]:
    """The flags that were given, in the shape of the configuration file."""
    overlay: dict[str, Any] = {}
    for flag, key in _FLAG_KEYS.items():
        value = getattr(args, flag, None)
        if value is not None:
            *tables, name = key.split(".")
            table = overlay
            for part in tables:
                table = table.setdefault(part, {})
            table[name] = value
    return overlay


def _read_text(path: str, flag: str) -> str:
    if path == "-":
        return sys.stdin.read()
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise UsageError(f"{flag}: cannot read {path}: {exc.strerror}") from exc


def _claim(args: argparse.Namespace) -> Claim | None:
    from doneness.gates import Claim

    if args.claim is not None:
        return Claim(args.claim, "arg")
    if args.claim_file is not None:
        return Claim(_read_text(args.claim_file, "--claim-file"), "stdin" if args.claim_file == "-" else "file")
    return None


def _options(args: argparse.Namespace, directory: Path) -> Options:
    from doneness import scope, verify

    skip = verify.check_gate_names(args.skip)
    if args.no_exec:
        skip |= frozenset(verify.EXECUTION_GATES)
    return verify.Options(
        selection=scope.Selection(args.base, tuple(args.changed) if args.changed else None, args.all),
        only=verify.check_gate_names(args.only),
        skip=skip,
        trust_config=args.trust_config,
        trust_waivers=args.trust_waivers,
        claim=_claim(args),
        cwd=directory,
    )


# --------------------------------------------------------------------------------------------------------------
# Commands


def _cmd_check(args: argparse.Namespace) -> int:
    if args.hook:
        from doneness import hooks

        return hooks.stop(args.directory, args.config, _overlay(args))
    from doneness import ledger, receipt, verify

    directory = _directory(args, args.path)
    root, in_git = verify.workspace_root(directory)
    options, overlays, progress = _options(args, directory), [_overlay(args)], _Progress(args)
    folder = None if args.no_receipt else root / util.STATE_DIR / "receipts"
    if args.receipt_dir and folder:
        folder = directory / args.receipt_dir
    with verify.exclusive(root, _warn):
        cfg, notice = verify.governing_config(root, options, overlays, config_file=args.config, in_git=in_git)
        check, document, path = receipt.issue(
            root, cfg, options, in_git=in_git, directory=folder, notices=[notice] if notice else [], progress=progress
        )
        ledger.workspace_ledger(root).append("check.finished", receipt.event(check, document))
    progress.clear()

    style, shown = receipt.Style(_colour(args)), _shown(path) if path else None
    if args.format == "json":
        _print_json(document)
    elif args.format == "md":
        _print(receipt.as_markdown(document).rstrip("\n"))
    elif args.quiet:
        _print(receipt.verdict_line(document, style) + (f" · receipt {shown}" if shown else ""))
    else:
        _print(receipt.as_text(document, shown, style, util.invocation()).rstrip("\n"))
    return verify.EXIT_CODES[check.verdict]


def _cmd_run(args: argparse.Namespace) -> int:
    from doneness import loop, receipt
    from doneness.adapters.mock import Scenario

    scenario = Scenario.load(args.scenario) if args.scenario else None
    if args.task_file is not None:
        task = _read_text(args.task_file, "--task-file")
    else:
        task = args.task if args.task is not None else scenario.task if scenario else ""
    progress = _Progress(args)
    live = sys.stderr if args.format == "json" else sys.stdout

    def say(line: str = "") -> None:
        progress.clear()
        if not args.quiet:
            print(line, file=live, flush=True)

    prepared = loop.prepare(
        _directory(args),
        task,
        overlays=[scenario.overlay() if scenario else {}, _overlay(args)],
        config_file=args.config,
        scenario=scenario,
        allow_dirty=args.allow_dirty,
        say=say,
        warn=_warn,
        progress=progress,
        style=receipt.Style(_colour(args) and args.format == "text"),
    )
    outcome = prepared.run()
    say(f"  run record  {_shown(outcome.path)}")
    if args.format == "json":
        _print_json(outcome.document)
    elif args.quiet:
        _print(loop.final_line(outcome.document))
    return outcome.exit_code


def _cmd_guard(args: argparse.Namespace) -> int:
    from doneness import config, proc, receipt, slots

    if not args.argv:
        raise UsageError("guard: put the command after `--`, as in: doneness guard -- make test")
    directory = _directory(args)
    root, _ = _workspace(args)
    guard = config.load(root, args.config, [_overlay(args)]).guard
    limits = proc.Limits(
        wall_s=guard.step_timeout_s,
        idle_s=guard.idle_timeout_s or None,
        max_rss_kb=guard.max_rss_mb * 1024 or None,
        min_free_kb=guard.min_free_mb * 1024 or None,
        max_output_bytes=guard.max_output_mb * 1024 * 1024,
        kill_grace_s=guard.kill_grace_s,
        poll_s=guard.poll_interval_s,
    )
    count = guard.max_concurrent_runs
    slot = (
        contextlib.nullcontext()
        if args.no_slot
        else slots.run_slot(
            count, guard.slot_wait_s, waiting=lambda: _warn(f"all {util.plural(count, 'run slot')} in use; waiting")
        )
    )
    as_json = args.format == "json"
    with slot:
        result = proc.run_supervised(
            args.argv,
            cwd=directory,
            env=util.base_env(),
            stdin_bytes=None,
            limits=limits,
            stdout_path=None,
            stderr_path=None,
            stdout_sink=(sys.stderr if as_json else sys.stdout).buffer,
            stderr_sink=sys.stderr.buffer,
            inherit_stdin=not sys.stdin.isatty(),
        )
    code = errors.EXIT_GUARD_KILLED if result.killed else result.exit_code
    if code is None:
        code = 128 + (result.signal or 0)  # as a shell reports a command that a signal ended
    if as_json:
        _print_json(
            {
                "schema": "doneness.guard/v1",
                "exit_code": code,
                "killed": result.killed,
                "detail": result.describe_kill() or None,
                "signal": result.signal,
                "duration_ms": result.duration_ms,
                "peak_rss_kb": result.peak_rss_kb,
                "sampler": result.sampler,
            }
        )
    elif not args.quiet:
        peak = f"peak {result.peak_rss_kb // 1024} MB" if result.peak_rss_kb else "peak memory unknown"
        ending = f"killed: {result.describe_kill()}" if result.killed else f"exit {code}"
        _warn(f"guard · {receipt.seconds(result.duration_ms)} · {peak} · {ending}")
    return code


def _cmd_replay(args: argparse.Namespace) -> int:
    from doneness import config, receipt, verify

    root, _ = _workspace(args)
    path, document = receipt.find(root, args.ref, receipts_only=True)
    receipt.require_intact(path, document)
    number, finding = receipt.pick(document, args.finding)
    with verify.exclusive(root, _warn):
        cfg = config.load(root, args.config)
        _print(f"{document['id']}  #{number} {finding['rule']}: {finding['message']}")
        reproduced = receipt.replay(root, cfg, document, finding, sys.stdout)
    return errors.EXIT_OK if reproduced else errors.EXIT_NOT_DONE


def _cmd_status(args: argparse.Namespace) -> int:
    from doneness import loop

    root, _ = _workspace(args)
    status = loop.status(root, args.run_id)
    if args.format == "json":
        _print_json(status)
    else:
        _print("\n".join(loop.status_lines(status)))
    return errors.EXIT_OK


def _cmd_log(args: argparse.Namespace) -> int:
    from doneness import ledger, loop

    root, _ = _workspace(args)
    audit = ledger.audit(loop.find_run(root, args.run_id) / ledger.FILE_NAME)
    for event in audit.events:
        _print(util.canonical_json(event).decode("utf-8") if args.jsonl else loop.describe_event(event))
    if not audit.ok:
        _warn(f"the ledger is damaged: event {audit.bad_seq} {audit.problem}")
    return errors.EXIT_OK


def _cmd_receipt(args: argparse.Namespace) -> int:
    from doneness import loop, receipt

    root, _ = _workspace(args)
    if args.action == "verify":
        try:
            path, document = receipt.find(root, args.ref)
            problems = receipt.problems_in(path, document)
        except receipt.Malformed as exc:
            path, problems = exc.path, [str(exc)]
        for problem in problems:
            _print(f"{_shown(path)}: {problem}")
        if not problems:
            _print(f"valid: {document['id']} · sha256 {document['integrity']['digest']}")
        return errors.EXIT_NOT_DONE if problems else errors.EXIT_OK
    path, document = receipt.find(root, args.ref)
    if args.format == "json":
        _print_json(document)
    elif document["schema"] == receipt.RUN_SCHEMA:
        _print(loop.as_markdown(document, path.parent).rstrip("\n"))
    else:
        _print(receipt.as_markdown(document).rstrip("\n"))
    return errors.EXIT_OK


def _cmd_rules(args: argparse.Namespace) -> int:
    from doneness import rules

    if args.format == "json":
        _print_json(rules.as_json())
    else:
        _print((rules.as_markdown() if args.format == "md" else rules.as_text()).rstrip("\n"))
    return errors.EXIT_OK


def _cmd_init(args: argparse.Namespace) -> int:
    from doneness import initcmd

    root, in_git = _workspace(args)
    _print(initcmd.run(root, in_git=in_git, force=args.force))
    return errors.EXIT_OK


def _cmd_doctor(args: argparse.Namespace) -> int:
    from doneness import doctor

    root, in_git = _workspace(args)
    report = doctor.examine(root, in_git=in_git, config_file=args.config)
    if args.format == "json":
        _print_json(report)
    else:
        _print(doctor.as_text(report))
    return errors.EXIT_NOT_DONE if report["problems"] else errors.EXIT_OK


def _cmd_demo(args: argparse.Namespace) -> int:
    from doneness import demo, receipt

    as_json = args.format == "json"
    results = demo.play(
        demo.STORIES if args.story == "all" else (args.story,),
        out=sys.stderr if as_json else sys.stdout,
        style=receipt.Style(_colour(args) and not as_json),
        clean=args.clean,
        pace=sys.stdout.isatty() and not as_json if args.pace is None else args.pace,
    )
    if as_json:
        _print_json({"schema": "doneness.demo/v1", "stories": results})
    return errors.EXIT_OK if all(result["as_scripted"] for result in results) else errors.EXIT_NOT_DONE


def _cmd_bench(args: argparse.Namespace) -> int:
    from doneness import bench

    progress = _Progress(args)
    report = bench.run(args.corpus, pattern=args.filter, ablate=args.ablate, progress=progress)
    progress.clear()
    if args.format == "json":
        _print_json(bench.as_json(report))
    else:
        _print((bench.as_markdown(report) if args.format == "md" else bench.as_text(report)).rstrip("\n"))
    if not args.check:
        return errors.EXIT_OK
    for line in bench.verdict_lines(report):
        print(line, file=sys.stdout if args.format == "text" else sys.stderr)
    return errors.EXIT_NOT_DONE if report.deviations else errors.EXIT_OK


# --------------------------------------------------------------------------------------------------------------
# Parser


def _add_globals(parser: argparse.ArgumentParser, *, top: bool) -> None:
    """The global options, accepted before and after the command. The copy after it must not reset the first."""

    def default(value: Any) -> Any:
        return value if top else argparse.SUPPRESS

    group = parser.add_argument_group("global options")
    group.add_argument("-C", dest="directory", metavar="DIR", default=default(None), help="work in DIR")
    group.add_argument(
        "--config", metavar="FILE", default=default(None), help="use FILE instead of the workspace's doneness.toml"
    )
    group.add_argument("--no-color", action="store_true", default=default(False), help="plain output")
    loudness = group.add_mutually_exclusive_group()
    loudness.add_argument("-q", "--quiet", action="store_true", default=default(False), help="only the result")
    loudness.add_argument("-v", "--verbose", action="store_true", default=default(False), help="say every step")


def _comma_list(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def _add_format(parser: Any, *choices: str) -> None:
    parser.add_argument("--format", choices=choices, default=choices[0], help=f"output format (default {choices[0]})")


def _add_evidence(parser: Any) -> None:
    parser.add_argument(
        "--test-cmd", metavar="CMD", help="the project's test command (default: configured or detected)"
    )


def _add_probe_limits(parser: Any) -> None:
    parser.add_argument("--max-probes", type=int, metavar="N", help="probe at most N functions")
    parser.add_argument("--probe-budget", type=float, metavar="SECONDS", help="stop starting probes after SECONDS")


def _add_check(commands: Any) -> None:
    parser = _command(commands, "check", _cmd_check, "verify the current change; the gate", "[PATH]")
    parser.add_argument("path", nargs="?", metavar="PATH", help="directory to check (default: the current one)")
    group = parser.add_argument_group("scope (default: uncommitted work, else the last commit)")
    choice = group.add_mutually_exclusive_group()
    choice.add_argument("--base", metavar="REV", help="everything since the work left REV (the merge base)")
    choice.add_argument("--changed", nargs="+", metavar="PATH", help="the listed files and directories, whole")
    choice.add_argument("--all", action="store_true", help="every file of the project")
    group = parser.add_argument_group("evidence")
    _add_evidence(group)
    choice = group.add_mutually_exclusive_group()
    choice.add_argument("--claim", metavar="TEXT", help="what the agent said about its work")
    choice.add_argument("--claim-file", metavar="FILE", help="read the claim from FILE; - is standard input")
    group.add_argument("--kind", choices=("auto", "behavior", "refactor"), help="is behaviour meant to change?")
    group = parser.add_argument_group("gates")
    group.add_argument("--only", type=_comma_list, default=[], metavar="GATE[,GATE]", help="run only these gates")
    group.add_argument("--skip", type=_comma_list, default=[], metavar="GATE[,GATE]", help="leave these gates out")
    group.add_argument("--no-exec", action="store_true", help="same as --skip exec,revert,placebo")
    group.add_argument("--fail-fast", action="store_true", default=None, help="no probes once a static gate blocks")
    group = parser.add_argument_group("placebo probe")
    _add_probe_limits(group)
    group.add_argument("--require-full-probe", action="store_true", default=None, help="unprobed functions are gaps")
    group = parser.add_argument_group("policy")
    group.add_argument("--strict", action="store_true", default=None, help="warnings and gaps block too")
    group.add_argument("--trust-config", action="store_true", help="accept a doneness.toml that this change edits")
    group.add_argument("--trust-waivers", action="store_true", help="accept the waivers that this change adds")
    group = parser.add_argument_group("limits")
    group.add_argument("--timeout", dest="test_timeout", type=float, metavar="SECONDS", help="for one test run")
    group.add_argument("--max-rss-mb", type=int, metavar="N", help="memory cap for one test run")
    group = parser.add_argument_group("output")
    _add_format(group, "text", "json", "md")
    group.add_argument("--receipt-dir", metavar="DIR", help="write the receipt to DIR")
    group.add_argument("--no-receipt", action="store_true", help="write no receipt")
    group.add_argument("--hook", choices=("stop",), help="act as an agent's Stop hook: JSON in, JSON out")


def _add_run(commands: Any) -> None:
    parser = _command(commands, "run", _cmd_run, "author, check, review and fix, under guardrails")
    group = parser.add_argument_group("task")
    choice = group.add_mutually_exclusive_group()
    choice.add_argument("--task", metavar="TEXT", help="what the author should do")
    choice.add_argument("--task-file", metavar="FILE", help="read the task from FILE; - is standard input")
    group = parser.add_argument_group("roles (claude, codex, NAME:MODEL, or an [adapters.NAME] table)")
    group.add_argument("--author", metavar="SPEC", help="the agent that writes")
    group.add_argument("--reviewer", metavar="SPEC", help="the agent that reviews")
    group.add_argument("--no-review", dest="review", action="store_const", const=False, help="stop at a green gate")
    group.add_argument("--allow-same-family", action="store_true", default=None, help="one vendor in both roles")
    group = parser.add_argument_group("policy")
    group.add_argument("--max-rounds", type=int, metavar="N", help="ask for a human after N rounds")
    group.add_argument("--swap-after", type=int, metavar="K", help="swap roles when a blocker survives K fixes")
    group.add_argument("--max-swaps", type=int, metavar="N", help="swap at most N times")
    group.add_argument("--max-minutes", type=float, metavar="M", help="time for the whole run")
    group.add_argument("--kind", choices=("behavior", "refactor"), help="is behaviour meant to change?")
    group = parser.add_argument_group("check")
    _add_evidence(group)
    group.add_argument("--strict", action="store_true", default=None, help="warnings and gaps block too")
    _add_probe_limits(group)
    group = parser.add_argument_group("guardrails, per step")
    group.add_argument("--step-timeout", type=float, metavar="S", help="wall time")
    _add_guardrails(group)
    group.add_argument("--no-wait", dest="slot_wait", action="store_const", const=0, help="exit 75 if no slot is free")
    group = parser.add_argument_group("other")
    group.add_argument("--scenario", metavar="FILE", help="scripted agents for mock:<id>")
    group.add_argument("--allow-dirty", action="store_true", help="start from a tree with uncommitted changes")
    _add_format(group, "text", "json")


def _add_guardrails(parser: Any) -> None:
    parser.add_argument("--idle-timeout", type=float, metavar="S", help="time without output or CPU use; 0 is off")
    parser.add_argument("--max-rss-mb", type=int, metavar="N", help="memory cap for the process group; 0 is off")
    parser.add_argument("--min-free-mb", type=int, metavar="N", help="free memory the machine must keep; 0 is off")


def _add_guard(commands: Any) -> None:
    summary = "run any command under the guardrails alone"
    parser = _command(commands, "guard", _cmd_guard, summary, "-- COMMAND [ARG ...]")
    parser.add_argument("--timeout", dest="step_timeout", type=float, metavar="S", help="wall time")
    _add_guardrails(parser)
    parser.add_argument("--no-slot", action="store_true", help="do not take one of the machine's run slots")
    parser.add_argument("--no-wait", dest="slot_wait", action="store_const", const=0, help="exit 75 if no slot is free")
    _add_format(parser, "text", "json")
    parser.set_defaults(argv=[])


def _command(commands: Any, name: str, run: Any, summary: str, arguments: str = "") -> argparse.ArgumentParser:
    usage = f"doneness {name} [options] {arguments}".rstrip()
    parser: argparse.ArgumentParser = commands.add_parser(name, help=summary, description=summary, usage=usage)
    parser.set_defaults(run=run)
    return parser


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="doneness",
        usage="doneness [-C DIR] [--config FILE] [--no-color] [-q | -v] COMMAND [options]",
        description="A placebo test for agent-written code: if the tests still pass with the code stubbed out, "
        "it isn't done.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"doneness {doneness.__version__}")
    _add_globals(parser, top=True)
    commands = parser.add_subparsers(dest="command", metavar="command", title="commands", prog="doneness")

    demo = _command(commands, "demo", _cmd_demo, "a scripted story: offline, no API key", "[STORY]")
    stories = ("fake", "loop", "swap", "guard", "all")
    demo.add_argument(
        "story",
        nargs="?",
        default="fake",
        choices=stories,
        metavar="STORY",
        help=f"{', '.join(stories)} (default: fake)",
    )
    demo.add_argument("--clean", action="store_true", help="delete the demo project afterwards")
    demo.add_argument("--pace", action=argparse.BooleanOptionalAction, help="pause between stages (default: on a tty)")
    _add_format(demo, "text", "json")

    _add_check(commands)
    _add_run(commands)
    _add_guard(commands)

    replay = _command(commands, "replay", _cmd_replay, "run one recorded experiment again and watch", "[REF]")
    replay.add_argument("ref", nargs="?", metavar="REF", help="receipt path, receipt id or run id (default: latest)")
    replay.add_argument("--finding", metavar="N", help="number or fingerprint (default: the first experiment)")

    status = _command(commands, "status", _cmd_status, "state of the latest run, or of the given one", "[RUN_ID]")
    status.add_argument("run_id", nargs="?", metavar="RUN_ID", help="run id (default: latest)")
    _add_format(status, "text", "json")

    log = _command(commands, "log", _cmd_log, "events of the latest run, or of the given one", "[RUN_ID]")
    log.add_argument("run_id", nargs="?", metavar="RUN_ID", help="run id (default: latest)")
    log.add_argument("--jsonl", action="store_true", help="raw ledger lines")

    summary = "show a receipt, or verify that nobody edited it"
    receipt = _command(commands, "receipt", _cmd_receipt, summary, "{show,verify} [REF]")
    receipt.add_argument("action", choices=("show", "verify"), metavar="{show,verify}", help="what to do with it")
    receipt.add_argument("ref", nargs="?", metavar="REF", help="path, receipt id or run id (default: latest)")
    _add_format(receipt, "md", "json")

    rules = _command(commands, "rules", _cmd_rules, "the rule catalogue")
    _add_format(rules, "text", "json", "md")

    init = _command(commands, "init", _cmd_init, "write doneness.toml; print hook and CI snippets")
    init.add_argument("--force", action="store_true", help="overwrite an existing doneness.toml")

    doctor = _command(commands, "doctor", _cmd_doctor, "report on the environment; repair after a crash")
    _add_format(doctor, "text", "json")

    bench = _command(commands, "bench", _cmd_bench, "run the benchmark corpus")
    bench.add_argument("--corpus", metavar="DIR", help="corpus directory (default: the one shipped with doneness)")
    bench.add_argument("--filter", metavar="GLOB", help="only cases whose file name matches, e.g. 'F0*'")
    bench.add_argument("--check", action="store_true", help="compare outcomes with what each case expects")
    bench.add_argument("--ablate", action="store_true", help="also run without the probes, to show what they add")
    _add_format(bench, "text", "json", "md")

    for command in commands.choices.values():
        _add_globals(command, top=False)
    return parser


def _parse(argv: list[str]) -> argparse.Namespace:
    """Parse, with everything after ``guard … --`` taken literally."""
    parser = _parser()
    if "--" in argv and "guard" in argv[: argv.index("--")]:
        cut = argv.index("--")
        args = parser.parse_args(argv[:cut])
        if args.command == "guard":
            args.argv = argv[cut + 1 :]
            return args
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        raise SystemExit(errors.EXIT_USAGE)
    return args


# --------------------------------------------------------------------------------------------------------------
# Entry points


def _require_posix(command: str) -> None:
    if command == "rules":
        return
    try:
        import fcntl  # noqa: F401
    except ImportError:
        raise UsageError("doneness needs a POSIX system (Linux, macOS, WSL)") from None


def _guarded(argv: list[str]) -> int:
    """Run a command. Whatever goes wrong gets an exit code that nobody can mistake for a verdict."""
    try:
        with util.signal_handlers():
            args = _parse(argv)
            _require_posix(args.command)
            code: int = args.run(args)
            return code
    except SystemExit as exc:  # from argparse
        return exc.code if isinstance(exc.code, int) else errors.EXIT_OK
    except DonenessError as exc:
        _warn(str(exc))
        return exc.exit_code
    except KeyboardInterrupt:
        _warn("interrupted")
        return errors.EXIT_SIGINT
    except errors.Terminated:
        _warn("terminated")
        return errors.EXIT_SIGTERM
    except Exception:
        traceback.print_exc()
        _warn("internal error. This is a bug in doneness, not a verdict on your change.")
        return errors.EXIT_INTERNAL


def main(argv: Sequence[str] | None = None) -> int:
    """Run the tool and return its exit code."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    with _lasting_streams():
        code = _guarded(arguments)
    if code != errors.EXIT_OK and any(argument.startswith("--hook") for argument in arguments):
        return 1  # agents take exit code 2 from a hook as "blocked", and a broken hook must not block
    return code


def entrypoint() -> None:
    """The ``doneness`` console script."""
    raise SystemExit(main())
