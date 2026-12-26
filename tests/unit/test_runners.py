"""Test discovery and the evidence a JS probe needs from its runner."""

import unittest

from doneness import config, proc, runners, testparse
from doneness.gates.execgate import TestRun
from tests.helpers import IsolatedCase

NODE = "node --test --test-reporter=tap --test-isolation=none"


class Discovery(IsolatedCase):
    def test_existing_runners_take_precedence_over_node(self):
        project = self.workspace(
            {
                "pytest.ini": "",
                "tests/test_sum.py": "import unittest",
                "package.json": '{"scripts":{"test":"vitest run"}}',
                "go.mod": "",
                "Cargo.toml": "",
                "Package.swift": "",
                "Makefile": "test:\n",
                "sum.test.mjs": "import test from 'node:test';",
            }
        )
        override = config.build({"check": {"test_cmd": "custom"}})
        self.assertEqual(runners.detect(project.root, override, in_git=False), ("custom", "configured"))
        for path, command, origin in (
            ("pytest.ini", "{user_python} -m pytest -q", "pytest"),
            ("tests/test_sum.py", "{user_python} -m unittest discover -s tests", "unittest"),
            ("package.json", "npm test --silent", "package.json"),
            ("go.mod", "go test ./...", "go.mod"),
            ("Cargo.toml", "cargo test", "Cargo.toml"),
            ("Package.swift", "swift test", "Package.swift"),
            ("Makefile", "make test", "Makefile"),
            ("sum.test.mjs", NODE, "node:test"),
        ):
            with self.subTest(path=path):
                self.assertEqual(
                    runners.detect(project.root, config.build(None), in_git=False), (command, f"detected: {origin}")
                )
                project.remove(path)

    def test_direct_imports_in_test_files(self):
        project = self.workspace({"package.json": '{"scripts":{"test":"echo no test specified"}}'})
        for ext in "js mjs cjs ts mts cts".split():
            path = f"sum.test.{ext}"
            for source in ("import { test } from 'node:test'", 'const test = require("node:test")'):
                with self.subTest(path=path, source=source):
                    project.write({path: source})
                    self.assertEqual(
                        runners.detect(project.root, config.build(None), in_git=False), (NODE, "detected: node:test")
                    )
            project.remove(path)

    def test_no_guess_from_source_files_or_local_tools(self):
        project = self.workspace(
            {
                "sum.js": "import test from 'node:test'",
                "sum.test.ts": "import {test} from 'vitest'",
                "node_modules/.bin/vitest": "",
                "tests/readme.txt": "require('node:test')",
                "package.json": '{"devDependencies":{"jest":"*"}}',
            }
        )
        self.assertEqual(runners.detect(project.root, config.build(None), in_git=False), ("", ""))

    def test_fail_fast_only_for_direct_commands(self):
        for command, suffix in (
            ("{user_python} -m pytest -q", " -x"),
            ("{python} -m unittest discover", " -f"),
            ("vitest run", " --bail=1"),
            ("./node_modules/.bin/jest", " --bail"),
            ("jest --runInBand", " --bail"),
            ("vitest run | tee log", ""),
            ("pytest && jest", ""),
            ("npm test --silent", ""),
            ("npm run jest", ""),
            (NODE, ""),
        ):
            with self.subTest(command=command):
                self.assertEqual(runners.fail_fast_flag(command), suffix)
        self.assertIn("check.test_cmd", runners.missing_hint("pytest", "No module named pytest"))
        self.assertEqual(runners.missing_hint(NODE, "Cannot find module 'lib'"), "")


def report(text, code=0, *, truncated=False, killed=None):
    result = proc.ProcResult(code, None, killed, 50, 0, len(text), 0, truncated, "none")
    return TestRun("runner", result, testparse.parse_output(text), text, "")


PASS = "TAP version 13\nok 1 - sum\n# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n"
FAIL = """TAP version 13
not ok 1 - sum
  ---
  failureType: 'testCodeFailure'
  code: 'ERR_ASSERTION'
  ...
# tests 1
# pass 0
# fail 1
# cancelled 0
"""


class Attribution(unittest.TestCase):
    def test_tap_failure_requires_the_same_test_and_the_expected_cause(self):
        baseline = report(PASS)
        self.assertEqual(runners.attribute(baseline, report(PASS)), "survived")
        self.assertEqual(runners.attribute(baseline, report(FAIL, 1)), "killed")
        thrown = FAIL.replace("code: 'ERR_ASSERTION'", "error: 'probe-14'")
        self.assertEqual(runners.attribute(baseline, report(thrown, 1), marker="probe-14"), "killed")
        self.assertEqual(runners.attribute(baseline, report(thrown, 1), marker="probe-1"), "inconclusive")
        self.assertEqual(runners.attribute(baseline, report(thrown, 1)), "inconclusive")
        self.assertEqual(runners.attribute(baseline, report(FAIL, 1), marker="probe-14"), "inconclusive")

    def test_missing_or_inconsistent_evidence(self):
        for run in (
            report("ok"),
            report("# tests 0"),
            report(PASS + "# skipped 1"),
            report(PASS.replace("sum", "other")),
            report(PASS.replace("# cancelled 0", "")),
            report(FAIL.replace("sum", "other"), 1),
            report(FAIL.replace("testCodeFailure", "hookFailed"), 1),
            report(FAIL, 0),
            report(FAIL, 2),
            report(FAIL, 1, truncated=True),
            report(FAIL, 1, killed=proc.WALL_TIMEOUT),
            report("Tests: 1 passed, 1 total"),
        ):
            with self.subTest(run=run):
                self.assertEqual(runners.attribute(report(PASS), run), "inconclusive")
        self.assertEqual(runners.attribute(report(PASS, truncated=True), report(PASS)), "inconclusive")

    def test_jest_and_vitest_summaries_need_failure_details(self):
        for green, red in (
            ("Tests: 1 passed, 1 total", "Tests: 1 failed, 1 total"),
            (" Tests  1 passed (1)", " Tests  1 failed (1)"),
        ):
            baseline = report(green)
            self.assertEqual(runners.attribute(baseline, report(green)), "survived")
            self.assertEqual(runners.attribute(baseline, report(red, 1)), "inconclusive")
            failure = f"FAIL sum.test.ts\nAssertionError: expected 3\n{red}"
            self.assertEqual(runners.attribute(baseline, report(failure, 1)), "killed")
            for error in ("error TS2322", "Cannot find module 'sum'", "Transform failed", "Test suite failed to run"):
                with self.subTest(green=green, error=error):
                    self.assertEqual(runners.attribute(baseline, report(error + "\n" + failure, 1)), "inconclusive")

    def test_compiler_loader_and_async_errors_override_tap(self):
        for error in (
            "TS1005",
            "SyntaxError",
            "ERR_UNKNOWN_FILE_EXTENSION",
            "ERR_MODULE_NOT_FOUND",
            "Cannot find package",
            "unhandled rejection",
            "asynchronous activity",
        ):
            with self.subTest(error=error):
                self.assertEqual(runners.attribute(report(PASS), report(FAIL + error, 1)), "inconclusive")
                self.assertEqual(runners.attribute(report(PASS), report(PASS + error)), "inconclusive")
