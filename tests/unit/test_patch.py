"""The journaled patch: whatever happens during an experiment, the files come back."""

import ctypes
import json
import os
import signal
import stat
import struct
import subprocess
import sys
import textwrap
import time
import unittest
from unittest import mock

from doneness import ledger, patch, util
from doneness.errors import BusyError, PatchConflict, PatchError
from doneness.patch import Patch
from tests.helpers import IsolatedCase, run_cli, tool_env


class PatchCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.project = self.workspace({"a.py": "original a\n", "pkg/b.py": "original b\n"})
        self.root = self.project.root
        self.state = self.root / util.STATE_DIR
        self.found = self.project.snapshot()

    def assert_untouched(self):
        self.assertEqual(self.project.snapshot(), self.found)
        self.assertFalse((self.state / patch.JOURNAL).exists())
        self.assertFalse((self.state / patch.BACKUP).exists())


class RestoreTest(PatchCase):
    def test_content_during_and_after(self):
        with Patch(self.root, {"a.py": b"changed\n", "pkg/b.py": None, "new/deep/c.py": b"added\n"}):
            self.assertEqual(self.project.read("a.py"), "changed\n")
            self.assertFalse((self.root / "pkg/b.py").exists())
            self.assertEqual(self.project.read("new/deep/c.py"), "added\n")
        self.assert_untouched()
        self.assertFalse((self.root / "new").exists())  # directories it had to make are gone too

    def test_after_an_exception(self):
        for error in (ValueError, KeyboardInterrupt, SystemExit):
            with self.subTest(error=error.__name__):
                with self.assertRaises(error), Patch(self.root, {"a.py": b"changed\n"}):
                    raise error
                self.assert_untouched()

    def test_mode_is_kept(self):
        (self.root / "a.py").chmod(0o750)
        self.found = self.project.snapshot()
        with Patch(self.root, {"a.py": b"changed\n"}):
            self.assertEqual(stat.S_IMODE((self.root / "a.py").stat().st_mode), 0o750)
        self.assert_untouched()

    def test_mode_of_a_file_that_was_not_there(self):
        with Patch(self.root, {"run.sh": b"x", "plain.py": b"x"}, {"run.sh": 0o755}):
            modes = [stat.S_IMODE((self.root / name).stat().st_mode) for name in ("run.sh", "plain.py")]
            self.assertEqual(modes, [0o755, 0o644])
        self.assert_untouched()

    def test_absent_stays_absent(self):
        with Patch(self.root, {"nothing.py": None}):
            self.assertFalse((self.root / "nothing.py").exists())
        self.assert_untouched()

    def test_a_directory_that_got_another_file_is_kept(self):
        with Patch(self.root, {"new/c.py": b"added\n"}):
            self.project.write({"new/other.txt": "someone else's"})
        self.assertEqual(self.project.read("new/other.txt"), "someone else's")
        self.assertFalse((self.root / "new/c.py").exists())

    def test_nothing_to_do(self):
        with Patch(self.root, {}):
            pass
        self.assert_untouched()


class OrderTest(PatchCase):
    def test_the_journal_comes_before_the_first_write(self):
        seen = {}

        def place(root, path, data, mode):
            if not seen:
                seen["journal"] = json.loads((self.state / patch.JOURNAL).read_text())
                seen["backup"] = (self.state / patch.BACKUP / "0").read_bytes()
                seen["file"] = self.project.read("a.py")
            return original(root, path, data, mode)

        original = patch._place
        with mock.patch.object(patch, "_place", place), Patch(self.root, {"a.py": b"changed\n"}):
            pass
        self.assertEqual((seen["backup"], seen["file"]), (b"original a\n", "original a\n"))
        entry = seen["journal"]["entries"][0]
        self.assertEqual((entry["path"], entry["existed"]), ("a.py", True))
        self.assertEqual(entry["sha256"], util.sha256_bytes(b"original a\n"))
        self.assertEqual(entry["patched_sha256"], util.sha256_bytes(b"changed\n"))
        self.assertEqual(seen["journal"]["pid"], os.getpid())

    def test_a_write_that_fails_halfway(self):
        def place(root, path, data, mode):
            if data == b"two":
                raise OSError("disk full")
            return original(root, path, data, mode)

        original = patch._place
        with (
            mock.patch.object(patch, "_place", place),
            self.assertRaisesRegex(OSError, "disk full"),
            Patch(self.root, {"a.py": b"one", "pkg/b.py": b"two"}),
        ):
            self.fail("the block must not run")
        self.assert_untouched()

    def test_a_backup_that_fails(self):
        with (
            mock.patch.object(util, "atomic_write", side_effect=OSError("no space left")),
            self.assertRaisesRegex(PatchError, "cannot back up files .* no space left"),
            Patch(self.root, {"a.py": b"changed\n"}),
        ):
            self.fail("the block must not run")
        self.assert_untouched()

    def test_an_unfinished_journal_is_not_overwritten(self):
        util.state_dir(self.root)
        (self.state / patch.JOURNAL).write_text("{}")
        with self.assertRaises(PatchError), Patch(self.root, {"a.py": b"changed\n"}):
            self.fail("the block must not run")
        self.assertEqual(self.project.snapshot(), self.found)


class RefusalTest(PatchCase):
    def test_links_and_special_files(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.root / "link.py").symlink_to("a.py")
        (self.root / "elsewhere").symlink_to(outside)
        os.mkfifo(self.root / "pipe")
        experiment = Patch(self.root, {"link.py": b"x", "elsewhere/c.py": b"x", "pipe": b"x", "a.py": b"x"})
        with experiment:
            self.assertEqual(self.project.read("a.py"), "x")
            self.assertEqual(list(outside.iterdir()), [])
        expected = {"link.py": "symlink", "elsewhere/c.py": "outside-workspace", "pipe": "not-a-regular-file"}
        self.assertEqual(experiment.skipped, expected)
        self.assertEqual(self.project.read("a.py"), "original a\n")


class ConflictTest(PatchCase):
    def test_a_file_that_someone_else_wrote_to(self):
        with self.assertRaisesRegex(PatchConflict, r"a\.py changed during an experiment"):
            with Patch(self.root, {"a.py": b"changed\n", "pkg/b.py": b"changed\n"}):
                self.project.write({"a.py": "an edit by a person\n"})
        self.assertEqual(self.project.read("a.py"), "an edit by a person\n")
        self.assertEqual(self.project.read("a.py.doneness-orig"), "original a\n")
        self.assertEqual(self.project.read("pkg/b.py"), "original b\n")

    def test_a_file_that_someone_else_deleted(self):
        with self.assertRaises(PatchConflict), Patch(self.root, {"a.py": b"changed\n"}):
            self.project.remove("a.py")
        self.assertFalse((self.root / "a.py").exists())
        self.assertEqual(self.project.read("a.py.doneness-orig"), "original a\n")

    def test_a_file_that_someone_else_put_back(self):
        with Patch(self.root, {"a.py": b"changed\n"}):
            self.project.write({"a.py": "original a\n"})
        self.assert_untouched()


class TimestampTest(PatchCase):
    def test_versions_of_equal_length_get_different_seconds(self):
        # Python decides by time (in seconds) and size whether a .pyc file is current.
        with Patch(self.root, {"a.py": b"changed  a\n"}):
            during = (self.root / "a.py").stat()
        after = (self.root / "a.py").stat()
        self.assertEqual(during.st_size, after.st_size)
        self.assertNotEqual(int(during.st_mtime), int(after.st_mtime))

    def test_other_versions_cost_no_time(self):
        with mock.patch.object(time, "sleep", side_effect=AssertionError("must not wait")):
            with Patch(self.root, {"a.py": b"longer than before\n"}):
                pass
        self.assert_untouched()


class DarwinProcessStartTest(unittest.TestCase):
    """macOS has no /proc. A stand-in for libproc lets the code that reads its answer run everywhere."""

    PID = 4321
    SIZE = 136  # sizeof(struct proc_bsdinfo)

    def look_up(self):
        """Ask as on a Mac: the platform says so, and there is no /proc to read."""
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(util, "read_bytes", return_value=None):
            return patch._process_start(self.PID)

    def process_start(self, filled=SIZE, answered_pid=PID):
        answer = bytearray(self.SIZE)
        struct.pack_into("=I", answer, 12, answered_pid)  # pbi_pid
        struct.pack_into("=QQ", answer, 120, 1_700_000_000, 42)  # pbi_start_tvsec, pbi_start_tvusec

        def proc_pidinfo(pid, flavor, arg, buffer, size):
            self.assertGreaterEqual(size, len(answer))  # before the copy, which would write past a smaller buffer
            ctypes.memmove(buffer, bytes(answer), len(answer))
            return filled

        with mock.patch.object(ctypes, "CDLL") as cdll:
            native = cdll.return_value.proc_pidinfo
            native.side_effect = proc_pidinfo
            started = self.look_up()
        cdll.assert_called_once_with("/usr/lib/libproc.dylib", use_errno=True)
        self.assertEqual(native.call_args.args[:3], (self.PID, 3, 0))  # 3 is PROC_PIDTBSDINFO
        self.assertEqual(native.call_args.args[4], self.SIZE)
        self.assertEqual(
            native.argtypes, [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        )
        self.assertIs(native.restype, ctypes.c_int)
        return started

    def test_the_start_time(self):
        self.assertEqual(self.process_start(), "1700000000.000042")

    def test_a_short_read(self):
        for filled in (-1, 0, self.SIZE - 1):
            with self.subTest(filled=filled):
                self.assertIsNone(self.process_start(filled=filled))

    def test_the_answer_is_about_another_process(self):
        self.assertIsNone(self.process_start(answered_pid=self.PID + 1))

    def test_libproc_cannot_be_loaded(self):
        with mock.patch.object(ctypes, "CDLL", side_effect=OSError("not there")):
            self.assertIsNone(self.look_up())


class CrashTest(PatchCase):
    def die_during_an_experiment(self):
        """Start a process that patches two files and is killed while they are patched."""
        code = f"""
            import os, signal
            from pathlib import Path
            from doneness.patch import Patch
            with Patch(Path({str(self.root)!r}), {{"a.py": b"stub\\n", "pkg/b.py": None, "new/c.py": b"x"}}):
                os.kill(os.getpid(), signal.SIGKILL)
        """
        done = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], env=tool_env(), check=False)
        self.assertEqual(done.returncode, -signal.SIGKILL)
        self.assertEqual(self.project.read("a.py"), "stub\n")

    def test_the_next_command_repairs_it(self):
        self.project.write({"doneness.toml": '[check]\ntest_cmd = "true"\n'})
        self.found = self.project.snapshot()
        self.die_during_an_experiment()
        code, _, err = run_cli(["check", "--all", "--only", "syntax"], self.root)
        self.assertEqual(code, 3)
        self.assertIn("an earlier run was interrupted; restored a.py, pkg/b.py, new/c.py", err)
        self.assert_untouched()
        events = ledger.audit(self.state / "ledger.jsonl").events
        self.assertEqual(events[0]["type"], "journal.recovered")
        self.assertEqual(events[0]["data"], {"restored": ["a.py", "pkg/b.py", "new/c.py"], "conflicts": []})

    def test_an_edit_made_since_is_kept(self):
        self.die_during_an_experiment()
        self.project.write({"a.py": "an edit by a person\n"})
        recovery = patch.recover(self.root)
        self.assertEqual((recovery.restored, recovery.conflicts), (["pkg/b.py", "new/c.py"], ["a.py"]))
        self.assertIn("a.py had changed since", recovery.describe())
        self.assertEqual(self.project.read("a.py"), "an edit by a person\n")
        self.assertEqual(self.project.read("a.py.doneness-orig"), "original a\n")

    def test_nothing_to_recover(self):
        self.assertIsNone(patch.recover(self.root))

    def test_the_owner_is_still_running(self):
        with Patch(self.root, {"a.py": b"changed\n"}):
            with self.assertRaisesRegex(BusyError, "is running an experiment"):
                patch.recover(self.root)
            code, _, err = run_cli(["check", "--all"], self.root)
            self.assertEqual((code, self.project.read("a.py")), (75, "changed\n"))
            self.assertIn("is running an experiment in this workspace", err)
        self.assert_untouched()

    def test_a_reused_process_id_is_not_the_owner(self):
        self.die_during_an_experiment()
        path = self.state / patch.JOURNAL
        journal = json.loads(path.read_text())
        self.assertTrue(journal.get("pid_started"))
        self.assertNotEqual(journal["pid_started"], patch._process_start(os.getpid()))
        path.write_text(json.dumps({**journal, "pid": os.getpid()}))  # alive, but started at another time
        self.assertEqual(patch.recover(self.root).conflicts, [])
        self.assert_untouched()

    def test_a_damaged_journal(self):
        util.state_dir(self.root)
        (self.state / patch.JOURNAL).write_text("{")
        with self.assertRaisesRegex(PatchError, "is damaged"):
            patch.recover(self.root)


if __name__ == "__main__":
    unittest.main()
