"""X000 to X005: the tests are run for real, in small projects."""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from doneness.gates import execgate
from doneness.testparse import Counts
from tests.helpers import UNITTEST, IsolatedCase

GOOD = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(1 + 1, 2)\n"
PROJECT = {"tests/__init__.py": "", "tests/test_a.py": GOOD}


class ExecCase(IsolatedCase):
    def run_on(self, files, test_cmd=UNITTEST, *, artifacts=None, **settings):
        self.tmp = self.tmp / "next"
        ctx = self.workspace(files).context(everything=True, test_cmd=test_cmd, **settings)
        ctx.artifacts = artifacts
        self.ctx = ctx
        self.result = execgate.run(ctx)
        ctx.results["exec"] = self.result
        return [finding.rule for finding in self.result.findings]


class OutcomeTest(ExecCase):
    def test_tests_that_pass(self):
        self.assertEqual(self.run_on(PROJECT), [])
        self.assertEqual((self.result.status, self.result.test_runs), ("pass", 1))
        self.assertEqual(self.ctx.baseline.counts, Counts("unittest", 1, 1, 0, 0, 0))
        self.assertTrue(execgate.exec_passed(self.ctx))
        evidence = self.result.evidence
        self.assertEqual((evidence["cmd"], evidence["exit_code"]), ("python -m unittest discover -s tests -t .", 0))
        self.assertIn("Ran 1 test", evidence["output_tail"])

    def test_x001_a_failing_test(self):
        self.assertEqual(self.run_on(PROJECT | {"tests/test_a.py": GOOD.replace("2)", "3)")}), ["X001"])
        self.assertEqual(self.result.findings[0].message, "1 of 1 test failed (exit code 1)")
        self.assertFalse(execgate.exec_passed(self.ctx))

    def test_x001_a_command_that_fails_for_another_reason(self):
        for command, message in (
            ("exit 3", "the test command failed (exit code 3)"),
            ("no-such-runner --all", "the test command could not start (exit code 127)"),
            (f"{UNITTEST}; exit 4", "no test failed, but the command did (exit code 4)"),
            (
                "echo 'No module named pytest'; exit 1",
                "pytest is not installed for the project's python; set check.test_cmd",
            ),
            ("kill -9 $$", "the test command failed (killed by signal 9)"),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.run_on(PROJECT, command), ["X001"])
                self.assertEqual(self.result.findings[0].message, message)

    def test_x001_a_masked_failure(self):
        failing = PROJECT | {"tests/test_a.py": GOOD.replace("2)", "3)")}
        self.assertEqual(self.run_on(failing, f"{UNITTEST} || true"), ["X001"])
        finding = self.result.findings[0]
        self.assertEqual(finding.message, "1 test failed, but the command exited 0")
        self.assertTrue(finding.evidence["exit_code_masked"])

    def test_x001_a_run_that_is_stopped(self):
        self.assertEqual(self.run_on(PROJECT, "exec sleep 30", timeout_s=0.3), ["X001"])
        self.assertEqual(self.result.findings[0].evidence["killed"], "wall_timeout")
        self.assertIn("stopped: still running after 0.3 s", self.result.findings[0].message)

    def test_x002_nothing_ran_whatever_the_exit_code(self):
        for ending in ("", "; exit 0", "; exit 5"):
            with self.subTest(ending=ending):
                self.assertEqual(self.run_on({"tests/__init__.py": ""}, UNITTEST + ending), ["X002"])
                self.assertFalse(execgate.exec_passed(self.ctx))

    def test_x003_a_script_that_prints_no_count(self):
        self.assertEqual(self.run_on({"run.sh": "echo fine\n"}, "sh run.sh"), ["X003"])
        self.assertEqual((self.result.findings[0].severity, self.result.status), ("info", "pass"))
        self.assertTrue(execgate.exec_passed(self.ctx))

    def test_x004_everything_is_skipped(self):
        skipped = GOOD.replace("    def test_a", "    @unittest.skip('x')\n    def test_a")
        self.assertEqual(self.run_on(PROJECT | {"tests/test_a.py": skipped}), ["X004"])
        self.assertFalse(execgate.exec_passed(self.ctx))

    def test_x000_no_command(self):
        self.assertEqual(self.run_on({"a.py": ""}, ""), ["X000"])
        self.assertEqual((self.result.status, self.result.test_runs, self.ctx.baseline), ("gap", 0, None))
        self.assertFalse(execgate.exec_passed(self.ctx))


class AcceptanceCommandTest(ExecCase):
    def test_x005(self):
        self.assertEqual(self.run_on(PROJECT, also=["echo linted", "echo bad >&2; exit 2"]), ["X005"])
        finding = self.result.findings[0]
        self.assertEqual(finding.message, "`echo bad >&2; exit 2` failed: exit code 2")
        self.assertIn("bad", finding.evidence["output_tail"])
        self.assertEqual([record["exit_code"] for record in self.result.evidence["also"]], [0, 2])
        self.assertEqual(self.result.test_runs, 1)  # these are no tests, and are never probed
        self.assertFalse(execgate.exec_passed(self.ctx))

    def test_all_fine(self):
        self.assertEqual(self.run_on(PROJECT, also=["true"]), [])
        self.assertTrue(execgate.exec_passed(self.ctx))


class EnvironmentTest(ExecCase):
    SHOW = f"{sys.executable} -c 'import json, os; print(json.dumps(dict(os.environ)))'"

    def assert_settings(self, seen):
        problems = []
        for name in ("MY_SETTING", "PYTHONDONTWRITEBYTECODE"):
            if name not in seen:
                problems.append(f"{name} (missing)")
            elif seen[name] != "1":
                problems.append(f"{name} (wrong)")
        if problems:
            self.fail(", ".join(problems))

    def test_setting_failures_report_only_mismatched_names(self):
        secret = "dummy-secret"
        for seen, expected in (
            ({"MY_SETTING": secret, "PYTHONDONTWRITEBYTECODE": "1"}, "MY_SETTING (wrong)"),
            ({"MY_SETTING": "1", "PYTHONDONTWRITEBYTECODE": secret}, "PYTHONDONTWRITEBYTECODE (wrong)"),
            (
                {"MY_SETTING": secret, "PYTHONDONTWRITEBYTECODE": secret},
                "MY_SETTING (wrong), PYTHONDONTWRITEBYTECODE (wrong)",
            ),
            ({"MY_SETTING": "1"}, "PYTHONDONTWRITEBYTECODE (missing)"),
            ({"PYTHONDONTWRITEBYTECODE": secret}, "MY_SETTING (missing), PYTHONDONTWRITEBYTECODE (wrong)"),
        ):
            with self.subTest(expected=expected):
                with self.assertRaises(AssertionError) as failure:
                    self.assert_settings(seen)
                message = str(failure.exception)
                self.assertNotIn(secret, message)
                self.assertEqual(message, expected)

    def test_what_the_tests_see(self):
        with mock.patch.dict(os.environ, {"MY_SETTING": "1", "DONENESS_RUN_ID": "run_x"}):
            inherited = dict(os.environ)  # before the run: what doneness adds is not inherited
            self.run_on({"a.py": ""}, self.SHOW)
        seen = json.loads(self.ctx.baseline.text)
        self.assert_settings(seen)
        self.assertIn("PYTHONPYCACHEPREFIX", seen.keys())
        # An inherited value may name the project, as GITHUB_REPOSITORY does in CI. What doneness sets may not.
        # Only the names of variables are compared, so that a failure does not print the values, which may be secret.
        temp = tempfile.gettempdir().lower()
        telling = {name for name in seen if "doneness" in name.lower()}
        telling |= {
            name
            for name, value in seen.items()
            if value != inherited.get(name) and "doneness" in value.lower().replace(temp, "")
        }
        self.assertEqual(telling, set())

    def test_every_run_has_a_bytecode_cache_of_its_own(self):
        prefixes = set()
        for _ in range(2):
            self.run_on({"a.py": ""}, "echo $PYTHONPYCACHEPREFIX")
            prefixes.add(self.ctx.baseline.text)
        self.assertEqual(len(prefixes), 2)
        self.assertFalse(any(os.path.exists(prefix.strip()) for prefix in prefixes))

    def test_raw_output_is_kept_on_request(self):
        folder = self.tmp / "artifacts"
        folder.mkdir()
        self.run_on({"a.py": ""}, "echo out; echo err >&2", artifacts=folder)
        self.assertEqual((folder / "exec.stdout.log").read_text(), "out\n")
        self.assertEqual((folder / "exec.stderr.log").read_text(), "err\n")

    def test_a_junit_report_beats_the_output(self):
        write = 'echo \'<testsuite tests="7" skipped="2"/>\' > report.xml; echo 3 passed in 0.1s'
        self.run_on({"a.py": ""}, write, junit_xml="report.xml")
        self.assertEqual(self.ctx.baseline.counts, Counts("junit", 7, 5, 0, 0, 2))

    def test_an_old_junit_report_is_ignored(self):
        old = {"report.xml": '<testsuite tests="7"/>'}
        self.run_on(old, "echo 3 passed in 0.1s", junit_xml="report.xml")
        self.assertEqual(self.ctx.baseline.counts, Counts("pytest", 3, 3, 0, 0, 0))

    def test_the_time_a_probe_gets(self):
        cfg = self.workspace({}).context(everything=True, timeout_s=100).cfg
        self.assertEqual([execgate.probe_timeout(cfg, ms) for ms in (0, 1000, 5000, 60000)], [15, 15, 30, 100])


if __name__ == "__main__":
    unittest.main()
