"""The supervisor: every subprocess that can run for long goes through ``run_supervised``.

The child leads its own process group. Two threads drain its output, so a flood can neither block it nor fill
the disk. The calling thread watches wall time, silence, memory and the machine's free memory, and stops the
whole group when a limit is exceeded. Limits are enforced at poll granularity: they are caps, not guarantees.

A process that starts a session of its own has left the group. It is neither measured nor stopped, and whatever it
prints, nobody waits for it.
"""

from __future__ import annotations

import atexit
import contextlib
import functools
import os
import re
import select
import signal
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from doneness import util

WALL_TIMEOUT = "wall_timeout"
IDLE_TIMEOUT = "idle_timeout"
RSS_LIMIT = "rss_limit"
MEM_FLOOR = "mem_floor"

FLOOR_WAIT_S = 60.0  # how long to wait for the machine to have memory again before giving up on a start
ACTIVE_CPU_S = 1.0  # this much more CPU time counts as a sign of life
_TAIL_BYTES = 256 * 1024
_EXIT_NOT_FOUND = 127
_EXIT_NOT_EXECUTABLE = 126


@dataclass(frozen=True)
class Limits:
    wall_s: float | None
    idle_s: float | None = None
    max_rss_kb: int | None = None
    min_free_kb: int | None = None
    max_output_bytes: int = 64 * 1024 * 1024
    kill_grace_s: float = 5.0
    poll_s: float = 0.5


@dataclass
class ProcResult:
    exit_code: int | None  # None if killed by a signal
    signal: int | None
    killed: str | None  # which limit was hit, or None
    duration_ms: int
    peak_rss_kb: int
    stdout_bytes: int
    stderr_bytes: int
    truncated: bool
    sampler: str  # "proc" | "ps" | "none"
    observed: int | None = None  # the value that tripped the limit: kB for memory, ms for time
    limit: int | None = None  # the limit it was compared with, in the same unit
    pgid: int | None = None
    stdout_tail: bytes = b""  # the last part of each stream, kept even when the file was truncated
    stderr_tail: bytes = b""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and self.killed is None

    def describe_kill(self) -> str:
        """Say in words which limit was hit."""
        observed, limit = self.observed or 0, self.limit or 0
        if self.killed == RSS_LIMIT:
            return f"memory {observed // 1024} MB > {limit // 1024} MB cap (whole process group)"
        if self.killed == MEM_FLOOR:
            return f"system free memory {observed // 1024} MB < {limit // 1024} MB floor"
        if self.killed == IDLE_TIMEOUT:
            return f"no output and no CPU time for {limit / 1000:.1f} s (idle timeout)"
        if self.killed == WALL_TIMEOUT:
            return f"still running after {limit / 1000:.1f} s (wall timeout)"
        return ""


def captured(path: Path, result: ProcResult, tail: bytes) -> bytes:
    """What one stream wrote. If the file was cut at the cap, the end of the stream is added back."""
    data = path.read_bytes()
    return data + b"\n[output truncated]\n" + tail if result.truncated and len(tail) < len(data) else data


# --------------------------------------------------------------------------------------------------------------
# Sampling: a pure parser and a thin reader for each source


@dataclass(frozen=True)
class Sample:
    rss_kb: int
    cpu_s: float
    alive: int  # members that still hold memory; zombies do not


def parse_proc_stat(text: str) -> tuple[int, int, int] | None:
    """Return ``(process group, resident pages, CPU ticks)`` from ``/proc/<pid>/stat``.

    Fields are counted after the last ``)``, because a process name may contain spaces and parentheses. CPU time
    includes children that were already waited for: a test runner that forks many short processes is alive even
    if none of them lives long enough to be seen.
    """
    fields = text.rpartition(")")[2].split()
    try:
        return int(fields[2]), int(fields[21]), sum(int(field) for field in fields[11:15])
    except (IndexError, ValueError):
        return None


def parse_ps_time(text: str) -> float:
    """Seconds from ``ps`` CPU time: ``[[DD-]HH:]MM:SS[.ss]``."""
    days, _, clock = text.rpartition("-")
    seconds = 0.0
    for part in clock.split(":"):
        seconds = seconds * 60 + float(part)
    return seconds + 86400 * int(days or 0)


def parse_ps(text: str, pgid: int) -> Sample:
    """Sum the rows of ``ps -A -o pid=,pgid=,rss=,time=`` that belong to one process group."""
    rss_kb, cpu_s, alive = 0, 0.0, 0
    for line in text.splitlines():
        fields = line.split()
        if len(fields) != 4:
            continue
        with contextlib.suppress(ValueError):
            if int(fields[1]) == pgid:
                rss, used = int(fields[2]), parse_ps_time(fields[3])
                rss_kb, cpu_s, alive = rss_kb + rss, cpu_s + used, alive + (rss > 0)
    return Sample(rss_kb, cpu_s, alive)


def parse_meminfo(text: str) -> int | None:
    """Available memory in kB from ``/proc/meminfo``."""
    match = re.search(r"^MemAvailable:\s+(\d+) kB", text, re.MULTILINE)
    return int(match.group(1)) if match else None


def parse_vm_stat(text: str) -> int | None:
    """Memory in kB that macOS can hand out: free, inactive, speculative and purgeable pages."""
    size = re.search(r"page size of (\d+) bytes", text)
    pages = [
        int(count)
        for count in re.findall(r"^Pages (?:free|inactive|speculative|purgeable):\s+(\d+)\.?$", text, re.MULTILINE)
    ]
    return sum(pages) * int(size.group(1)) // 1024 if size and pages else None


def _sample_proc(pgid: int) -> Sample | None:
    page_kb = os.sysconf("SC_PAGE_SIZE") // 1024
    ticks_per_s = os.sysconf("SC_CLK_TCK")
    pages = ticks = alive = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    seen_any = False
    for name in entries:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as handle:
                parsed = parse_proc_stat(handle.read())
        except OSError:
            continue  # it exited between the listing and the read
        if parsed is None:
            continue
        seen_any = True
        if parsed[0] == pgid:
            pages, ticks, alive = pages + parsed[1], ticks + parsed[2], alive + (parsed[1] > 0)
    return Sample(pages * page_kb, ticks / ticks_per_s, alive) if seen_any else None


def _command_output(*argv: str) -> str | None:
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else None


def _sample_ps(pgid: int) -> Sample | None:
    text = _command_output("ps", "-A", "-o", "pid=,pgid=,rss=,time=")
    return parse_ps(text, pgid) if text else None


_SAMPLERS: dict[str, Callable[[int], Sample | None]] = {"proc": _sample_proc, "ps": _sample_ps}


@functools.cache
def pick_sampler() -> str:
    """Name of the sampler that works here: ``proc``, ``ps`` or ``none``."""
    own = os.getpgrp()
    return next((name for name, sample in _SAMPLERS.items() if sample(own) is not None), "none")


def sample_group(pgid: int, sampler: str) -> Sample | None:
    return _SAMPLERS[sampler](pgid) if sampler in _SAMPLERS else None


def free_memory_kb() -> int | None:
    """Memory the machine can still hand out, or None where it cannot be told."""
    data = util.read_bytes("/proc/meminfo")
    if data is not None:
        return parse_meminfo(data.decode("ascii", "replace"))
    text = _command_output("vm_stat") if sys.platform == "darwin" else None
    return parse_vm_stat(text) if text else None


# --------------------------------------------------------------------------------------------------------------
# Process groups

_groups: set[int] = set()
_groups_lock = threading.Lock()


def _signal_group(pgid: int, signum: int) -> bool:
    """Signal a whole group. False when nobody is left to receive it."""
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def kill_all_groups() -> None:
    """Last line of defence: called at exit so that no child outlives the tool."""
    with _groups_lock:
        leftover = list(_groups)
    for pgid in leftover:
        _signal_group(pgid, signal.SIGKILL)


atexit.register(kill_all_groups)


def group_is_empty(pgid: int) -> bool:
    """True when no process of the group is left, not even a zombie."""
    return not _signal_group(pgid, 0)


# --------------------------------------------------------------------------------------------------------------
# Output


def _bytes_waiting(fd: int) -> int:
    """How much a pipe holds right now."""
    import fcntl  # both are missing on Windows
    import termios

    count: int = struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, bytes(4)))[0]
    return count


class _Drain:
    """Copies one pipe into a file up to a cap, and keeps reading past it so that the child never blocks."""

    def __init__(self, fd: int, path: Path | None, cap: int, sink: IO[bytes] | None):
        self._fd = fd
        self._path = path
        self._cap = cap
        self._sink = sink
        self._give_up = threading.Event()
        self._last_byte: int | None = None  # where the stream ends for us, once the drain has given up
        self._recent: deque[bytes] = deque()
        self._recent_size = 0
        self.total = 0
        self.truncated = False
        self._thread = threading.Thread(target=self._copy, daemon=True)
        self._thread.start()

    def _copy(self) -> None:
        poller = select.poll()
        poller.register(self._fd, select.POLLIN | select.POLLHUP)
        with open(self._path or os.devnull, "wb") as out:
            while self._readable(poller):
                try:
                    chunk = os.read(self._fd, 65536)
                except OSError:
                    return
                if not chunk:
                    return
                room = self._cap - self.total
                if room > 0:
                    out.write(chunk[:room])
                    out.flush()
                self.total += len(chunk)
                self.truncated |= len(chunk) > room
                self._remember(chunk)
                self._forward(chunk)

    def _readable(self, poller: select.poll) -> bool:
        """Wait for data, end of file, or the order to give up: a detached grandchild can hold the pipe open.

        The order counts before every read, not only in silence, because that grandchild may never be silent. What
        the pipe holds when the order comes is still copied. It can be the last words of the child itself, which a
        slow reader behind the sink has kept waiting.
        """
        while not self._give_up.is_set():
            if poller.poll(100):
                return True
        if self._last_byte is None:
            self._last_byte = self.total + _bytes_waiting(self._fd)
        return self.total < self._last_byte

    def _remember(self, chunk: bytes) -> None:
        self._recent.append(chunk)
        self._recent_size += len(chunk)
        while self._recent_size - len(self._recent[0]) >= _TAIL_BYTES:
            self._recent_size -= len(self._recent.popleft())

    def _forward(self, chunk: bytes) -> None:
        if self._sink is not None:
            try:
                self._sink.write(chunk)
                self._sink.flush()
            except (OSError, ValueError):
                self._sink = None  # the reader went away; keep draining

    def tail(self) -> bytes:
        return b"".join(self._recent)[-_TAIL_BYTES:]

    def finish(self, give_up_at: float) -> None:
        """Wait for the end of the stream, but not for a stranger that inherited it.

        Returns only when the thread has ended, because closing a descriptor that another thread is about to
        read could make it read from whatever file gets the same number next.
        """
        while self._thread.is_alive():
            self._thread.join(timeout=0.2)
            if time.monotonic() > give_up_at:
                self._give_up.set()


def _feed(pipe: IO[bytes], data: bytes) -> None:
    try:
        pipe.write(data)
    except (BrokenPipeError, OSError):
        pass  # the child chose not to read all of it
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


# --------------------------------------------------------------------------------------------------------------
# The supervisor


class _Watch:
    """Compares one running group with its limits."""

    def __init__(self, pgid: int, limits: Limits, sampler: str, output: Callable[[], int]):
        self._pgid = pgid
        self._limits = limits
        self._sampler = sampler
        self._output = output
        self._started = self._active_at = time.monotonic()
        self._seen_output = 0
        self._cpu_mark: float | None = None
        self.peak_rss_kb = 0

    def check(self) -> tuple[str, int, int] | None:
        """Return ``(limit name, observed, limit)`` when a limit is exceeded."""
        limits, now = self._limits, time.monotonic()
        sample = sample_group(self._pgid, self._sampler)
        if sample is not None:
            self.peak_rss_kb = max(self.peak_rss_kb, sample.rss_kb)
        self._note_activity(sample, now)

        if limits.max_rss_kb and sample is not None and sample.rss_kb > limits.max_rss_kb:
            return RSS_LIMIT, sample.rss_kb, limits.max_rss_kb
        if limits.min_free_kb:
            free = free_memory_kb()
            if free is not None and free < limits.min_free_kb:
                return MEM_FLOOR, free, limits.min_free_kb
        if limits.wall_s is not None and now - self._started >= limits.wall_s:
            return WALL_TIMEOUT, int((now - self._started) * 1000), int(limits.wall_s * 1000)
        if limits.idle_s and now - self._active_at >= limits.idle_s:
            return IDLE_TIMEOUT, int((now - self._active_at) * 1000), int(limits.idle_s * 1000)
        return None

    def _note_activity(self, sample: Sample | None, now: float) -> None:
        """New output or a second of CPU time resets the idle clock.

        An agent waiting for a long test run prints nothing, but its group burns CPU, so it is alive. A process
        blocked on a dead connection does neither.
        """
        output, cpu = self._output(), sample.cpu_s if sample else None
        if output != self._seen_output:
            self._seen_output = output
            self._active_at, self._cpu_mark = now, cpu
        elif cpu is not None:
            if self._cpu_mark is None or cpu < self._cpu_mark:
                self._cpu_mark = cpu  # the total drops when a child exits; that is not activity
            elif cpu - self._cpu_mark >= ACTIVE_CPU_S:
                self._active_at, self._cpu_mark = now, cpu


def _wait_for_memory(limits: Limits, wait_s: float) -> int | None:
    """Wait until free memory is above the floor. Return the last reading if it never was."""
    if not limits.min_free_kb:
        return None
    deadline = time.monotonic() + wait_s
    while True:
        free = free_memory_kb()
        if free is None or free >= limits.min_free_kb:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return free
        time.sleep(min(1.0, remaining))


def _stop_group(pgid: int, exited: threading.Event, limits: Limits, sampler: str) -> None:
    """SIGTERM, a grace period, then SIGKILL."""
    _signal_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + limits.kill_grace_s
    while time.monotonic() < deadline:
        if exited.wait(0.05):
            sample = sample_group(pgid, sampler)
            if sample is None or sample.alive == 0:
                break
            time.sleep(0.05)
    _signal_group(pgid, signal.SIGKILL)


def _watch_exit(process: subprocess.Popen[bytes], exited: threading.Event) -> None:
    """Set ``exited`` when the child ends, without reaping it where the platform allows that.

    While the child is a zombie its process id cannot be reused, so the final sweep of the group cannot hit a
    stranger.
    """
    try:
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
    except (AttributeError, ChildProcessError):
        process.wait()
    exited.set()


def _reap(process: subprocess.Popen[bytes], exited: threading.Event) -> int:
    """Collect the exit status; return the peak memory of the largest single process in kB, 0 if unknown.

    The kernel starts a child's high-water mark at that of the process it was forked from, so a figure that is
    not above our own says nothing about the child.
    """
    if not exited.wait(10):
        process.returncode = -signal.SIGKILL  # stuck in the kernel; it is dead as far as anyone can tell
        return 0
    if process.returncode is not None:
        return 0
    import resource  # like fcntl, missing on Windows

    try:
        _, status, usage = os.wait4(process.pid, 0)
    except ChildProcessError:
        process.wait()
        return 0
    process.returncode = os.waitstatus_to_exitcode(status)
    if usage.ru_maxrss <= resource.getrusage(resource.RUSAGE_SELF).ru_maxrss:
        return 0
    return usage.ru_maxrss // (1024 if sys.platform == "darwin" else 1)


def run_supervised(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str],
    env: Mapping[str, str],
    stdin_bytes: bytes | None,
    limits: Limits,
    stdout_path: Path | None,
    stderr_path: Path | None,
    stdout_sink: IO[bytes] | None = None,
    stderr_sink: IO[bytes] | None = None,
    inherit_stdin: bool = False,
    floor_wait_s: float = FLOOR_WAIT_S,
) -> ProcResult:
    """Run one command to completion or to its first exceeded limit. Never leaves a process of its group behind.

    Output goes to the two files, and as it arrives to the two sinks if given.
    """
    started = time.monotonic()

    def elapsed_ms() -> int:
        return int((time.monotonic() - started) * 1000)

    short_of = _wait_for_memory(limits, floor_wait_s)
    if short_of is not None:
        for path in filter(None, (stdout_path, stderr_path)):
            path.write_bytes(b"")
        return ProcResult(None, None, MEM_FLOOR, elapsed_ms(), 0, 0, 0, False, "none", short_of, limits.min_free_kb)

    sampler = pick_sampler()
    stdin: int | None = None if inherit_stdin else subprocess.DEVNULL
    with util.signals_deferred():  # a child must be in the registry before anything can interrupt us
        try:
            process = subprocess.Popen(
                list(argv),
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.PIPE if stdin_bytes is not None else stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            message = f"{exc.filename or argv[0]}: {exc.strerror}\n".encode("utf-8", "replace")
            if stdout_path:
                stdout_path.write_bytes(b"")
            if stderr_path:
                stderr_path.write_bytes(message)
            if stderr_sink:
                stderr_sink.write(message)
            code = _EXIT_NOT_FOUND if isinstance(exc, FileNotFoundError) else _EXIT_NOT_EXECUTABLE
            return ProcResult(code, None, None, elapsed_ms(), 0, 0, len(message), False, sampler, stderr_tail=message)
        pgid = process.pid
        with _groups_lock:
            _groups.add(pgid)

    assert process.stdout is not None and process.stderr is not None
    exited = threading.Event()
    drains: list[_Drain] = []
    peak_rss_kb = largest_kb = 0
    tripped: tuple[str, int, int] | None = None
    try:
        for pipe, log, sink in (
            (process.stdout, stdout_path, stdout_sink),
            (process.stderr, stderr_path, stderr_sink),
        ):
            drains.append(_Drain(pipe.fileno(), log, limits.max_output_bytes, sink))
        threading.Thread(target=_watch_exit, args=(process, exited), daemon=True).start()
        if stdin_bytes is not None:
            threading.Thread(target=_feed, args=(process.stdin, stdin_bytes), daemon=True).start()

        watch = _Watch(pgid, limits, sampler, lambda: sum(drain.total for drain in drains))
        delay = min(0.05, limits.poll_s)  # look early, so that short commands get a memory reading too
        while not exited.wait(delay):
            tripped = watch.check()
            peak_rss_kb = watch.peak_rss_kb
            if tripped is not None:
                _stop_group(pgid, exited, limits, sampler)
                break
            delay = min(delay * 2, limits.poll_s)
    except BaseException:
        with util.signals_deferred():
            _stop_group(pgid, exited, limits, sampler)
        raise
    finally:
        with util.signals_deferred():
            _signal_group(pgid, signal.SIGKILL)  # stragglers of a child that exited by itself
            largest_kb = _reap(process, exited)
            with _groups_lock:
                _groups.discard(pgid)
        give_up_at = time.monotonic() + 2
        for drain in drains:
            drain.finish(give_up_at)
        process.stdout.close()
        process.stderr.close()

    code = process.returncode
    name, observed, limit = tripped or (None, None, None)
    return ProcResult(
        exit_code=code if code >= 0 else None,
        signal=-code if code < 0 else None,
        killed=name,
        duration_ms=elapsed_ms(),
        peak_rss_kb=peak_rss_kb or largest_kb,
        stdout_bytes=drains[0].total,
        stderr_bytes=drains[1].total,
        truncated=drains[0].truncated or drains[1].truncated,
        sampler=sampler,
        observed=observed,
        limit=limit,
        pgid=pgid,
        stdout_tail=drains[0].tail(),
        stderr_tail=drains[1].tail(),
    )
