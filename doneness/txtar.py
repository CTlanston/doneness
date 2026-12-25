"""The txtar fixture format: many small text files in one reviewable file.

A line of the exact form ``-- path --`` starts a member; its content runs to the next marker or the end of the
file. Text before the first marker is a comment. Fixtures stay inert this way: test discovery, linters and the
gate itself never mistake a deliberately bad fixture for project code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

_MARKER = re.compile(r"-- (\S(?:.*\S)?) --")
_LINE = re.compile(r"[^\n]*\n|[^\n]+")  # not str.splitlines, which also splits on form feeds and U+2028


class TxtarError(ValueError):
    """The archive is malformed, or a member path is unsafe."""


@dataclass
class Archive:
    comment: str = ""
    members: dict[str, str] = field(default_factory=dict)

    def first(self) -> tuple[str, str] | None:
        """The manifest: by convention the first member."""
        return next(iter(self.members.items()), None)

    def tree(self, directory: str) -> dict[str, str]:
        """Members below ``directory``, with that prefix removed."""
        prefix = directory.rstrip("/") + "/"
        return {path[len(prefix) :]: text for path, text in self.members.items() if path.startswith(prefix)}

    def directories(self) -> list[str]:
        """Top-level directory names, in order of appearance."""
        return list(dict.fromkeys(path.split("/", 1)[0] for path in self.members if "/" in path))


def check_path(path: str) -> str:
    """Return ``path`` if it is a safe relative POSIX path, else raise TxtarError."""
    parts = path.split("/")
    if path.startswith("/") or "\\" in path or any(part in ("", ".", "..") for part in parts):
        raise TxtarError(f"unsafe member path: {path!r}")
    return path


def parse(text: str) -> Archive:
    comment: list[str] = []
    members: dict[str, list[str]] = {}
    current = comment
    for line in _LINE.findall(text):
        match = _MARKER.fullmatch(line.rstrip("\r\n"))
        if match is None:
            current.append(line)
            continue
        path = check_path(match.group(1))
        if path in members:
            raise TxtarError(f"duplicate member: {path!r}")
        current = members[path] = []
    return Archive("".join(comment), {path: "".join(lines) for path, lines in members.items()})


def load(path: str | Path) -> Archive:
    # newline="" keeps carriage returns, so a CRLF fixture stays a CRLF file.
    with open(path, encoding="utf-8", newline="") as handle:
        return parse(handle.read())


def materialise(files: dict[str, str], root: str | Path) -> list[str]:
    """Write ``files`` below ``root`` and return the paths written."""
    root = Path(root)
    for path, text in files.items():
        target = root / check_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
    return list(files)
