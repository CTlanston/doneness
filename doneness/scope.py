"""Decides which change is being verified, and classifies its files."""

from __future__ import annotations

import configparser
import json
import os
import re
import tomllib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from doneness import gitio, util
from doneness.config import CONFIG_NAME, Config
from doneness.errors import UsageError

PYTHON = "python"
JS = "js"
CODE = "code"

_EXTENSIONS = {
    PYTHON: ("py",),
    JS: ("js", "jsx", "ts", "tsx", "mjs", "cjs"),
    CODE: (
        "go", "rs", "swift", "java", "kt", "rb", "c", "h", "cc", "cpp", "cs", "php", "m", "mm", "scala", "sh",
    ),
}  # fmt: skip
_TIER = {extension: tier for tier, extensions in _EXTENSIONS.items() for extension in extensions}


def language(path: str) -> str | None:
    """Language tier of a file by extension, or None when it is not code."""
    name = path.rsplit("/", 1)[-1]
    return _TIER.get(name.rsplit(".", 1)[-1].lower()) if "." in name else None


def role(path: str, test_globs: Sequence[str]) -> str:
    if util.matches_any(test_globs, path):
        return "test"
    return "source" if language(path) else "other"


@dataclass
class ScopeFile:
    path: str
    status: str  # "added" | "modified" | "deleted" | "present" (scope is not a diff)
    role: str  # "test" | "source" | "other"
    lang: str | None
    ranges: list[tuple[int, int]]  # changed line ranges, inclusive; the whole file when ``whole``
    whole: bool
    sha256: str | None

    def touches(self, first: int, last: int) -> bool:
        """True when lines ``first``..``last`` overlap the change."""
        return self.whole or any(start <= last and end >= first for start, end in self.ranges)

    def lines(self) -> set[int]:
        return {line for start, end in self.ranges for line in range(start, end + 1)}


@dataclass
class Scope:
    kind: str  # "diff" | "explicit" | "all"
    resolution: str
    summary: str  # how people read it, e.g. "changed vs HEAD (uncommitted)"
    base: str | None = None
    files: list[ScopeFile] = field(default_factory=list)
    change_set: list[str] = field(default_factory=list)  # every changed path, before `check.exclude`

    def existing(self, *, role: str | None = None, lang: str | None = None) -> list[ScopeFile]:
        return [
            item
            for item in self.files
            if item.status != "deleted" and (role is None or item.role == role) and (lang is None or item.lang == lang)
        ]


@dataclass(frozen=True)
class Selection:
    """What the command line says about the scope."""

    base: str | None = None
    changed: tuple[str, ...] | None = None
    everything: bool = False
    exact: bool = False  # compare with ``base`` itself, wherever the history went since


def _line_count(data: bytes) -> int:
    return len(data.splitlines())


def _scope_file(root: Path, path: str, status: str, cfg: Config, ranges: list[tuple[int, int]] | None) -> ScopeFile:
    whole = ranges is None
    data = util.read_bytes(root / path) if status != "deleted" else None
    if ranges is None:
        count = _line_count(data) if data else 0
        ranges = [(1, count)] if count else []
    return ScopeFile(
        path=path,
        status=status,
        role=role(path, cfg.check.test_globs),
        lang=language(path),
        ranges=ranges,
        whole=whole and status != "deleted",
        sha256=util.sha256_bytes(data) if data is not None else None,
    )


def _diff_scope(root: Path, base: str, cfg: Config, resolution: str, summary: str) -> Scope:
    found = gitio.changes(root, base)
    scope = Scope("diff", resolution, summary, base, change_set=[change.path for change in found])
    for change in found:
        if util.matches_any(cfg.check.exclude, change.path) or (root / change.path).is_dir():
            continue  # a directory here is a submodule
        ranges = None
        if change.status == "modified":
            ranges = gitio.changed_lines(root, base, change.path)
        scope.files.append(_scope_file(root, change.path, change.status, cfg, ranges))
    return scope


def _explicit_scope(root: Path, cwd: Path, paths: Sequence[str], cfg: Config) -> Scope:
    listed: list[str] = []
    for given in paths:
        absolute = Path(os.path.realpath(cwd / given))
        if not absolute.is_relative_to(root):
            raise UsageError(f"--changed: {given} is outside the workspace")
        rel = absolute.relative_to(root).as_posix()
        if absolute.is_dir():
            prefix = "" if rel == "." else rel + "/"
            listed += [prefix + name for name in util.walk_files(absolute)]
        elif absolute.is_file():
            listed.append(rel)
        else:
            raise UsageError(f"--changed: no such file: {given}")
    listed = sorted(set(listed))
    kept = [path for path in listed if not util.matches_any(cfg.check.exclude, path)]
    scope = Scope("explicit", "1: files listed with --changed", "listed", change_set=listed)
    scope.files = [_scope_file(root, path, "present", cfg, None) for path in kept]
    return scope


def _whole_scope(root: Path, cfg: Config, resolution: str, in_git: bool) -> Scope:
    scope = Scope("all", resolution, "in the workspace")
    scope.files = [_scope_file(root, path, "present", cfg, None) for path in workspace_files(root, cfg, in_git=in_git)]
    return scope


def workspace_files(root: Path, cfg: Config, *, in_git: bool) -> list[str]:
    """Every file that belongs to the project: not ignored by git and not matched by ``check.exclude``."""
    if not in_git:
        return list(util.walk_files(root, cfg.check.exclude))
    return [
        path for path in gitio.files(root) if not util.matches_any(cfg.check.exclude, path) and (root / path).is_file()
    ]


def protected_by(cfg: Config, path: str) -> str | None:
    """The pattern that protects ``path``, if one does. The config file is always protected."""
    return CONFIG_NAME if path == CONFIG_NAME else util.first_match(cfg.check.protected, path)


def is_dirty(root: Path, cfg: Config) -> bool:
    """True when there is uncommitted work. What ``check.exclude`` hides is not work, unless it is protected."""
    if not gitio.is_dirty(root):
        return False
    base = gitio.head(root)
    if base is None:
        return True
    return any(
        protected_by(cfg, change.path) or not util.matches_any(cfg.check.exclude, change.path)
        for change in gitio.changes(root, base)
    )


EMPTY_DIGEST = util.sha256_text("")


def digest(root: Path, cfg: Config, base: str) -> str:
    """Identity of the change against ``base``: which files differ, and what each of them holds now."""
    lines = [
        f"{change.path}\0{util.sha256_file(root / change.path) or 'DELETED'}"
        for change in gitio.changes(root, base)
        if not util.matches_any(cfg.check.exclude, change.path)
    ]
    return util.sha256_text("\n".join(sorted(lines)))


def _pick_base(root: Path, cfg: Config, selection: Selection) -> tuple[str, str, str] | None:
    """Rules 2, 4b and 4c: ``(commit, resolution, summary)``, or None when the scope is not a diff."""
    if selection.changed is not None or (selection.everything and selection.base is None):
        return None
    revision = selection.base or (cfg.check.base if cfg.check.base != "auto" else None)
    if revision is not None:
        commit = gitio.resolve(root, revision)
        if commit is None:
            raise UsageError(f"unknown base revision: {revision}")
        origin = "--base" if selection.base else "check.base"
        shown = revision[:7] if re.fullmatch(r"[0-9a-f]{40,64}", revision) else revision
        # What was added to the base after this work left it is not part of this change.
        fork = None if selection.exact else gitio.merge_base(root, commit)
        if fork is not None and fork != commit:
            resolution = f"2: work tree vs the merge base with {shown} ({origin})"
            return fork, resolution, f"changed vs {shown} (merge base {fork[:7]})"
        return commit, f"2: work tree vs {shown} ({origin})", f"changed vs {shown}"
    current = gitio.head(root)
    if current is None:
        return None
    if is_dirty(root, cfg):
        return current, "4b: uncommitted changes vs HEAD", "changed vs HEAD (uncommitted)"
    parent = gitio.resolve(root, "HEAD~1")
    if parent is None:
        return None
    return parent, "4c: last commit vs HEAD~1", "changed vs HEAD~1 (last commit)"


def resolve(root: Path, cfg: Config, selection: Selection, *, in_git: bool, cwd: Path | None = None) -> Scope:
    """Apply the resolution order: listed files, a base, everything, then what git suggests."""
    if selection.changed is not None:
        return _explicit_scope(root, cwd or root, selection.changed, cfg)
    if not in_git:
        if selection.base:
            raise UsageError("--base needs a git work tree")
        reason = "3: --all" if selection.everything else "4a: not a git work tree"
        return _whole_scope(root, cfg, reason, in_git)
    picked = _pick_base(root, cfg, selection)
    if picked is None:
        if selection.everything:
            reason = "3: --all"
        elif gitio.head(root) is None:
            reason = "4a: no commit yet"
        else:
            reason = "4d: the only commit, nothing to compare with"
        return _whole_scope(root, cfg, reason, in_git)
    return _diff_scope(root, picked[0], cfg, picked[1], picked[2])


def judged_by(
    root: Path, cfg: Config, selection: Selection, rebuild: Callable[[bytes | None], Config], *, trust: bool
) -> tuple[Config, str | None]:
    """Return the configuration that may judge this change, and a notice when it is not the one on disk.

    A change must not choose its own judge. If ``doneness.toml`` differs from its version at the base, the base
    version is used. The base itself is chosen without help from the edited file: from the command line, else
    from git, and only then from the base version's own ``check.base``.
    """
    if trust or selection.changed is not None:
        return cfg, None
    path = root / CONFIG_NAME

    def version_at(commit: str) -> tuple[bool, bytes | None]:
        then = gitio.show(root, commit, CONFIG_NAME)
        return then != util.read_bytes(path), then

    def use(then: bytes | None) -> tuple[Config, str]:
        origin = "its version at the base" if then is not None else "the built-in defaults"
        return rebuild(then), f"{CONFIG_NAME} is part of this change; using {origin} instead"

    neutral = rebuild(None)
    tentative = _pick_base(root, neutral, Selection(base=selection.base, exact=selection.exact))
    notice = None
    if tentative is not None:
        differs, then = version_at(tentative[0])
        if differs:
            cfg, notice = use(then)
    if selection.base is None and cfg.check.base != "auto":
        final = _pick_base(root, cfg, selection)
        if final is not None:
            differs, then = version_at(final[0])
            if differs:
                cfg, notice = use(then)
    return cfg, notice


# --------------------------------------------------------------------------------------------------------------
# Test command


def _ini_has(path: Path, section: str) -> bool:
    data = util.read_bytes(path)
    if data is None:
        return False
    parser = configparser.RawConfigParser(strict=False, allow_no_value=True)
    try:
        parser.read_string(data.decode("utf-8", "replace"))
    except configparser.Error:
        return f"[{section}]".encode() in data
    return parser.has_section(section)


def _uses_pytest(root: Path, cfg: Config, in_git: bool) -> bool:
    if (root / "pytest.ini").is_file() or _ini_has(root / "tox.ini", "pytest"):
        return True
    if _ini_has(root / "setup.cfg", "tool:pytest"):
        return True
    pyproject = util.read_bytes(root / "pyproject.toml")
    if pyproject is not None:
        try:
            tool = tomllib.loads(pyproject.decode("utf-8", "replace")).get("tool", {})
            if "ini_options" in tool.get("pytest", {}):
                return True
        except (tomllib.TOMLDecodeError, AttributeError, TypeError):
            pass
    files = workspace_files(root, cfg, in_git=in_git)
    return any(path.rsplit("/", 1)[-1] == "conftest.py" for path in files) or _written_for_pytest(root, files)


_IMPORTS_PYTEST = re.compile(rb"^[ \t]*(?:import|from)[ \t]+pytest\b", re.MULTILINE)
_BARE_TEST = re.compile(rb"^(?:async[ \t]+)?def[ \t]+test\w*[ \t]*\(", re.MULTILINE)
_TEST_CASE = re.compile(rb"\b(?:unittest|TestCase)\b")


def _written_for_pytest(root: Path, files: Iterable[str]) -> bool:
    """True when the tests import pytest, or are bare functions throughout. ``unittest`` would not find those."""
    bare = classes = False
    for path in files:
        name = path.rsplit("/", 1)[-1]
        if name.endswith(".py") and (name.startswith("test") or name.endswith("_test.py")):
            source = util.read_bytes(root / path) or b""
            if _IMPORTS_PYTEST.search(source):
                return True
            bare = bare or _BARE_TEST.search(source) is not None
            classes = classes or _TEST_CASE.search(source) is not None
    return bare and not classes


def _unittest_command(root: Path) -> str | None:
    for name in ("tests", "test"):
        directory = root / name
        if directory.is_dir() and any(directory.rglob("test*.py")):
            top = " -t ." if (directory / "__init__.py").is_file() else ""
            return f"{{user_python}} -m unittest discover -s {name}{top}"
    return None


def _npm_command(root: Path) -> str | None:
    data = util.read_bytes(root / "package.json")
    if data is None:
        return None
    try:
        script = json.loads(data).get("scripts", {}).get("test", "")
    except (ValueError, AttributeError):
        return None
    usable = isinstance(script, str) and script.strip() and "no test specified" not in script
    return "npm test --silent" if usable else None


def _make_command(root: Path) -> str | None:
    data = util.read_bytes(root / "Makefile")
    return "make test" if data and re.search(rb"^test:", data, re.MULTILINE) else None


def find_test_command(root: Path, cfg: Config, *, in_git: bool) -> tuple[str, str]:
    """Return ``(command template, where it came from)``; both empty when there is none."""
    if cfg.check.test_cmd.strip():
        return cfg.check.test_cmd, "configured"
    if _uses_pytest(root, cfg, in_git):
        return "{user_python} -m pytest -q", "detected: pytest"
    detected: tuple[tuple[str | None, str], ...] = (
        (_unittest_command(root), "unittest"),
        (_npm_command(root), "package.json"),
        ("go test ./..." if (root / "go.mod").is_file() else None, "go.mod"),
        ("cargo test" if (root / "Cargo.toml").is_file() else None, "Cargo.toml"),
        ("swift test" if (root / "Package.swift").is_file() else None, "Package.swift"),
        (_make_command(root), "Makefile"),
    )
    for command, origin in detected:
        if command:
            return command, f"detected: {origin}"
    return "", ""


def same_effect(root: Path, one: Config, other: Config, *, in_git: bool) -> bool:
    """True when both configs make the gate do the same. Writing down the detected test command changes nothing."""

    def effective(cfg: Config) -> dict[str, object]:
        command, _ = find_test_command(root, cfg, in_git=in_git)
        return {**cfg.data, "check": {**cfg.check, "test_cmd": command}}

    return effective(one) == effective(other)


# --------------------------------------------------------------------------------------------------------------
# Change kind


def change_kind(setting: str) -> tuple[str, str]:
    """Return ``(kind, source)``. Only ``--kind`` and ``check.kind`` can say that a change is a refactoring.

    The claim is not asked. A refactoring is judged more leniently, and an agent that adds "and fixed a typo" to its
    message must not get a better verdict for it. A change that leaves the code as it was can speak for itself; see
    ``verify.prepare``.
    """
    return ("behavior", "default") if setting == "auto" else (setting, "explicit")
