"""Small helpers that know nothing about gates, agents or verdicts."""

from __future__ import annotations

import contextlib
import datetime
import functools
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import threading
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from doneness.errors import DeadlineReached, Terminated, UsageError

STATE_DIR = ".doneness"

# --------------------------------------------------------------------------------------------------------------
# Hashing and canonical JSON


def _reject_floats(obj: Any, path: str = "$") -> None:
    if isinstance(obj, float):
        raise TypeError(f"float at {path}: hashed documents hold integers only")
    if isinstance(obj, dict):
        for key, value in obj.items():
            _reject_floats(value, f"{path}.{key}")
    elif isinstance(obj, (list, tuple)):
        for i, value in enumerate(obj):
            _reject_floats(value, f"{path}[{i}]")


def canonical_json(obj: Any) -> bytes:
    """Serialise ``obj`` to the one byte string that every hash in the project is taken over.

    Floats are refused: their text form is a frequent source of hashes that differ for equal documents.
    """
    _reject_floats(obj)
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    # Lone surrogates come from file names that are not UTF-8. "backslashreplace" turns them into the JSON
    # escape for the same code point, so the result is still valid JSON and still round-trips.
    return text.encode("utf-8", "backslashreplace")


def pretty_json(obj: Any) -> str:
    text = json.dumps(obj, indent=2, ensure_ascii=False)
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8", "backslashreplace"))


def sha256_file(path: str | os.PathLike[str]) -> str | None:
    """Hash a regular file, or return None when there is nothing to read."""
    try:
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError, PermissionError):
        return None


def without_floats(obj: Any) -> Any:
    """Copy ``obj`` with integral floats turned into ints and other floats into decimal strings."""
    if isinstance(obj, float):
        return int(obj) if obj.is_integer() else repr(obj)
    if isinstance(obj, dict):
        return {key: without_floats(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [without_floats(value) for value in obj]
    return obj


# --------------------------------------------------------------------------------------------------------------
# Identifiers and time


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def iso_seconds(moment: datetime.datetime | None = None) -> str:
    return (moment or utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_millis(moment: datetime.datetime | None = None) -> str:
    moment = moment or utc_now()
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def new_id(prefix: str, moment: datetime.datetime | None = None) -> str:
    return f"{prefix}_{(moment or utc_now()).strftime('%Y%m%dT%H%M%SZ')}_{os.urandom(4).hex()}"


# --------------------------------------------------------------------------------------------------------------
# Files


def atomic_write(path: str | os.PathLike[str], data: bytes | str, *, fsync: bool = False) -> None:
    """Write a whole file so that a reader sees either the old content or the new, never a part."""
    target = Path(path)
    if isinstance(data, str):
        data = data.encode("utf-8", "backslashreplace")
    tmp = target.with_name(f".{target.name}.{os.urandom(4).hex()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)  # the umask applies, unlike with mkstemp
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    if fsync:
        fsync_dir(target.parent)


def fsync_dir(path: str | os.PathLike[str]) -> None:
    """Flush a directory entry. Not every file system supports it, and then there is nothing to do."""
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def read_bytes(path: str | os.PathLike[str]) -> bytes | None:
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def state_dir(root: str | os.PathLike[str]) -> Path:
    """Return ``<root>/.doneness``, creating it with a .gitignore that hides all of it from git."""
    path = Path(root) / STATE_DIR
    ignore = path / ".gitignore"
    if not ignore.exists():
        try:
            path.mkdir(exist_ok=True)
            ignore.write_text("*\n", encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"cannot create {path}: {exc.strerror or exc}") from exc
    return path


def home_dir() -> Path:
    """Machine-wide state: ``$DONENESS_HOME``, else ``~/.doneness``."""
    configured = os.environ.get("DONENESS_HOME")
    return Path(configured) if configured else Path.home() / STATE_DIR


# --------------------------------------------------------------------------------------------------------------
# Glob matching with "**"


def _segment_regex(segment: str) -> str:
    out = []
    i = 0
    while i < len(segment):
        char = segment[i]
        if char == "*":
            while i + 1 < len(segment) and segment[i + 1] == "*":
                i += 1
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = segment.find("]", i + 2)
            if end == -1:
                out.append(r"\[")
            else:
                body = segment[i + 1 : end].replace("\\", r"\\")
                body = "^" + body[1:] if body[0] in "!^" else body
                out.append(f"[{body}]")
                i = end
        else:
            out.append(re.escape(char))
        i += 1
    return "".join(out)


@functools.lru_cache(maxsize=1024)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    segments = pattern.split("/")
    out = []
    for i, segment in enumerate(segments):
        last = i == len(segments) - 1
        if segment == "**":
            out.append(".+" if last else "(?:[^/]+/)*")
        else:
            out.append(_segment_regex(segment) + ("" if last else "/"))
    return re.compile("".join(out), re.DOTALL)


def glob_match(pattern: str, path: str) -> bool:
    """Match a relative POSIX path. ``**`` spans segments, ``*`` stays inside one.

    A pattern without ``/`` also matches the basename, so ``conftest.py`` finds it at any depth.
    """
    regex = _glob_regex(pattern)
    if regex.fullmatch(path):
        return True
    return "/" not in pattern and regex.fullmatch(path.rsplit("/", 1)[-1]) is not None


def first_match(patterns: Iterable[str], path: str) -> str | None:
    """Return the first pattern that matches ``path``, or None."""
    return next((pattern for pattern in patterns if glob_match(pattern, path)), None)


def matches_any(patterns: Iterable[str], path: str) -> bool:
    return first_match(patterns, path) is not None


def walk_files(root: str | os.PathLike[str], exclude: Iterable[str] = ()) -> Iterator[str]:
    """Yield relative POSIX paths of the files under ``root`` in sorted order.

    Excluded directories are not entered and symlinked directories are not followed.
    """
    exclude = tuple(exclude)

    def visit(directory: str, prefix: str) -> Iterator[str]:
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            return
        for entry in entries:
            rel = prefix + entry.name
            if entry.is_dir(follow_symlinks=False):
                # A directory is excluded when everything in it is: test an improbable child name.
                if not matches_any(exclude, f"{rel}/\x01"):
                    yield from visit(entry.path, rel + "/")
            elif not matches_any(exclude, rel):
                yield rel

    yield from visit(os.fspath(root), "")


# --------------------------------------------------------------------------------------------------------------
# Text

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def plain_output(text: str) -> str:
    """Runner output as a parser wants it: no colour codes, and progress rewrites on lines of their own."""
    return strip_ansi(text).replace("\r\n", "\n").replace("\r", "\n")


def tail_lines(text: str, count: int) -> str:
    return "\n".join(text.rstrip().split("\n")[-count:])


def one_line(text: str, limit: int) -> str:
    """Collapse whitespace and cut to ``limit`` characters."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def located(message: str, file: str | None, line: int | None, symbol: str | None) -> str:
    """A message with its place in front: ``billing/parse.py:9 apply_tax — …``.

    A symbol that the message names anyway is not said twice.
    """
    named = symbol and re.search(rf"(?<![\w.]){re.escape(symbol)}(?!\w)", message)
    place = f"{file}:{line}" if file and line else file
    subject = " ".join(filter(None, (place, None if named else symbol)))
    return f"{subject} — {message}" if subject else message


def plural(count: int, noun: str, many: str | None = None) -> str:
    return f"{count} {noun if count == 1 else many or noun + 's'}"


def clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


class Redactor:
    """Replaces the workspace root with ``.`` and the home directory with ``~``.

    Both the given and the real path of each are covered: on macOS ``/tmp`` is a link to ``/private/tmp`` and a
    subprocess may print either spelling.
    """

    def __init__(self, root: str | os.PathLike[str] | None, home: str | os.PathLike[str] | None = None):
        home = os.path.expanduser("~") if home is None else os.fspath(home)
        table: dict[str, str] = {}
        for path, mark in ((home, "~"), *([(os.fspath(root), ".")] if root is not None else [])):
            for spelling in (os.path.abspath(path), os.path.realpath(path)):
                if len(spelling) > 1:  # never rewrite every "/" when the home directory is "/"
                    table[spelling] = mark
        self._table = table
        longest_first = sorted(table, key=len, reverse=True)
        alternatives = "|".join(re.escape(path) for path in longest_first)
        self._regex = re.compile(rf"(?:{alternatives})(?![A-Za-z0-9_-])") if table else None

    def __call__(self, text: str) -> str:
        if self._regex is None:
            return text
        return self._regex.sub(lambda match: self._table[match.group(0)], text)


# --------------------------------------------------------------------------------------------------------------
# Child environments


def sanitised_path(path: str, *, prefix: str, base_prefix: str, virtual_env: str | None) -> str:
    """Drop the tool's own isolated environment from a ``PATH``.

    ``uvx`` and ``pipx run`` put the tool's environment first on ``PATH``, so ``python`` would mean the tool's
    interpreter rather than the project's. When the environment is the project's own (``VIRTUAL_ENV`` points at
    it) nothing is removed.
    """
    if prefix == base_prefix:
        return path
    if virtual_env and os.path.realpath(virtual_env) == os.path.realpath(prefix):
        return path
    tool_bin = os.path.realpath(os.path.join(prefix, "bin"))
    return os.pathsep.join(
        entry for entry in path.split(os.pathsep) if not entry or os.path.realpath(entry) != tool_bin
    )


def base_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment every child starts from: inherited, with ``PATH`` sanitised."""
    env = dict(os.environ if environ is None else environ)
    env["PATH"] = sanitised_path(
        env.get("PATH", os.defpath),
        prefix=sys.prefix,
        base_prefix=sys.base_prefix,
        virtual_env=env.get("VIRTUAL_ENV"),
    )
    return env


def suite_env(pycache_prefix: str, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of the baseline run and of every experiment, identical on purpose.

    Nothing in it names this tool, so no suite behaves differently by accident. One that looks for signs of a probe
    can still find some: the runner's fail-fast flag, and the journal.
    """
    env = {key: value for key, value in base_env(environ).items() if "doneness" not in key.lower()}
    env.pop("_", None)  # the shell's "last command", which would be the path of this tool
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPYCACHEPREFIX"] = pycache_prefix
    return env


def user_python(environ: Mapping[str, str] | None = None) -> str:
    """Name of the project's interpreter: the first of ``python``, ``python3`` on the sanitised ``PATH``."""
    path = base_env(environ)["PATH"]
    return next((name for name in ("python", "python3") if shutil.which(name, path=path)), "python3")


def invocation() -> str:
    """How the user can start this tool again, for the commands printed as hints."""
    if shutil.which("doneness", path=base_env()["PATH"]):
        return "doneness"
    started_as_script = os.path.basename(sys.argv[0]) == "doneness"
    return "uvx doneness" if started_as_script else "python3 -m doneness"


# --------------------------------------------------------------------------------------------------------------
# Signals


class _SignalState:
    depth = 0
    pending: int | None = None


def _raise_for(signum: int) -> None:
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    if signum == signal.SIGALRM:
        raise DeadlineReached
    raise Terminated(signum)


def _on_signal(signum: int, _frame: Any) -> None:
    if _SignalState.depth:
        _SignalState.pending = signum
    else:
        _raise_for(signum)


@contextlib.contextmanager
def signal_handlers() -> Iterator[None]:
    """Turn SIGINT and SIGTERM into exceptions for the duration of the block (main thread only)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {signum: signal.signal(signum, _on_signal) for signum in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextlib.contextmanager
def deadline(seconds: float) -> Iterator[None]:
    """Raise DeadlineReached if the block is still running after ``seconds`` (main thread only)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGALRM, _on_signal)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@contextlib.contextmanager
def signals_deferred() -> Iterator[None]:
    """Hold back SIGINT, SIGTERM and a deadline until the block ends.

    Used around the few steps that must not be cut in half: starting a child and recording it, and writing or
    restoring patched files. Signals only ever interrupt the main thread, so elsewhere this does nothing.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    _SignalState.depth += 1
    try:
        yield
    finally:
        _SignalState.depth -= 1
        if _SignalState.depth == 0 and _SignalState.pending is not None:
            signum, _SignalState.pending = _SignalState.pending, None
            _raise_for(signum)
