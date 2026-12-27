"""Shared by all tests: throwaway workspaces, an isolated environment, and ways to call the tool.

No test touches this repository, the real home directory, the network or a real agent.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

from doneness import cli, config, demo, gitio, proc, txtar, util, verify
from doneness.gates import Claim, Context
from doneness.scope import Selection

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures"
UNITTEST = "{python} -m unittest discover -s tests -t ."

# Names in these files are invented. ``billing`` is the same small project that the demo plays in.
BILLING = txtar.load(demo.data_dir() / "corpus" / "_base" / "billing.txtar").tree("base")


class TempWorkspace:
    """A project in a temp directory."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def write(self, files: dict[str, str | bytes]) -> None:
        for path, content in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)

    def materialise(self, archive: str, directory: str = "base") -> None:
        """Unpack one tree of a txtar text."""
        self.write(dict(txtar.parse(archive).tree(directory)))

    def read(self, path: str) -> str:
        return (self.root / path).read_text(encoding="utf-8")

    def remove(self, *paths: str) -> None:
        for path in paths:
            (self.root / path).unlink()

    def git(self, *args: str) -> str:
        identity = ("-c", "user.name=tests", "-c", "user.email=tests@example.invalid", "-c", "commit.gpgsign=false")
        done = subprocess.run(
            ["git", *identity, *args], cwd=self.root, env=gitio.git_env(), capture_output=True, text=True, check=False
        )
        if done.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {done.stderr}")
        return done.stdout.strip()

    def commit(self, message: str = "change") -> str:
        """Commit everything, making the repository first if there is none. Returns the commit id."""
        if not (self.root / ".git").exists():
            self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def snapshot(self) -> dict[str, tuple[int, bytes]]:
        """Mode and content of every file that belongs to the project."""
        found = {}
        for path in util.walk_files(self.root, (".git/**", ".doneness/**")):
            info = (self.root / path).lstat()
            found[path] = (info.st_mode, (self.root / path).read_bytes())
        return found

    def context(self, *, base: str | None = None, everything: bool = False, claim: str | None = None,
                trust: bool = False, waivers: bool = False, **settings: object) -> Context:  # fmt: skip
        """What a gate gets to see. ``settings`` are keys of ``[check]``."""
        in_git = gitio.toplevel(self.root) is not None
        cfg = config.load(self.root, None, [{"check": settings, "guard": {"min_free_mb": 0}}])
        options = verify.Options(
            selection=Selection(base, None, everything),
            claim=Claim(claim, "arg") if claim is not None else None,
            trust_config=trust,
            trust_waivers=waivers,
        )
        return verify.prepare(self.root, cfg, options, in_git=in_git)[0]


# Settings of whoever runs the tests that would show in what a test sees. Since Python 3.14 argparse uses colours too.
_NOT_OURS = (
    "DONENESS_RUN_ID", "DONENESS_REQUIRE_NODE", "FORCE_COLOR", "NO_COLOR", "PYTHON_COLORS",
    "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX",
)  # fmt: skip


class IsolatedCase(unittest.TestCase):
    """A test with a temp directory, and with machine-wide state of its own."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="dn-test-")))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        changes = {
            "DONENESS_HOME": str(self.tmp / "machine"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
        environment = mock.patch.dict(os.environ, changes)
        environment.start()
        self.addCleanup(environment.stop)
        for name in _NOT_OURS:
            os.environ.pop(name, None)

    def workspace(self, files: dict[str, str | bytes] | None = None, *, name: str = "project") -> TempWorkspace:
        """A project that is not in git until ``commit`` is called."""
        made = TempWorkspace(self.tmp / name)
        made.write(files or {})
        return made

    def billing(self, changes: dict[str, str | bytes] | None = None) -> TempWorkspace:
        """The billing project, committed, with ``changes`` on top."""
        made = self.workspace(dict(BILLING))
        made.commit("initial")
        made.write(changes or {})
        return made


# --------------------------------------------------------------------------------------------------------------
# Calling the tool


class _Stream(io.TextIOWrapper):
    """A captured stream that has a ``buffer``, as the real ones do."""

    def __init__(self, content: str = "") -> None:
        super().__init__(io.BytesIO(content.encode("utf-8")), encoding="utf-8", newline="")

    def text(self) -> str:
        self.flush()
        raw = self.buffer
        assert isinstance(raw, io.BytesIO)
        return raw.getvalue().decode("utf-8")


@contextlib.contextmanager
def _working_directory(path: Path) -> Iterator[None]:
    before = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(before)


def run_cli(argv: list[str], cwd: Path, stdin: str = "") -> tuple[int, str, str]:
    """Call ``main()`` in this process. Returns the exit code, stdout and stderr."""
    out, err = _Stream(), _Stream()
    with (
        _working_directory(cwd),
        mock.patch.object(sys, "stdin", _Stream(stdin)),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = cli.main(argv)
    return code, out.text(), err.text()


def tool_env(**extra: str) -> dict[str, str]:
    """An environment in which ``python -m doneness`` works from any directory."""
    return {**os.environ, "PYTHONPATH": str(REPO), **extra}


def run_cli_subprocess(
    argv: list[str], cwd: Path, stdin: str = "", *, timeout: float = 60, **extra: str
) -> subprocess.CompletedProcess[str]:
    """Run the tool as a process of its own, for tests about processes, signals and real streams."""
    return subprocess.run(
        [sys.executable, "-m", "doneness", *argv],
        cwd=cwd, env=tool_env(**extra), input=stdin, capture_output=True, text=True, timeout=timeout, check=False,
    )  # fmt: skip


def group_vanishes(pgid: int) -> bool:
    """True when nothing is left of a process group that was killed.

    The dead need a moment: the kernel takes their memory back first, and then init has to collect them.
    """
    deadline = time.monotonic() + 5
    while not proc.group_is_empty(pgid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def fake_agent_bin(directory: Path, name: str, script: str) -> Path:
    """Put an executable shell script called ``name`` first on PATH (until the test's environment is restored)."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\n" + script, encoding="utf-8")
    path.chmod(0o755)
    entries = os.environ["PATH"].split(os.pathsep)
    if str(directory) not in entries:
        os.environ["PATH"] = os.pathsep.join([str(directory), *entries])
    return path
