"""The one primitive that changes files in the workspace, and always changes them back.

The probes and ``replay`` work on the real tree on purpose. A copy would not see editable installs, virtual
environments or generated files, and a probe that silently tests the wrong copy reports survivors that are not
real. In exchange, every change is journaled before it is made:

1. originals are copied to ``.doneness/backup`` and described in ``.doneness/journal.json``, both flushed to disk;
2. only then are files replaced, each in one atomic step;
3. on the way out, for whatever reason, every file is restored and its hash checked;
4. a file that something else wrote to in the meantime is never overwritten;
5. if the process dies, the next command finds the journal and restores from it.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import math
import os
import shutil
import stat
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from doneness import util
from doneness.errors import BusyError, PatchConflict, PatchError

JOURNAL = "journal.json"
BACKUP = "backup"
KEPT_SUFFIX = ".doneness-orig"


@dataclass
class Entry:
    path: str
    existed: bool
    sha256: str | None  # of the original
    mode: int | None  # permission bits of the original
    backup: str | None  # file name below .doneness/backup
    patched_sha256: str | None  # of the replacement; None when the file is absent meanwhile
    created_dirs: list[str]  # directories that had to be made for it


def refusal(root: Path, path: str) -> str | None:
    """Why ``path`` must not be patched, or None if it may be."""
    target = root / path
    if target.is_symlink():
        return "symlink"
    if not Path(os.path.realpath(target.parent)).is_relative_to(os.path.realpath(root)):
        return "outside-workspace"
    if target.exists() and not target.is_file():
        return "not-a-regular-file"
    return None


def _place(root: Path, path: str, data: bytes, mode: int) -> None:
    """Put ``data`` at ``path`` in one step, so that a crash leaves the old file or the new one."""
    target = root / path
    staged = util.state_dir(root) / BACKUP / f"staged-{os.getpid()}"
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(staged, mode)
    try:
        os.replace(staged, target)
    except OSError:  # the target is on another file system, below a mount point
        os.unlink(staged)
        with open(target, "wb") as handle:
            handle.write(data)
        os.chmod(target, mode)


def _missing_parents(root: Path, path: str) -> list[str]:
    """Parents of ``path`` that do not exist yet, outermost first."""
    missing = []
    parent = Path(path).parent
    while parent != Path(".") and not (root / parent).exists():
        missing.append(parent.as_posix())
        parent = parent.parent
    return missing[::-1]


class Patch:
    """Context manager: ``changes`` maps relative paths to new content, or to None for "absent meanwhile".

    Files that cannot be patched safely are left alone and listed in ``skipped`` with the reason.
    """

    def __init__(self, root: Path, changes: dict[str, bytes | None], modes: dict[str, int] | None = None):
        self.root = Path(root)
        self.skipped: dict[str, str] = {}
        self._changes: dict[str, bytes | None] = {}
        self._modes = modes or {}
        self._entries: list[Entry] = []
        for path, content in changes.items():
            reason = refusal(self.root, path)
            if reason:
                self.skipped[path] = reason
            else:
                self._changes[path] = content

    def __enter__(self) -> Patch:
        with util.signals_deferred():
            state = util.state_dir(self.root)
            if (state / JOURNAL).exists():
                raise PatchError("an earlier experiment was not cleaned up; see .doneness/journal.json")
            try:
                self._save_originals(state)
            except OSError as exc:
                shutil.rmtree(state / BACKUP, ignore_errors=True)
                raise PatchError(f"cannot back up files before an experiment: {exc}") from exc
            try:
                for entry in self._entries:
                    self._apply(entry)
            except BaseException:
                self._restore()
                raise
        return self

    def __exit__(self, *_exc_info: object) -> None:
        with util.signals_deferred():
            self._restore()

    def _save_originals(self, state: Path) -> None:
        backup = state / BACKUP
        shutil.rmtree(backup, ignore_errors=True)
        backup.mkdir()
        for number, (path, content) in enumerate(self._changes.items()):
            target = self.root / path
            entry = Entry(path, target.exists(), None, None, None, None, [])
            if content is not None:
                entry.patched_sha256 = util.sha256_bytes(content)
                entry.created_dirs = _missing_parents(self.root, path)
            if entry.existed:
                original = target.read_bytes()
                entry.sha256 = util.sha256_bytes(original)
                entry.mode = stat.S_IMODE(target.stat().st_mode)
                entry.backup = str(number)
                util.atomic_write(backup / entry.backup, original, fsync=True)
            self._entries.append(entry)
        journal = {
            "pid": os.getpid(),
            "pid_started": _process_start(os.getpid()),
            "started_at": util.iso_seconds(),
            "entries": [asdict(entry) for entry in self._entries],
        }
        util.atomic_write(state / JOURNAL, util.pretty_json(journal), fsync=True)

    def _apply(self, entry: Entry) -> None:
        content = self._changes[entry.path]
        if content is None:
            if entry.existed:
                os.unlink(self.root / entry.path)
            return
        for directory in entry.created_dirs:
            (self.root / directory).mkdir(exist_ok=True)
        mode = entry.mode if entry.mode is not None else self._modes.get(entry.path, 0o644)
        _place(self.root, entry.path, content, mode)

    def _restore(self) -> None:
        conflicts = _restore_entries(self.root, self._entries)
        self._entries = []
        if conflicts:
            raise PatchConflict(
                f"{', '.join(conflicts)} changed during an experiment and was left as it is; the original "
                f"is beside it as *{KEPT_SUFFIX}"
            )
        _discard_journal(self.root)


def _leave_second_of(patched: Path, original: bytes) -> None:
    """Wait until restoring gives the file another whole-second timestamp than the patched version has.

    Caches keyed on modification time and size (``.pyc`` files, for one) would otherwise confuse the two. Only
    versions of equal length can be confused, so in practice this almost never waits.
    """
    info = patched.stat()
    now = time.time()
    if info.st_size == len(original) and math.floor(info.st_mtime) == math.floor(now):
        time.sleep(math.floor(now) + 1.02 - now)  # file timestamps lag the clock by a few milliseconds


def _restore_entries(root: Path, entries: list[Entry]) -> list[str]:
    """Undo every entry. Returns the paths that a third party changed, which are left untouched."""
    backup = util.state_dir(root) / BACKUP
    conflicts = []
    for entry in entries:
        target = root / entry.path
        current = util.sha256_file(target)
        original = (backup / entry.backup).read_bytes() if entry.backup is not None else None
        if current == entry.sha256 and target.exists() == entry.existed:
            pass  # never applied, or already back
        elif current != entry.patched_sha256:
            conflicts.append(entry.path)
            if original is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.with_name(target.name + KEPT_SUFFIX).write_bytes(original)
            continue
        elif original is None:
            target.unlink(missing_ok=True)
        else:
            if current is not None:
                _leave_second_of(target, original)
            target.parent.mkdir(parents=True, exist_ok=True)
            _place(root, entry.path, original, entry.mode if entry.mode is not None else 0o644)
            if util.sha256_file(target) != entry.sha256:
                conflicts.append(entry.path)
        for directory in reversed(entry.created_dirs):
            with contextlib.suppress(OSError):  # not empty: something else lives there now
                (root / directory).rmdir()
    return conflicts


def _discard_journal(root: Path) -> None:
    state = util.state_dir(root)
    (state / JOURNAL).unlink(missing_ok=True)
    util.fsync_dir(state)
    shutil.rmtree(state / BACKUP, ignore_errors=True)


# --------------------------------------------------------------------------------------------------------------
# Crash recovery


def _process_start(pid: int) -> str | None:
    """Start time of a process. Tells a live owner from a reused process id."""
    data = util.read_bytes(f"/proc/{pid}/stat")
    if data is not None:
        fields = data.rpartition(b")")[2].split()
        return fields[19].decode("ascii") if len(fields) > 19 else None
    if sys.platform == "darwin":
        return _process_start_darwin(pid)
    return None


def _process_start_darwin(pid: int) -> str | None:
    """Start time from ``proc_pidinfo``. macOS has no ``/proc``."""

    class _ProcBsdInfo(ctypes.Structure):
        _fields_ = [
            ("pbi_flags", ctypes.c_uint32),
            ("pbi_status", ctypes.c_uint32),
            ("pbi_xstatus", ctypes.c_uint32),
            ("pbi_pid", ctypes.c_uint32),
            ("pbi_ppid", ctypes.c_uint32),
            ("pbi_uid", ctypes.c_uint32),
            ("pbi_gid", ctypes.c_uint32),
            ("pbi_ruid", ctypes.c_uint32),
            ("pbi_rgid", ctypes.c_uint32),
            ("pbi_svuid", ctypes.c_uint32),
            ("pbi_svgid", ctypes.c_uint32),
            ("rfu_1", ctypes.c_uint32),
            ("pbi_comm", ctypes.c_char * 16),
            ("pbi_name", ctypes.c_char * 32),
            ("pbi_nfiles", ctypes.c_uint32),
            ("pbi_pgid", ctypes.c_uint32),
            ("pbi_pjobc", ctypes.c_uint32),
            ("e_tdev", ctypes.c_uint32),
            ("e_tpgid", ctypes.c_uint32),
            ("pbi_nice", ctypes.c_int32),
            ("pbi_start_tvsec", ctypes.c_uint64),
            ("pbi_start_tvusec", ctypes.c_uint64),
        ]

    info = _ProcBsdInfo()
    try:
        proc_pidinfo = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
    except OSError:
        return None
    # int proc_pidinfo(int pid, int flavor, uint64_t arg, void *buffer, int buffersize)
    proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    proc_pidinfo.restype = ctypes.c_int
    filled = proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))  # 3 is PROC_PIDTBSDINFO
    if filled != ctypes.sizeof(info) or info.pbi_pid != pid:
        return None
    return f"{info.pbi_start_tvsec}.{info.pbi_start_tvusec:06d}"


def _is_alive(journal: dict[str, Any]) -> bool:
    pid = journal.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # it exists and belongs to someone else
    recorded, current = journal.get("pid_started"), _process_start(pid)
    return recorded is None or current is None or recorded == current


@dataclass
class Recovery:
    restored: list[str]
    conflicts: list[str]

    def describe(self) -> str:
        text = f"an earlier run was interrupted; restored {', '.join(self.restored) or 'nothing'}"
        if self.conflicts:
            text += (
                f"; {', '.join(self.conflicts)} had changed since, so the original was saved beside it as "
                f"*{KEPT_SUFFIX}"
            )
        return text


def recover(root: Path) -> Recovery | None:
    """Undo what a process that died in the middle of an experiment left behind.

    Call with the workspace lock held. Raises BusyError when the owner of the journal is still running.
    """
    path = Path(root) / util.STATE_DIR / JOURNAL
    data = util.read_bytes(path)
    if data is None:
        return None
    try:
        journal = json.loads(data)
        entries = [Entry(**entry) for entry in journal["entries"]]
    except (ValueError, KeyError, TypeError) as exc:
        raise PatchError(f"{path} is damaged ({exc}); originals are in .doneness/{BACKUP}") from exc
    if _is_alive(journal):
        raise BusyError(f"process {journal['pid']} is running an experiment in this workspace")
    with util.signals_deferred():
        conflicts = _restore_entries(Path(root), entries)
        _discard_journal(Path(root))
    restored = [entry.path for entry in entries if entry.path not in conflicts]
    return Recovery(restored, conflicts)
