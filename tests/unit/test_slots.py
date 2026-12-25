"""Locks that the kernel releases when their holder dies."""

import subprocess
import sys
import threading
import time
import unittest

from doneness import slots
from doneness.errors import BusyError, UsageError
from tests.helpers import IsolatedCase, tool_env

HOLD = """
import sys, time
from doneness import slots
with slots.run_slot(1, 0) as number:
    print(number, flush=True)
    time.sleep(60)
"""


class RunSlotTest(IsolatedCase):
    def test_slots_are_handed_out_and_come_back(self):
        with slots.run_slot(2, 0) as first, slots.run_slot(2, 0) as second:
            self.assertEqual({first, second}, {0, 1})
            self.assertEqual(slots.slots_in_use(2), 2)
        self.assertEqual(slots.slots_in_use(2), 0)

    def test_one_more_than_there_are(self):
        with (
            slots.run_slot(1, 0),
            self.assertRaisesRegex(BusyError, "all 1 run slot on this machine are in use") as caught,
        ):
            with slots.run_slot(1, 0):
                self.fail("two holders of one slot")
        self.assertEqual(caught.exception.exit_code, 75)

    def test_waiting_until_one_is_free(self):
        ready, notes = threading.Event(), []

        def holder():
            with slots.run_slot(1, 0):
                ready.set()
                time.sleep(0.3)

        thread = threading.Thread(target=holder)
        thread.start()
        ready.wait(5)
        with slots.run_slot(1, 10, poll_s=0.05, waiting=lambda: notes.append("waiting")) as number:
            self.assertEqual(number, 0)
        thread.join()
        self.assertEqual(notes, ["waiting"])

    def test_waiting_in_vain(self):
        started = time.monotonic()
        with slots.run_slot(1, 0), self.assertRaises(BusyError), slots.run_slot(1, 0.2, poll_s=0.05):
            self.fail("two holders of one slot")
        self.assertGreaterEqual(time.monotonic() - started, 0.2)

    def test_a_killed_holder_leaves_nothing_behind(self):
        holder = subprocess.Popen([sys.executable, "-c", HOLD], env=tool_env(), stdout=subprocess.PIPE)
        self.addCleanup(holder.stdout.close)
        self.assertEqual(holder.stdout.readline(), b"0\n")
        self.assertEqual(slots.slots_in_use(1), 1)
        holder.kill()
        holder.wait()
        with slots.run_slot(1, 0) as number:
            self.assertEqual(number, 0)

    def test_a_home_directory_that_cannot_be_used(self):
        (self.tmp / "machine").write_text("a file is in the way")
        with self.assertRaisesRegex(UsageError, "set DONENESS_HOME"), slots.run_slot(1, 0):
            self.fail("there is no place for a lock")


class WorkspaceLockTest(IsolatedCase):
    def test_exclusive(self):
        with slots.workspace_lock(self.tmp), self.assertRaisesRegex(BusyError, "another doneness process"):
            with slots.workspace_lock(self.tmp):
                self.fail("two processes in one workspace")

    def test_released_after_an_error(self):
        with self.assertRaises(ZeroDivisionError), slots.workspace_lock(self.tmp):
            raise ZeroDivisionError
        with slots.workspace_lock(self.tmp):
            self.assertTrue((self.tmp / ".doneness" / "lock").exists())

    def test_workspaces_are_independent(self):
        (self.tmp / "a").mkdir()
        (self.tmp / "b").mkdir()
        with slots.workspace_lock(self.tmp / "a"), slots.workspace_lock(self.tmp / "b"):
            self.assertTrue((self.tmp / "b" / ".doneness" / "lock").exists())


if __name__ == "__main__":
    unittest.main()
