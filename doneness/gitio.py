"""All git access. Read-only: nothing here writes to the index, refs or config of the user's repository."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from doneness.errors import GitError

_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)

# Settings a user may have that would change the shape of the output parsed here, and the one that lets `git diff`
# write the index file behind our back.
_NEUTRAL = ("-c", "core.quotepath=off", "-c", "diff.autoRefreshIndex=false", "--literal-pathspecs")
_PREFIXES = ("--src-prefix=a/", "--dst-prefix=b/")
_DIFF = ("diff", "--no-color", "--no-renames", "--no-ext-diff", "--no-textconv", *_PREFIXES)


@dataclass(frozen=True)
class Change:
    path: str
    status: str  # "added" | "modified" | "deleted"


def git_env() -> dict[str, str]:
    """Environment for git: not redirected by an outer git hook, and not localised."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_EXTERNAL_DIFF")
    }
    env["LC_ALL"] = "C"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _run(cwd: str | os.PathLike[str], *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *_NEUTRAL, *args],
            cwd=cwd,
            env=git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GitError("git is not installed or not on PATH") from exc


def _git(cwd: str | os.PathLike[str], *args: str) -> bytes:
    done = _run(cwd, *args)
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip() or f"exit code {done.returncode}"
        raise GitError(f"git {args[0]} failed: {detail}")
    return done.stdout


def _paths(output: bytes) -> list[str]:
    return [os.fsdecode(item) for item in output.split(b"\0") if item]


def toplevel(directory: str | os.PathLike[str]) -> Path | None:
    """Root of the work tree that contains ``directory``, or None outside git (or without git)."""
    try:
        done = _run(directory, "rev-parse", "--show-toplevel")
    except GitError:
        return None
    if done.returncode != 0:
        return None
    root = os.fsdecode(done.stdout).rstrip("\n")
    return Path(os.path.realpath(root)) if root else None


def resolve(root: str | os.PathLike[str], revision: str) -> str | None:
    """Commit id for ``revision``, or None if it does not name a commit."""
    if revision.startswith("-"):
        return None
    done = _run(root, "rev-parse", "--verify", "-q", f"{revision}^{{commit}}")
    return done.stdout.decode("ascii", "replace").strip() or None if done.returncode == 0 else None


def head(root: str | os.PathLike[str]) -> str | None:
    return resolve(root, "HEAD")


def commits_since(root: str | os.PathLike[str], ancestor: str) -> int | None:
    """How many commits HEAD is ahead of ``ancestor``, or None if it does not descend from it."""
    if _run(root, "merge-base", "--is-ancestor", ancestor, "HEAD").returncode != 0:
        return None
    return int(_git(root, "rev-list", "--count", f"{ancestor}..HEAD"))


def merge_base(root: str | os.PathLike[str], commit: str) -> str | None:
    """The commit where HEAD and ``commit`` went separate ways, or None if they have no history in common."""
    done = _run(root, "merge-base", commit, "HEAD")
    return done.stdout.decode("ascii", "replace").strip() or None if done.returncode == 0 else None


def commit_that_added(root: str | os.PathLike[str], path: str, since: str) -> str | None:
    """The latest commit after ``since`` that brought ``path`` into the tree, if there is one."""
    found = _git(root, "log", "--diff-filter=A", "--format=%H", f"{since}..HEAD", "--", path).split()
    return found[0].decode("ascii") if found else None


def files_of_commit(root: str | os.PathLike[str], commit: str) -> list[str]:
    """Paths that a commit changed."""
    return _paths(_git(root, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", commit))


def branch(root: str | os.PathLike[str]) -> str | None:
    """Current branch name, or None when HEAD is detached."""
    done = _run(root, "symbolic-ref", "--short", "-q", "HEAD")
    return os.fsdecode(done.stdout).strip() or None if done.returncode == 0 else None


def is_dirty(root: str | os.PathLike[str]) -> bool:
    return bool(_git(root, "status", "--porcelain", "-z"))


def changed_tracked(root: str | os.PathLike[str], base: str) -> list[Change]:
    """Tracked files that differ between ``base`` and the work tree. A rename is a delete plus an add."""
    fields = _paths(_git(root, *_DIFF, "--raw", "--no-abbrev", "-z", base, "--"))
    names = {"A": "added", "D": "deleted"}
    found, undecided = [], {}
    for entry, path in zip(fields[::2], fields[1::2], strict=True):
        mode_before, mode, blob_before, blob, status = entry.removeprefix(":").split(" ")
        found.append(Change(path, names.get(status[0], "modified")))
        if status == "M" and mode == mode_before and not blob.strip("0"):
            undecided[path] = blob_before
    same = _still_equal(root, base, undecided)
    return [change for change in found if change.path not in same]


def _still_equal(root: str | os.PathLike[str], base: str, blobs: dict[str, str]) -> set[str]:
    """The paths, of those in ``blobs``, whose file has the content of that blob.

    Git lists a file as modified as soon as somebody wrote it, even if they wrote what was there before; every
    probe does that when it restores a file. Git settles the question by refreshing the index, and the index is
    not ours to write.
    """
    links = {path for path in blobs if os.path.islink(os.path.join(root, path))}
    same = {path for path in links if os.fsencode(os.readlink(os.path.join(root, path))) == show(root, base, path)}
    regular = [path for path in blobs if path not in links and os.path.isfile(os.path.join(root, path))]
    for start in range(0, len(regular), 500):
        batch = regular[start : start + 500]
        blob_ids = _git(root, "hash-object", "--", *batch).decode("ascii").split()
        same |= {path for path, blob_id in zip(batch, blob_ids, strict=True) if blob_id == blobs[path]}
    return same


def untracked(root: str | os.PathLike[str]) -> list[str]:
    return _paths(_git(root, "ls-files", "--others", "--exclude-standard", "-z"))


def changes(root: str | os.PathLike[str], base: str) -> list[Change]:
    """The whole change set against ``base``: tracked changes and untracked files, sorted by path."""
    found = {change.path: change for change in changed_tracked(root, base)}
    for path in untracked(root):
        # Staged as deleted but present again in the work tree: that is a modification.
        status = "modified" if path in found else "added"
        found[path] = Change(path, status)
    return [found[path] for path in sorted(found)]


def files(root: str | os.PathLike[str]) -> list[str]:
    """Tracked and untracked files that are not ignored."""
    listed = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    return sorted(set(_paths(listed)))


def parse_hunks(diff: bytes) -> list[tuple[int, int]]:
    """New-file line ranges from the hunk headers of a ``-U0`` diff.

    A pure deletion has no new lines; it is reported as the single line it happened at, so that it still
    touches the function around it.
    """
    ranges = []
    for match in _HUNK.finditer(diff):
        start = int(match.group(3))
        count = 1 if match.group(4) is None else int(match.group(4))
        if count == 0:
            line = max(start, 1)
            ranges.append((line, line))
        else:
            ranges.append((start, start + count - 1))
    return ranges


def changed_lines(root: str | os.PathLike[str], base: str, path: str) -> list[tuple[int, int]]:
    return parse_hunks(_git(root, *_DIFF, "-U0", "--inter-hunk-context=0", base, "--", path))


def show(root: str | os.PathLike[str], revision: str, path: str) -> bytes | None:
    """Content of ``path`` at ``revision``, or None if it did not exist there."""
    done = _run(root, "show", "--no-textconv", f"{revision}:{path}")
    return done.stdout if done.returncode == 0 else None


def file_mode(root: str | os.PathLike[str], revision: str, path: str) -> int | None:
    """Permission bits of ``path`` at ``revision`` (0o644 or 0o755), or None if it is not a regular file."""
    fields = _git(root, "ls-tree", "-z", revision, "--", path).split(b" ", 1)
    return {b"100644": 0o644, b"100755": 0o755}.get(fields[0])


def changed_submodules(root: str | os.PathLike[str], base: str) -> list[str]:
    """Submodules at another commit than in ``base``, or with edits, even those that git is told to ignore.

    ``ignore = all`` in ``.gitmodules`` keeps a submodule out of every diff, but a pull request can still move it.
    """
    fields = _paths(_git(root, *_DIFF, "--raw", "-z", "--ignore-submodules=untracked", base, "--"))
    return [path for entry, path in zip(fields[::2], fields[1::2], strict=True) if "160000" in entry[:14]]


def modes_changed(root: str | os.PathLike[str], base: str) -> bool:
    """True when a file became executable since ``base``, or stopped being so, or turned into a link or back."""
    summary = _git(root, *_DIFF, "--summary", base, "--")
    return re.search(rb"^ mode change ", summary, re.MULTILINE) is not None


def diff_text(root: str | os.PathLike[str], base: str, paths: list[str]) -> bytes:
    """The change to the given tracked files as a readable patch."""
    return _git(root, *_DIFF, base, "--", *paths)


def version() -> str | None:
    try:
        done = _run(".", "--version")
    except GitError:
        return None
    return done.stdout.decode("utf-8", "replace").strip().removeprefix("git version ") or None
