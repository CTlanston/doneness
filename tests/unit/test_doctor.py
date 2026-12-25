"""``doneness doctor``: facts about the environment, and problems only where the gate could not work."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from doneness import doctor, gitio, patch, proc, slots, util
from tests.helpers import BILLING, IsolatedCase, fake_agent_bin, run_cli


class DoctorTest(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.project = self.workspace(dict(BILLING))
        self.project.commit()

    def examine(self):
        return doctor.examine(self.project.root, in_git=True, config_file=None)

    def test_a_healthy_project(self):
        fake_agent_bin(self.tmp / "bin", "claude", "echo 2.1.0\n")
        with mock.patch.object(proc, "free_memory_kb", lambda: 8_000_000):
            code, out, _ = run_cli(["doctor"], self.project.root)
            report = self.examine()
        self.assertEqual((code, report["problems"]), (0, []))
        self.assertIn("no problems found", out)
        self.assertRegex(out, r"(?m)^  tests +\S+ -m unittest discover")
        self.assertRegex(out, r"(?m)^  claude +2\.1\.0$")
        self.assertEqual(
            (report["workspace"]["in_git"], report["workspace"]["has_commit"], report["workspace"]["journal"]),
            (True, True, "clean"),
        )
        self.assertEqual(report["memory"]["free_mb"], 7812)

    def test_as_json(self):
        code, out, _ = run_cli(["doctor", "--format", "json"], self.project.root)
        document = json.loads(out)
        self.assertEqual((document["schema"], code), ("doneness.doctor/v1", 1 if document["problems"] else 0))

    def test_a_missing_agent_is_not_a_problem(self):
        path = os.environ["PATH"].split(os.pathsep)
        os.environ["PATH"] = os.pathsep.join(
            p for p in path if not any((Path(p) / name).exists() for name in ("claude", "codex"))
        )
        os.environ["PATH"] += os.pathsep + os.path.dirname(sys.executable)
        with (
            mock.patch.object(gitio, "version", lambda: "git version 2"),
            mock.patch.object(proc, "free_memory_kb", lambda: None),
        ):
            report = self.examine()
        self.assertEqual([agent["available"] for agent in report["adapters"]], [False, False])
        self.assertEqual(report["problems"], [])
        self.assertIn("not installed", doctor.as_text(report))

    def test_problems(self):
        with (
            mock.patch.object(proc, "free_memory_kb", lambda: 1024),
            mock.patch.object(proc, "pick_sampler", lambda: "none"),
            mock.patch.object(gitio, "version", lambda: None),
        ):
            self.project.write({"doneness.toml": "[check]\nnonsense = 1\n"})
            code, out, _ = run_cli(["doctor"], self.project.root)
        self.assertEqual(code, 1)
        for text in (
            "4 problems found",
            "git is not on PATH",
            "check.nonsense",
            "neither /proc nor ps",
            "1 MB of memory are free",
        ):
            self.assertIn(text, out)

    def test_what_a_crash_left_behind_is_put_right(self):
        with mock.patch.object(patch, "_restore_entries", lambda *_: []), mock.patch.object(patch, "_discard_journal"):
            with patch.Patch(self.project.root, {"billing/ledger.py": b"stub\n"}):
                pass
        path = self.project.root / util.STATE_DIR / patch.JOURNAL
        path.write_text(path.read_text().replace(f'"pid": {os.getpid()}', '"pid": 0'))
        self.assertIn("restored billing/ledger.py", self.examine()["workspace"]["journal"])
        self.assertEqual(self.project.read("billing/ledger.py"), BILLING["billing/ledger.py"])

    def test_a_damaged_journal(self):
        (util.state_dir(self.project.root) / patch.JOURNAL).write_text("{")
        report = self.examine()
        self.assertEqual(report["workspace"]["journal"], "damaged")
        self.assertRegex(report["problems"][-1], "is damaged")

    def test_a_workspace_in_use(self):
        (util.state_dir(self.project.root) / patch.JOURNAL).write_text("{}")
        with slots.workspace_lock(self.project.root):
            self.assertEqual(self.examine()["workspace"]["journal"], "in use by another doneness process")

    def test_the_report_does_not_say_whose_machine_it_is(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            self.assertNotIn(str(self.tmp), json.dumps(self.examine()))
            self.assertEqual(self.examine()["workspace"]["path"], "~/project")

    def test_outside_git(self):
        plain = self.workspace({"a.py": "x = 1\n"}, name="plain")
        text = doctor.as_text(doctor.examine(plain.root, in_git=False, config_file=None))
        self.assertIn("(not a git work tree)", text)
        self.assertIn("no test command found", text)


if __name__ == "__main__":
    unittest.main()
