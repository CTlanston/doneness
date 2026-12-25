"""``doneness guard``: limits for any command, checked on real processes. The guard story is in test_demo.py."""

import subprocess
import sys
import time
import unittest

from tests.helpers import IsolatedCase, group_vanishes, run_cli_subprocess, tool_env

CONFIG = "[guard]\nmin_free_mb = 0\npoll_interval_s = 0.05\nkill_grace_s = 0.3\nmax_concurrent_runs = 1\n"
HOG = "x = []\nimport time\nwhile len(x) < 60: x.append(b'x' * 10_000_000); time.sleep(0.02)\ntime.sleep(20)"


class GuardCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.project = self.workspace({"doneness.toml": CONFIG})

    def guard(self, *flags_and_command):
        done = run_cli_subprocess(["guard", *flags_and_command], self.project.root)
        self.out, self.err = done.stdout, done.stderr
        return done.returncode


class ExitCodeTest(GuardCase):
    def test_the_commands_own(self):
        self.assertEqual(self.guard("--", "sh", "-c", "echo out; exit 7"), 7)
        self.assertEqual(self.out, "out\n")
        self.assertRegex(self.err, r"\Adoneness: guard · \d\.\d\ds · peak .* · exit 7\n\Z")

    def test_memory(self):
        self.assertEqual(self.guard("--max-rss-mb", "150", "--", sys.executable, "-c", HOG), 124)
        self.assertRegex(self.err, r"killed: memory \d+ MB > 150 MB cap \(whole process group\)")

    def test_silence(self):
        self.assertEqual(self.guard("--idle-timeout", "0.4", "--", "sleep", "30"), 124)
        self.assertIn("killed: no output and no CPU time for 0.4 s (idle timeout)", self.err)

    def test_input_reaches_the_command(self):
        done = run_cli_subprocess(["guard", "-q", "--", "tr", "a-z", "A-Z"], self.project.root, "hello")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "HELLO", ""))


class GroupTest(GuardCase):
    def test_nobody_is_left_behind(self):
        script = "echo $$; sleep 40 & sleep 41 & sleep 42"
        for flags, code in ((["--timeout", "0.4"], 124), (["--max-rss-mb", "1"], 124)):
            with self.subTest(flags=flags):
                self.assertEqual(self.guard(*flags, "--", "sh", "-c", script), code)
                self.assertTrue(group_vanishes(int(self.out)))

    def test_children_of_a_command_that_ends_by_itself(self):
        self.assertEqual(self.guard("--", "sh", "-c", "echo $$; sleep 43 & exit 3"), 3)
        self.assertTrue(group_vanishes(int(self.out)))

    def test_a_process_that_left_the_group_cannot_hold_the_guard(self):
        """It is not killed, and it prints without a pause. ``--timeout 1`` ends the command all the same."""
        chatter = "import time\nend = time.monotonic() + 15\nwhile time.monotonic() < end: print('x' * 99, flush=True)"
        detach = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', sys.argv[1]], start_new_session=True)"
        script = f"{detach}; import time; time.sleep(30)"
        started = time.monotonic()
        self.assertEqual(self.guard("--timeout", "1", "--", sys.executable, "-c", script, chatter), 124)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("killed: still running after 1.0 s (wall timeout)", self.err)
        self.assertIn("x" * 99, self.out)


class SlotTest(GuardCase):
    def test_two_commands_and_one_slot(self):
        wait = "touch running; while [ ! -e stop ]; do sleep 0.05; done"
        guarded = [sys.executable, "-m", "doneness", "guard", "-q", "--", "sh", "-c", wait]
        first = subprocess.Popen(guarded, cwd=self.project.root, env=tool_env())
        self.addCleanup(first.wait)
        self.addCleanup(first.terminate)
        deadline = time.monotonic() + 20
        while not (self.project.root / "running").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.assertEqual(self.guard("--no-wait", "--", "true"), 75)
        self.assertEqual(self.guard("--no-slot", "--", "true"), 0)
        self.project.write({"stop": ""})
        self.assertEqual(self.guard("--", "true"), 0)  # waits for its turn
        self.assertEqual(first.wait(20), 0)


if __name__ == "__main__":
    unittest.main()
