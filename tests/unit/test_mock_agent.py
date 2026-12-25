"""The scripted agent. What it does must be real, or the demo and the tests of the guardrails would prove nothing."""

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from doneness import prompts
from doneness.adapters import mock
from doneness.adapters.base import AUTHOR, REVIEWER, AgentRequest
from doneness.adapters.mock import MockAdapter, Scenario
from doneness.errors import UsageError
from tests.helpers import IsolatedCase, tool_env

FILES = "-- base/a.txt --\nold\n-- one/a.txt --\nnew\n-- one/sub/b.txt --\nadded\n"


class MockCase(IsolatedCase):
    def scenario(self, *author, reviewer=(), files=FILES, **extra):
        data = {
            "schema": mock.SCHEMA, "name": "test", "task": "Do it.",
            "agents": {"a": {"family": "mock-a", "author": list(author), "reviewer": list(reviewer)}},
        } | extra  # fmt: skip
        path = self.tmp / "test.txtar"
        path.write_text(f"-- scenario.json --\n{json.dumps(data)}\n{files}", encoding="utf-8")
        return Scenario.load(path)

    def setUp(self):
        super().setUp()
        self.project = self.workspace({"a.txt": "old\n"})
        self.step = self.tmp / "run" / "steps" / "01-author"
        self.step.mkdir(parents=True)

    def command(self, scenario, role=AUTHOR):
        request = AgentRequest(role, "the prompt", self.project.root, 1, self.step)
        invocation = MockAdapter("mock:a", scenario, "a").build(request)
        return invocation, tool_env(**invocation.env_extra)

    def play(self, scenario, role=AUTHOR):
        """Let the agent act once. Returns the exit code and what it printed."""
        invocation, env = self.command(scenario, role)
        done = subprocess.run(
            invocation.argv,
            cwd=invocation.cwd,
            env=env,
            input=invocation.stdin,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(done.stderr, b"")
        return done.returncode, done.stdout.decode()

    def started(self, scenario):
        """Start an agent that is not going to finish. It is killed at the end of the test."""
        invocation, env = self.command(scenario)
        process = subprocess.Popen(invocation.argv, cwd=invocation.cwd, env=env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, start_new_session=True)  # fmt: skip
        self.addCleanup(process.wait)
        self.addCleanup(process.stdout.close)
        self.addCleanup(lambda: os.killpg(process.pid, 9))
        process.stdin.close()
        return process


class ActionTest(MockCase):
    def test_apply_delete_and_say(self):
        scenario = self.scenario(
            {"apply": "one", "say": "DONE: x"}, {"delete": ["a.txt", "not-there"], "say": "DONE: y"}
        )
        self.assertEqual(self.play(scenario), (0, "DONE: x\n"))
        self.assertEqual((self.project.read("a.txt"), self.project.read("sub/b.txt")), ("new\n", "added\n"))
        self.assertEqual(self.play(scenario), (0, "DONE: y\n"))
        self.assertFalse((self.project.root / "a.txt").exists())

    def test_each_role_has_its_own_counter_and_the_last_action_repeats(self):
        scenario = self.scenario({"say": "1"}, {"say": "2"}, reviewer=[{"say": "r1"}, {"say": "r2"}])
        said = [self.play(scenario, role)[1].strip() for role in (AUTHOR, REVIEWER, AUTHOR, AUTHOR, REVIEWER, REVIEWER)]
        self.assertEqual(said, ["1", "r1", "2", "2", "r2", "r2"])

    def test_an_agent_without_actions(self):
        self.assertEqual(self.play(self.scenario()), (0, ""))

    def test_exit(self):
        self.assertEqual(self.play(self.scenario({"exit": 3, "say": "sorry"})), (3, "sorry\n"))

    def test_sleep(self):
        started = time.monotonic()
        self.play(self.scenario({"sleep_s": 0.3}))
        self.assertGreater(time.monotonic() - started, 0.3)

    def test_review_and_garbage(self):
        verdict = {"verdict": "reject", "blockers": [{"id": "x", "summary": "Bad."}], "resolved": []}
        scenario = self.scenario(reviewer=[{"review": verdict}, {"garbage": True}])
        self.assertEqual(prompts.parse_review(self.play(scenario, REVIEWER)[1]).blockers[0].id, "x")
        self.assertIsNone(prompts.parse_review(self.play(scenario, REVIEWER)[1]))

    def test_spam(self):
        self.assertEqual(len(self.play(self.scenario({"spam_mb": 2}))[1]), 2 * 1024 * 1024)

    def test_hang_prints_one_line_and_stays(self):
        process = self.started(self.scenario({"hang": True}))
        self.assertEqual(process.stdout.readline().decode(), "working…\n")
        time.sleep(0.2)
        self.assertIsNone(process.poll())

    def test_ignore_sigterm(self):
        process = self.started(self.scenario({"hang": True, "ignore_sigterm": True}))
        process.stdout.readline()
        process.terminate()
        time.sleep(0.3)
        self.assertIsNone(process.poll())

    def test_children_outlive_it(self):
        process = self.started(self.scenario({"children": 2, "say": "bye"}))
        self.assertEqual(process.wait(20), 0)
        os.killpg(process.pid, 0)  # raises if nobody is left in the group

    @unittest.skipUnless(sys.platform == "linux", "reads /proc")
    def test_hog_and_spin(self):
        def figures(process):
            fields = Path(f"/proc/{process.pid}/stat").read_text().rpartition(")")[2].split()
            return int(fields[21]) * os.sysconf("SC_PAGE_SIZE") >> 20, int(fields[11])

        def wait_until(condition):
            deadline = time.monotonic() + 15
            while not condition():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)

        hog = self.started(self.scenario({"hog_mb": 120}))
        wait_until(lambda: figures(hog)[0] > 110)
        spin = self.started(self.scenario({"spin": True}))
        wait_until(lambda: figures(spin)[1] > 30)  # CPU ticks


class ScenarioTest(MockCase):
    def test_settings_become_a_config_overlay(self):
        scenario = self.scenario(test_cmd="make test", defaults={"author": "mock:a", "reviewer": "mock:b"},
                                 config={"run": {"max_rounds": 2}, "check": {"strict": True}})  # fmt: skip
        self.assertEqual(scenario.overlay(), {
            "run": {"max_rounds": 2, "author": "mock:a", "reviewer": "mock:b"},
            "check": {"strict": True, "test_cmd": "make test"},
        })  # fmt: skip
        self.assertEqual(self.scenario().overlay(), {})

    def test_an_unknown_agent(self):
        with self.assertRaisesRegex(UsageError, r"has no agent 'z' \(it has mock:a\)"):
            MockAdapter("mock:z", self.scenario(), "z")

    def test_files_that_are_no_scenario(self):
        path = self.tmp / "bad.txtar"
        table = (
            ("", "first member"),
            ("-- a.txt --\nx\n", "first member"),
            ("-- scenario.json --\n{\n", "not a valid"),
            ("-- scenario.json --\n{}\n", "not a valid"),
            ('-- scenario.json --\n{"schema": "x"}\n', "unknown schema"),
        )
        for content, message in table:
            path.write_text(content)
            with self.subTest(content=content), self.assertRaisesRegex(UsageError, message):
                Scenario.load(path)
        with self.assertRaisesRegex(UsageError, "cannot read"):
            Scenario.load(self.tmp / "missing.txtar")


if __name__ == "__main__":
    unittest.main()
