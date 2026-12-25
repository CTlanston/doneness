"""Hashing, identifiers, files, globs, redaction and child environments."""

import datetime
import json
import os
import re
import signal
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from doneness import util
from doneness.errors import DeadlineReached, Terminated, UsageError
from tests.helpers import IsolatedCase

NOON = datetime.datetime(2026, 3, 4, 12, 5, 6, 78901, tzinfo=datetime.UTC)


class CanonicalJsonTest(unittest.TestCase):
    def test_key_order_does_not_matter(self):
        self.assertEqual(util.canonical_json({"b": 1, "a": [True, None]}), b'{"a":[true,null],"b":1}')
        self.assertEqual(util.canonical_json({"a": [True, None], "b": 1}), b'{"a":[true,null],"b":1}')

    def test_non_ascii_text_is_kept(self):
        self.assertEqual(util.canonical_json({"name": "Müller ✔"}), '{"name":"Müller ✔"}'.encode())

    def test_floats_are_refused_with_their_place(self):
        with self.assertRaisesRegex(TypeError, re.escape("$.a[1].b")):
            util.canonical_json({"a": [1, {"b": 0.5}]})

    def test_file_names_that_are_not_utf8_survive(self):
        name = os.fsdecode(b"caf\xe9.py")
        self.assertEqual(json.loads(util.canonical_json({"path": name}))["path"], name)
        self.assertEqual(json.loads(util.pretty_json({"path": name}))["path"], name)

    def test_without_floats(self):
        self.assertEqual(
            util.without_floats({"a": 2.0, "b": [0.25, 1], "c": (3.5,)}), {"a": 2, "b": ["0.25", 1], "c": ["3.5"]}
        )
        self.assertIs(type(util.without_floats(2.0)), int)

    def test_known_hashes(self):
        empty = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        self.assertEqual(util.sha256_bytes(b""), empty)
        self.assertEqual(util.sha256_text(""), empty)
        self.assertEqual(util.sha256_text("é"), util.sha256_bytes(b"\xc3\xa9"))


class IdentifierTest(unittest.TestCase):
    def test_id_format(self):
        self.assertRegex(util.new_id("rcpt"), r"\Arcpt_\d{8}T\d{6}Z_[0-9a-f]{8}\Z")
        self.assertTrue(util.new_id("run", NOON).startswith("run_20260304T120506Z_"))

    def test_ids_of_the_same_second_differ(self):
        self.assertEqual(len({util.new_id("x", NOON) for _ in range(50)}), 50)

    def test_timestamps_are_utc(self):
        self.assertEqual(util.iso_seconds(NOON), "2026-03-04T12:05:06Z")
        self.assertEqual(util.iso_millis(NOON), "2026-03-04T12:05:06.078Z")
        self.assertRegex(util.iso_seconds(), r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")


class FileTest(IsolatedCase):
    def test_atomic_write_replaces_and_leaves_nothing_else(self):
        target = self.tmp / "file.txt"
        util.atomic_write(target, "one")
        util.atomic_write(target, b"two", fsync=True)
        self.assertEqual(target.read_bytes(), b"two")
        self.assertEqual(os.listdir(self.tmp), ["file.txt"])

    def test_atomic_write_keeps_the_old_file_when_it_fails(self):
        target = self.tmp / "file.txt"
        target.write_text("old")
        with mock.patch("os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            util.atomic_write(target, "new")
        self.assertEqual(target.read_text(), "old")
        self.assertEqual(os.listdir(self.tmp), ["file.txt"])

    def test_atomic_write_respects_the_umask(self):
        before = os.umask(0o027)
        try:
            util.atomic_write(self.tmp / "file.txt", "x")
        finally:
            os.umask(before)
        self.assertEqual((self.tmp / "file.txt").stat().st_mode & 0o777, 0o640)

    def test_hash_of_what_cannot_be_read(self):
        self.assertIsNone(util.sha256_file(self.tmp / "missing"))
        self.assertIsNone(util.sha256_file(self.tmp))
        self.assertIsNone(util.read_bytes(self.tmp / "missing"))

    def test_state_directory_hides_itself_from_git(self):
        path = util.state_dir(self.tmp)
        self.assertEqual(path, self.tmp / ".doneness")
        self.assertEqual((path / ".gitignore").read_text(), "*\n")

    def test_state_directory_that_cannot_be_made(self):
        (self.tmp / ".doneness").write_text("a file is in the way")
        with self.assertRaisesRegex(UsageError, "cannot create"):
            util.state_dir(self.tmp)

    def test_home_directory(self):
        self.assertEqual(util.home_dir(), self.tmp / "machine")
        with mock.patch.dict(os.environ, {"DONENESS_HOME": "", "HOME": "/home/someone"}):
            self.assertEqual(util.home_dir(), Path("/home/someone/.doneness"))

    def test_walk_is_sorted_and_skips_excluded_directories(self):
        for path in ("b.py", "a/z.py", "a/c.txt", "node_modules/x/index.js", ".git/HEAD"):
            (self.tmp / path).parent.mkdir(parents=True, exist_ok=True)
            (self.tmp / path).write_text("")
        found = list(util.walk_files(self.tmp, [".git/**", "node_modules/**", "**/*.txt"]))
        self.assertEqual(found, ["a/z.py", "b.py"])

    def test_walk_does_not_follow_linked_directories(self):
        (self.tmp / "real").mkdir()
        (self.tmp / "real" / "file").write_text("")
        (self.tmp / "loop").symlink_to(self.tmp, target_is_directory=True)
        self.assertEqual(list(util.walk_files(self.tmp)), ["loop", "real/file"])


class GlobTest(unittest.TestCase):
    TABLE = (
        ("tests/**", "tests/test_a.py", True),
        ("tests/**", "tests/unit/deep/test_a.py", True),
        ("tests/**", "src/tests/test_a.py", False),
        ("tests/**", "tests", False),
        ("**/test_*.py", "test_a.py", True),
        ("**/test_*.py", "pkg/sub/test_a.py", True),
        ("**/test_*.py", "pkg/sub/my_test_a.py", False),
        ("*.py", "pkg/module.py", True),  # no slash: the base name counts too
        ("src/*.py", "src/a.py", True),
        ("src/*.py", "src/pkg/a.py", False),  # one star stays inside a segment
        ("**/__pycache__/**", "a/__pycache__/m.pyc", True),
        ("conftest.py", "tests/unit/conftest.py", True),
        ("file?.txt", "file1.txt", True),
        ("file?.txt", "file12.txt", False),
        ("file[0-9].txt", "file7.txt", True),
        ("file[!0-9].txt", "file7.txt", False),
        ("a+b(c).py", "a+b(c).py", True),
        ("a.py", "aXpy", False),
        ("[", "[", True),
    )

    def test_table(self):
        for pattern, path, expected in self.TABLE:
            with self.subTest(pattern=pattern, path=path):
                self.assertIs(util.glob_match(pattern, path), expected)

    def test_first_match_reports_the_pattern(self):
        self.assertEqual(util.first_match(["docs/**", "*.toml"], "sub/doneness.toml"), "*.toml")
        self.assertIsNone(util.first_match(["docs/**"], "src/a.py"))
        self.assertFalse(util.matches_any([], "a"))


class TextTest(unittest.TestCase):
    def test_colours_and_progress_are_removed(self):
        self.assertEqual(util.strip_ansi("\x1b[1;31mFAILED\x1b[0m"), "FAILED")
        self.assertEqual(util.plain_output("10%\r50%\r\x1b[32mdone\x1b[0m\r\n").split("\n")[:3], ["10%", "50%", "done"])

    def test_one_line(self):
        self.assertEqual(util.one_line("a\n  b\tc", 10), "a b c")
        self.assertEqual(util.one_line("abcdefghij", 5), "abcd…")

    def test_plural(self):
        self.assertEqual([util.plural(n, "gap") for n in (0, 1, 2)], ["0 gaps", "1 gap", "2 gaps"])
        self.assertEqual(util.plural(2, "retry", "retries"), "2 retries")

    def test_located(self):
        table = (
            (("it is bad", "a.py", 3, "f"), "a.py:3 f — it is bad"),
            (("it is bad", "a.py", None, ""), "a.py — it is bad"),
            (("it is bad", "", None, "f"), "f — it is bad"),
            (("it is bad", None, None, None), "it is bad"),
            (("the body of Box.f is empty", "a.py", 3, "Box.f"), "a.py:3 — the body of Box.f is empty"),
            (("find is empty", "a.py", 3, "f"), "a.py:3 f — find is empty"),
            (("Box.f is empty", "a.py", 3, "f"), "a.py:3 f — Box.f is empty"),
        )
        for given, expected in table:
            with self.subTest(expected=expected):
                self.assertEqual(util.located(*given), expected)

    def test_tail_and_clamp(self):
        self.assertEqual(util.tail_lines("a\nb\nc\n\n", 2), "b\nc")
        self.assertEqual([util.clamp(value, 15, 600) for value in (1, 20, 9000)], [15, 20, 600])


class RedactionTest(IsolatedCase):
    def test_workspace_and_home(self):
        redact = util.Redactor("/srv/work/project", "/home/someone")
        text = "at /srv/work/project/a.py line 3, see /home/someone/.cache"
        self.assertEqual(redact(text), "at ./a.py line 3, see ~/.cache")

    def test_a_longer_name_is_another_directory(self):
        redact = util.Redactor("/srv/project", "/home/someone")
        for text in ("/srv/project2/a", "/srv/project-old/a", "/home/someones/b", "/home/someone-else/b"):
            self.assertEqual(redact(text), text)

    def test_the_real_path_behind_a_link(self):
        (self.tmp / "real").mkdir()
        (self.tmp / "link").symlink_to(self.tmp / "real")
        redact = util.Redactor(self.tmp / "link", "/nonexistent-home")
        self.assertEqual(redact(f"{self.tmp}/real/x {self.tmp}/link/y"), "./x ./y")

    def test_a_workspace_inside_the_home_directory(self):
        redact = util.Redactor("/home/someone/project", "/home/someone")
        self.assertEqual(redact("/home/someone/project/a /home/someone/b"), "./a ~/b")

    def test_root_as_home_rewrites_nothing(self):
        self.assertEqual(util.Redactor(None, "/")("/etc/hosts"), "/etc/hosts")


class ChildEnvironmentTest(IsolatedCase):
    """Three situations: no virtual environment, the tool's own one, and the project's."""

    def setUp(self):
        super().setUp()
        self.tool_bin = self.tmp / "tool" / "bin"
        self.tool_bin.mkdir(parents=True)
        self.path = os.pathsep.join([str(self.tool_bin), "/usr/bin", "/bin"])

    def sanitise(self, *, prefix, virtual_env=None, path=None):
        return util.sanitised_path(path or self.path, prefix=str(prefix), base_prefix="/usr", virtual_env=virtual_env)

    def test_outside_a_virtual_environment(self):
        self.assertEqual(self.sanitise(prefix="/usr"), self.path)

    def test_the_tools_own_environment_is_removed(self):
        self.assertEqual(self.sanitise(prefix=self.tmp / "tool"), "/usr/bin:/bin")

    def test_also_through_a_link(self):
        (self.tmp / "alias").symlink_to(self.tool_bin)
        path = f"{self.tmp}/alias{os.pathsep}/usr/bin"
        self.assertEqual(self.sanitise(prefix=self.tmp / "tool", path=path), "/usr/bin")

    def test_the_projects_environment_stays(self):
        found = self.sanitise(prefix=self.tmp / "tool", virtual_env=str(self.tmp / "tool"))
        self.assertEqual(found, self.path)

    def test_nothing_in_a_test_run_names_the_tool(self):
        environ = {
            "PATH": "/usr/bin",
            "DONENESS_HOME": "/x",
            "my_doneness_flag": "1",
            "_": "/usr/bin/doneness",
            "LANG": "C",
        }
        env = util.suite_env("/tmp/pyc", environ)
        expected = {"PATH", "LANG", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"}
        self.assertEqual(set(env), expected)
        self.assertEqual(env["PYTHONPYCACHEPREFIX"], "/tmp/pyc")

    def test_user_python_prefers_python(self):
        for name in ("python3", "python"):
            (self.tool_bin / name).write_text("#!/bin/sh\n")
            (self.tool_bin / name).chmod(0o755)
        self.assertEqual(util.user_python({"PATH": str(self.tool_bin)}), "python")
        (self.tool_bin / "python").unlink()
        self.assertEqual(util.user_python({"PATH": str(self.tool_bin)}), "python3")

    def test_how_to_call_the_tool_again(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.tool_bin)}):
            with mock.patch.object(sys, "argv", ["/x/site-packages/doneness/__main__.py"]):
                self.assertEqual(util.invocation(), "python3 -m doneness")
            with mock.patch.object(sys, "argv", ["/cache/tools/doneness"]):
                self.assertEqual(util.invocation(), "uvx doneness")
            (self.tool_bin / "doneness").write_text("#!/bin/sh\n")
            (self.tool_bin / "doneness").chmod(0o755)
            self.assertEqual(util.invocation(), "doneness")


class SignalTest(unittest.TestCase):
    def test_signals_become_exceptions(self):
        with util.signal_handlers():
            with self.assertRaises(Terminated):
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(1)
            with self.assertRaises(KeyboardInterrupt):
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(1)

    def test_deferred_until_the_block_ends(self):
        reached = []
        with util.signal_handlers(), self.assertRaises(Terminated):
            with util.signals_deferred():
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.01)
                reached.append("the end of the block")
            reached.append("after the block")
        self.assertEqual(reached, ["the end of the block"])

    def test_handlers_are_put_back(self):
        before = signal.getsignal(signal.SIGTERM)
        with util.signal_handlers():
            self.assertIsNot(signal.getsignal(signal.SIGTERM), before)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_deadline(self):
        started = time.monotonic()
        with self.assertRaises(DeadlineReached), util.deadline(0.05):
            time.sleep(5)
        self.assertLess(time.monotonic() - started, 4)

    def test_deadline_that_is_met(self):
        with util.deadline(0.05):
            finished = True
        time.sleep(0.08)  # the alarm must not go off later
        self.assertTrue(finished)

    def test_other_threads_do_not_touch_signal_handlers(self):
        problems = []

        def work():
            try:
                with util.signal_handlers(), util.deadline(5), util.signals_deferred():
                    pass
            except Exception as exc:
                problems.append(exc)

        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
