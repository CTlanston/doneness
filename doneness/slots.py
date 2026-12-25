"""Machine-wide run slots and the workspace lock.

Both use ``flock``, which the kernel releases when the holder dies. There is no stale lock to clean up.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from doneness import util
from doneness.errors import BusyError, UsageError

POLL_S = 2.0


class FileLock:
    """A non-blocking exclusive lock on a file. The file itself is never removed."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> bool:
        import fcntl  # not available on Windows, where the CLI stops before it gets here

        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:
            raise UsageError(f"cannot open lock file {self.path}: {exc.strerror}") from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError as exc:
            os.close(fd)
            raise UsageError(f"cannot lock {self.path}: {exc.strerror}") from exc
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)  # closing the descriptor drops the lock
            self._fd = None


@contextlib.contextmanager
def workspace_lock(root: str | os.PathLike[str]) -> Iterator[None]:
    """Hold the workspace for the duration of the block, or raise BusyError at once."""
    lock = FileLock(util.state_dir(root) / "lock")
    if not lock.acquire():
        raise BusyError("another doneness process is working in this workspace; try again when it is done")
    try:
        yield
    finally:
        lock.release()


def _slot_locks(count: int) -> list[FileLock]:
    directory = util.home_dir() / "slots"
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UsageError(f"cannot create {directory}: {exc.strerror}; set DONENESS_HOME") from exc
    return [FileLock(directory / f"slot-{i}.lock") for i in range(count)]


@contextlib.contextmanager
def run_slot(
    count: int, wait_s: float, *, poll_s: float = POLL_S, waiting: Callable[[], None] | None = None
) -> Iterator[int]:
    """Hold one of ``count`` machine-wide slots, waiting up to ``wait_s`` for one to become free."""
    locks = _slot_locks(count)
    deadline = time.monotonic() + wait_s
    announced = False
    while True:
        for number, lock in enumerate(locks):
            if lock.acquire():
                try:
                    yield number
                finally:
                    lock.release()
                return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BusyError(f"all {util.plural(count, 'run slot')} on this machine are in use")
        if waiting is not None and not announced:
            waiting()
            announced = True
        time.sleep(min(poll_s, remaining))


def slots_in_use(count: int) -> int:
    """How many slots are held right now, by any process."""
    used = 0
    for lock in _slot_locks(count):
        if lock.acquire():
            lock.release()
        else:
            used += 1
    return used
