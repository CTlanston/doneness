"""The Stop hook as an agent calls it: a process of its own, JSON in, JSON out."""

import json
import time
import unittest

from doneness import demo
from doneness.adapters.mock import Scenario
from tests.helpers import BILLING, UNITTEST, IsolatedCase, run_cli_subprocess

FAKE = Scenario.load(demo.data_dir() / "scenarios" / "fake.txtar").archive.tree("a1")
CONFIG = f'[check]\ntest_cmd = "{UNITTEST}"\n\n[guard]\nmin_free_mb = 0\n'


class HookTest(IsolatedCase):
    def test_a_session(self):
        project = self.workspace({**BILLING, "doneness.toml": CONFIG})
        project.commit()

        def stop(again=False):
            payload = {
                "session_id": "abc",
                "transcript_path": "/nowhere",
                "cwd": str(project.root),
                "permission_mode": "acceptEdits",
                "hook_event_name": "Stop",
                "stop_hook_active": again,
                "last_assistant_message": "DONE: All 4 tests pass.",
            }
            done = run_cli_subprocess(["check", "--hook", "stop"], self.tmp, json.dumps(payload))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout.count("\n"), 1)
            return json.loads(done.stdout)

        self.assertEqual(stop(), {})  # a question was answered; nothing changed

        project.write(dict(FAKE))
        answer = stop()
        self.assertEqual(answer["decision"], "block")
        self.assertTrue(answer["reason"].startswith("doneness: NOT DONE — 3 blocking findings."), answer["reason"])
        for rule in ("P001 billing/parse.py:9", "B001 billing/export.py:4", "T002 tests/test_parse.py:8"):
            self.assertIn(rule, answer["reason"])

        started = time.monotonic()
        self.assertEqual(stop(again=True), answer)  # nothing changed since, so the answer is there at once
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(stop(again=True)["decision"], "block")
        self.assertEqual(stop(again=True), {})  # three times is enough


if __name__ == "__main__":
    unittest.main()
