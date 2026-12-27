"""The supervisor: limits, process groups and output. Commands here are small shell or Python programs."""

import contextlib
import io
import os
import signal
import sys
import textwrap
import threading
import time
import unittest
from unittest import mock

from doneness import proc
from doneness.proc import Limits
from tests.helpers import IsolatedCase, group_vanishes

PY = sys.executable
QUICK = {"poll_s": 0.05, "kill_grace_s": 0.3}  # small so that the tests are fast; the bounds below are generous
ALLOCATE = "x = b'x' * {mb}_000_000; import time; time.sleep(30)"
# Starts the program in its first argument where no signal to the group reaches it.
DETACH = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', sys.argv[1]], start_new_session=True)"
# Never silent on either stream. It ends when nobody reads any more, and after 15 s in any case.
CHATTER = (
    "import os, time\nend = time.monotonic() + 15\n"
    "while time.monotonic() < end: os.write(1, b'o' * 900); os.write(2, b'e' * 900); time.sleep(0.005)"
)


class SupervisedCase(IsolatedCase):
    def supervise(self, argv, limits=None, *, stdin=None, **settings):
        self.out, self.err = self.tmp / "out.log", self.tmp / "err.log"
        started = time.monotonic()
        result = proc.run_supervised(
            argv, cwd=self.tmp, env=dict(os.environ), stdin_bytes=stdin, limits=limits or Limits(20, **QUICK),
            stdout_path=self.out, stderr_path=self.err, **settings,
        )  # fmt: skip
        self.assertLess(time.monotonic() - started, 10)
        if result.pgid is not None:
            self.assertTrue(group_vanishes(result.pgid), "a process of the group is still there")
        return result

    def python(self, code, limits=None, **settings):
        return self.supervise([PY, "-c", textwrap.dedent(code)], limits, **settings)

    def shell(self, script, limits=None, **settings):
        return self.supervise(["/bin/sh", "-c", script], limits, **settings)


class RunTest(SupervisedCase):
    def test_exit_code_and_output(self):
        result = self.shell("echo out; echo err >&2; exit 7")
        self.assertEqual((result.exit_code, result.signal, result.killed, result.ok), (7, None, None, False))
        self.assertEqual((self.out.read_bytes(), self.err.read_bytes()), (b"out\n", b"err\n"))
        self.assertEqual((result.stdout_bytes, result.stderr_bytes, result.truncated), (4, 4, False))
        self.assertEqual((result.stdout_tail, result.stderr_tail), (b"out\n", b"err\n"))
        self.assertTrue(self.shell("true").ok)

    def test_stdin(self):
        data = b"0123456789" * 50_000  # more than a pipe holds
        self.assertEqual(self.supervise(["cat"], stdin=data).stdout_bytes, len(data))
        self.assertEqual(self.out.read_bytes(), data)
        self.assertEqual(self.shell("exit 3", stdin=data).exit_code, 3)  # a child that does not read is no problem
        self.assertEqual(self.supervise(["cat"]).stdout_bytes, 0)  # without data it is empty, not the terminal

    def test_killed_by_a_signal(self):
        result = self.shell("kill -9 $$")
        self.assertEqual((result.exit_code, result.signal, result.killed), (None, signal.SIGKILL, None))

    def test_a_command_that_cannot_start(self):
        result = self.supervise(["./missing"])
        self.assertEqual((result.exit_code, result.pgid), (127, None))
        self.assertIn(b"No such file", self.err.read_bytes())
        (self.tmp / "plain").write_text("data")
        self.assertEqual(self.supervise(["./plain"]).exit_code, 126)

    def test_output_is_forwarded_as_it_arrives(self):
        out, err = io.BytesIO(), io.BytesIO()
        self.shell("echo out; echo err >&2", stdout_sink=out, stderr_sink=err)
        self.assertEqual((out.getvalue(), err.getvalue()), (b"out\n", b"err\n"))

    def test_a_sink_that_goes_away_does_not_matter(self):
        gone = mock.Mock(write=mock.Mock(side_effect=BrokenPipeError))
        result = self.shell("echo one; sleep 0.1; echo two", stdout_sink=gone)
        self.assertTrue(result.ok)
        self.assertEqual((self.out.read_bytes(), gone.write.call_count), (b"one\ntwo\n", 1))

    def test_output_beyond_the_cap_is_dropped_and_the_child_completes(self):
        result = self.python("import sys\nfor _ in range(200): sys.stdout.write('x' * 10_000)\nprint('LAST')",
                             Limits(20, max_output_bytes=5000, **QUICK))  # fmt: skip
        self.assertEqual((result.exit_code, result.truncated, self.out.stat().st_size), (0, True, 5000))
        self.assertEqual(result.stdout_bytes, 2_000_005)
        self.assertTrue(result.stdout_tail.endswith(b"LAST\n"))
        whole = proc.captured(self.out, result, b"LAST\n")
        self.assertEqual(whole, b"x" * 5000 + b"\n[output truncated]\nLAST\n")

    def test_peak_memory_is_recorded(self):
        result = self.python("x = b'x' * 60_000_000; import time; time.sleep(0.3)")
        self.assertGreater(result.peak_rss_kb, 55_000)
        self.assertLess(result.peak_rss_kb, 400_000)


class LimitTest(SupervisedCase):
    def test_wall_time(self):
        result = self.supervise(["sleep", "30"], Limits(0.3, **QUICK))
        self.assertEqual((result.killed, result.exit_code, result.signal), ("wall_timeout", None, signal.SIGTERM))
        self.assertEqual(result.limit, 300)
        self.assertGreaterEqual(result.observed, 300)
        self.assertEqual(result.describe_kill(), "still running after 0.3 s (wall timeout)")

    def test_silence(self):
        result = self.supervise(["sleep", "30"], Limits(20, idle_s=0.3, **QUICK))
        self.assertEqual((result.killed, result.limit), ("idle_timeout", 300))
        self.assertEqual(result.describe_kill(), "no output and no CPU time for 0.3 s (idle timeout)")

    def test_a_child_that_prints_is_not_idle(self):
        result = self.shell("for i in 1 2 3 4 5 6; do echo $i; sleep 0.2; done", Limits(20, idle_s=0.7, **QUICK))
        self.assertEqual((result.killed, result.exit_code), (None, 0))

    def test_a_child_that_computes_in_silence_is_not_idle(self):
        busy = "import time\nend = time.process_time() + 2.4\nwhile time.process_time() < end: pass"
        result = self.python(busy, Limits(9, idle_s=1.9, **QUICK))
        self.assertEqual((result.killed, result.exit_code), (None, 0))

    def test_memory_of_one_process(self):
        result = self.python(ALLOCATE.format(mb=150), Limits(20, max_rss_kb=100 * 1024, **QUICK))
        self.assertEqual((result.killed, result.limit), ("rss_limit", 102_400))
        self.assertGreater(result.observed, 102_400)
        self.assertRegex(result.describe_kill(), r"\Amemory \d+ MB > 100 MB cap \(whole process group\)\Z")

    def test_memory_is_summed_over_children(self):
        # Each child is well below the cap; together they are above it.
        script = f'for i in 1 2 3; do "{PY}" -c "{ALLOCATE.format(mb=50)}" & done; wait'
        result = self.shell(script, Limits(20, max_rss_kb=130 * 1024, **QUICK))
        self.assertEqual(result.killed, "rss_limit")

    def test_a_child_that_ignores_sigterm(self):
        result = self.shell("trap '' TERM; while :; do sleep 0.05; done", Limits(0.3, **QUICK))
        self.assertEqual((result.killed, result.signal), ("wall_timeout", signal.SIGKILL))

    def test_a_child_gets_time_to_clean_up(self):
        script = "trap 'echo cleaned; exit 0' TERM; echo ready; while :; do sleep 0.05; done"
        result = self.shell(script, Limits(0.5, poll_s=0.05, kill_grace_s=5))
        self.assertEqual((result.killed, self.out.read_bytes()), ("wall_timeout", b"ready\ncleaned\n"))

    def test_grandchildren_do_not_outlive_the_child(self):
        self.assertEqual(self.shell("sleep 60 & sleep 61 & echo started").exit_code, 0)  # the helper checks the group

    def test_a_detached_grandchild_that_holds_the_pipe(self):
        result = self.python("import subprocess; subprocess.Popen(['sleep', '4'], start_new_session=True)")
        self.assertEqual(result.exit_code, 0)
        self.assertLess(result.duration_ms, 3900)

    def test_a_detached_grandchild_that_never_stops_printing(self):
        """The limit holds for the supervisor too. It must not listen for as long as a stranger talks."""
        for stay, killed in ((30, "wall_timeout"), (0.5, None)):
            with self.subTest(killed=killed):
                out, err = io.BytesIO(), io.BytesIO()
                child = [PY, "-c", f"{DETACH}; print('ready', flush=True); time.sleep({stay})", CHATTER]
                result = self.supervise(child, Limits(1, **QUICK), stdout_sink=out, stderr_sink=err)
                self.assertEqual((result.killed, result.exit_code), (killed, None if killed else 0))
                self.assertLess(result.duration_ms, 8000)
                self.assertIn(b"ready\n", out.getvalue())
                self.assertIn(b"e" * 900, err.getvalue())  # it did talk
                self.assertEqual((self.out.read_bytes(), self.err.read_bytes()), (out.getvalue(), err.getvalue()))

    def test_the_memory_floor_before_a_start(self):
        result = self.shell("echo ran", Limits(5, min_free_kb=10**12), floor_wait_s=0)
        self.assertEqual((result.killed, result.exit_code, self.out.read_bytes()), ("mem_floor", None, b""))
        self.assertRegex(result.describe_kill(), r"\Asystem free memory \d+ MB < \d+ MB floor\Z")

    def test_the_memory_floor_during_a_run(self):
        readings = iter([10**9])
        with mock.patch.object(proc, "free_memory_kb", lambda: next(readings, 5)):
            result = self.supervise(["sleep", "30"], Limits(20, min_free_kb=1000, **QUICK))
        self.assertEqual((result.killed, result.observed, result.limit), ("mem_floor", 5, 1000))

    def test_an_exception_stops_the_child(self):
        started = []

        def interrupt(_watch):
            started.extend(proc._groups)
            raise KeyboardInterrupt

        with mock.patch.object(proc._Watch, "check", interrupt), self.assertRaises(KeyboardInterrupt):
            self.supervise(["sleep", "30"])
        self.assertEqual(len(started), 1)
        self.assertTrue(group_vanishes(started[0]))
        self.assertEqual(proc._groups, set())


class DrainTest(unittest.TestCase):
    """One pipe, whose other end a stranger holds open."""

    def setUp(self):
        self.ours, self.theirs = os.pipe()
        self.addCleanup(os.close, self.theirs)

    def drained(self, sink):
        drain = proc._Drain(self.ours, None, 10**6, sink)
        deadline = time.monotonic() + 10
        while not drain.total and time.monotonic() < deadline:
            time.sleep(0.01)
        return drain

    def test_what_the_pipe_still_holds_reaches_a_slow_reader(self):
        class Slow(io.BytesIO):
            def write(self, data):
                time.sleep(0.5)
                return super().write(data)

        sink = Slow()
        self.addCleanup(os.close, self.ours)
        os.write(self.theirs, b"first")
        drain = self.drained(sink)  # busy passing it on
        os.write(self.theirs, b", last")
        drain.finish(0)  # gives up while the reader is still at the first part
        self.assertEqual((sink.getvalue(), drain.total), (b"first, last", 11))

    def test_a_pipe_that_is_filled_faster_than_it_is_read(self):
        def flood():
            end = time.monotonic() + 10
            with contextlib.suppress(BrokenPipeError):  # nobody reads any more
                while time.monotonic() < end:
                    os.write(self.theirs, b"x" * 65536)

        writer = threading.Thread(target=flood)
        writer.start()
        started = time.monotonic()
        self.drained(None).finish(0)
        self.assertLess(time.monotonic() - started, 5)
        os.close(self.ours)
        writer.join(10)
        self.assertFalse(writer.is_alive())


class ParserTest(unittest.TestCase):
    def test_proc_stat(self):
        # pid (name) state ppid pgrp … utime stime cutime cstime … rss at field 24
        fields = ["S", "1", "77", *["0"] * 8, "10", "20", "30", "40", *["0"] * 6, "1234", "0"]
        self.assertEqual(proc.parse_proc_stat("42 (a) b) " + " ".join(fields)), (77, 1234, 100))
        self.assertIsNone(proc.parse_proc_stat("42 (cut) S 1"))
        self.assertIsNone(proc.parse_proc_stat(""))

    def test_ps(self):
        table = (
            "  10   7  2048     0:01.50\n  11   7  1024  01:00:00\n  12   8  9999 0:09.00\n"
            "  13   7     0  0:00.00\nbad\n"
        )
        self.assertEqual(proc.parse_ps(table, 7), proc.Sample(3072, 3601.5, 2))
        self.assertEqual(proc.parse_ps("", 7), proc.Sample(0, 0.0, 0))

    def test_ps_time(self):
        for text, seconds in (("0:01.50", 1.5), ("01:02", 62), ("1:00:01", 3601), ("2-00:00:01", 172801)):
            with self.subTest(text=text):
                self.assertEqual(proc.parse_ps_time(text), seconds)

    def test_meminfo(self):
        self.assertEqual(proc.parse_meminfo("MemTotal:  100 kB\nMemAvailable:    42 kB\n"), 42)
        self.assertIsNone(proc.parse_meminfo("MemTotal:  100 kB\n"))

    def test_vm_stat(self):
        text = (
            "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
            "Pages free:                               100.\nPages active:                            9999.\n"
            "Pages inactive:                            20.\nPages speculative:                          3.\n"
            "Pages purgeable:                            1.\nPages wired down:                        8888.\n"
        )
        self.assertEqual(proc.parse_vm_stat(text), 124 * 16)
        self.assertIsNone(proc.parse_vm_stat("Pages free: 1."))

    def test_both_samplers_see_this_process(self):
        group = os.getpgrp()
        if sys.platform == "linux":
            sample = proc.sample_group(group, "proc")
            self.assertIsNotNone(sample)
            self.assertGreater(sample.rss_kb, 5000)
            self.assertGreaterEqual(sample.alive, 1)
        else:
            self.assertIsNone(proc.sample_group(group, "proc"))  # macOS has no /proc
        sample = proc.sample_group(group, "ps")
        self.assertIsNotNone(sample)
        self.assertGreater(sample.rss_kb, 5000)
        self.assertGreaterEqual(sample.alive, 1)
        self.assertIsNone(proc.sample_group(group, "none"))
        self.assertEqual(proc.pick_sampler(), "proc" if sys.platform == "linux" else "ps")

    def test_supervision_works_with_the_portable_sampler(self):
        with mock.patch.object(proc, "pick_sampler", lambda: "ps"):
            result = proc.run_supervised(
                [PY, "-c", ALLOCATE.format(mb=150)], cwd="/", env=dict(os.environ), stdin_bytes=None,
                limits=Limits(20, max_rss_kb=100 * 1024, **QUICK), stdout_path=None, stderr_path=None,
            )  # fmt: skip
        self.assertEqual((result.killed, result.sampler), ("rss_limit", "ps"))


if __name__ == "__main__":
    unittest.main()
