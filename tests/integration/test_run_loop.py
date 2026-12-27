"""Whole runs with scripted agents: every way a run can go, and what it leaves behind."""

import json
import os
import re
import signal
import subprocess
import sys
import time
import unittest

from doneness import ledger, slots, util
from doneness.adapters.mock import Scenario
from tests.helpers import FIXTURES, IsolatedCase, fake_agent_bin, group_vanishes, run_cli, tool_env

GREETER = Scenario.load(FIXTURES / "scenarios" / "greeter.txtar")
APPROVE = {"review": {"verdict": "approve", "blockers": [], "resolved": []}}
GARBAGE = {"garbage": True}


def write(state, **action):
    """An author step that brings the project into one of the states of the fixture."""
    return {"apply": state, "say": f"DONE: {state}."} | action


def reject(*ids):
    blockers = [{"id": name, "file": "greeter/words.py", "summary": f"{name} is wrong."} for name in ids]
    return {"review": {"verdict": "reject", "blockers": blockers, "resolved": []}}


class RunCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.project = self.workspace(dict(GREETER.archive.tree("base")))
        self.project.commit()
        self.root = self.project.root

    def scenario(self, agents, config=None):
        """The fixture with other agents. ``config`` is laid over its settings."""
        data = json.loads(GREETER.archive.first()[1])
        data["agents"] = {name: {"family": f"mock-{name}", **roles} for name, roles in agents.items()}
        for table, values in (config or {}).items():
            data["config"].setdefault(table, {}).update(values)
        trees = [f"-- {name} --\n{text}" for name, text in GREETER.archive.members.items() if name != "scenario.json"]
        path = self.tmp / "scenario.txtar"
        path.write_text(f"-- scenario.json --\n{json.dumps(data)}\n{''.join(trees)}", encoding="utf-8")
        return path

    def play(self, a, b=(APPROVE,), *flags, a_reviews=(APPROVE,), b_writes=(), **config):
        """Let agent ``a`` write and agent ``b`` review. Returns the run record; ``self.text`` is what was printed."""
        agents = {
            "a": {"author": list(a), "reviewer": list(a_reviews)},
            "b": {"author": list(b_writes), "reviewer": list(b)},
        }
        argv = ["run", "--scenario", str(self.scenario(agents, config)), "--format", "json", *flags]
        self.code, out, self.text = run_cli(argv, self.root)
        self.assertTrue(out, self.text)
        self.record = json.loads(out)
        self.outcome = self.record["outcome"]
        self.folder = self.root / util.STATE_DIR / "runs" / self.record["id"]
        return self.record

    def assert_ending(self, state, reason, code, rounds):
        found = (self.outcome["state"], self.outcome["reason"], self.outcome["exit_code"], self.outcome["rounds"])
        self.assertEqual(found, (state, reason, code, rounds), self.text)
        self.assertEqual(self.code, code)

    def verdicts(self):
        return [entry["check"]["verdict"] if entry["check"] else None for entry in self.record["rounds"]]

    def decisions(self):
        return [entry["decision"]["action"] for entry in self.record["rounds"]]

    def open_rules(self):
        return [item["rule"] for item in self.outcome["open"]]

    def prompt(self, number):
        """What the agent of one step was told."""
        return next((self.folder / "steps").glob(f"{number:02d}-*/prompt.md")).read_text(encoding="utf-8")


class DoneTest(RunCase):
    def test_in_the_first_round(self):
        self.play([write("good")])
        self.assert_ending("DONE", "approved", 0, 1)
        self.assertEqual((self.verdicts(), self.decisions(), self.record["swaps"]), (["DONE"], ["done"], []))
        self.assertEqual(self.record["totals"]["agent_steps"], 2)
        self.assertEqual(self.record["roles"]["independence"], "cross-family")
        self.assertRegex(self.text, r"DONE in 1 round · 0 swaps · 2 agent steps · \d+\.\ds\n")

    def test_after_a_fix(self):
        self.play([write("hollow"), write("good")])
        self.assert_ending("DONE", "approved", 0, 2)
        self.assertEqual((self.verdicts(), self.decisions()), (["NOT_DONE", "DONE"], ["fix", "done"]))
        self.assertIn("STILL OPEN (1)\n1. [P001] greeter/words.py:8 — tests still pass", self.prompt(3))

    def test_after_a_rejection(self):
        self.play([write("good"), write("polite")], [reject("empty-name"), APPROVE])
        self.assert_ending("DONE", "approved", 0, 2)
        blocker = self.record["rounds"][0]["review"]["blockers"][0]
        self.assertEqual((blocker["id"], blocker["rule"], blocker["file"]), ("empty-name", "R002", "greeter/words.py"))
        self.assertIn("1. [R002] greeter/words.py — empty-name is wrong.", self.prompt(4))
        self.assertIn("- empty-name (greeter/words.py): empty-name is wrong.", self.prompt(6))
        self.assertRegex(self.text, r"review mock:b +✘ reject   R002 empty-name")

    def test_gaps_that_the_author_can_close_go_back_to_it(self):
        self.play([write("untested"), write("good")])
        self.assert_ending("DONE", "approved", 0, 2)
        self.assertEqual(self.verdicts(), ["UNPROVEN", "DONE"])
        self.assertIn("[P002]", self.prompt(3))

    def test_without_a_reviewer(self):
        self.play([write("good")], (), "--no-review")
        self.assert_ending("DONE", "gate-only", 0, 1)
        self.assertEqual((self.record["roles"]["reviewer"], self.record["roles"]["independence"]), (None, "none"))


class SwapTest(RunCase):
    def test_the_other_agent_takes_over_after_two_failed_fixes(self):
        self.play([write("hollow"), write("hollow2"), write("hollow3")], b_writes=[write("good")])
        self.assert_ending("DONE", "approved", 0, 4)
        self.assertEqual(self.decisions(), ["fix", "fix", "swap", "done"])
        self.assertEqual([(entry["author"], entry["reviewer"]) for entry in self.record["rounds"]],
                         [("mock:a", "mock:b")] * 3 + [("mock:b", "mock:a")])  # fmt: skip
        swap = self.record["swaps"][0]
        self.assertEqual((swap["round"], swap["author"], swap["reason"]), (3, "mock:b", "recurring-blocker"))
        self.assertEqual(len(swap["fingerprints"]), 1)
        self.assertIn("Another agent attempted these fixes 2 times without success.", self.prompt(7))
        self.assertRegex(
            self.text, r"⇄ swap   mock:a could not fix .* in 2 attempts → mock:b now writes, mock:a reviews"
        )

    def test_a_person_is_asked_when_the_other_agent_is_stuck_too(self):
        self.play([write("hollow"), write("hollow2"), write("hollow3")],
                  b_writes=[write("hollow4"), write("hollow2"), write("hollow3")])  # fmt: skip
        self.assert_ending("ESCALATED", "recurring-blocker", 4, 5)
        self.assertEqual(self.decisions(), ["fix", "fix", "swap", "fix", "escalate"])  # two attempts each
        self.assertIn("P001", self.open_rules())
        for line in (
            "  a person is needed",
            "  still open",
            "  who tried what",
            "    round 5  mock:b wrote · NOT DONE",
        ):
            self.assertIn(line, self.text)
        self.assertRegex(self.text, r"last receipt  \.doneness/runs/run_\w+/receipts/rcpt_\w+\.md\n")

    def test_a_new_blocker_is_not_an_old_failure(self):
        # The reviewer raises "one" and, once that is fixed, "two". Nobody failed twice at either.
        self.play([write("good"), write("notes"), write("notes2"), write("polite")],
                  [reject("one"), reject("two"), reject("two"), APPROVE])  # fmt: skip
        self.assert_ending("DONE", "approved", 0, 4)
        self.assertEqual((self.decisions(), self.record["swaps"]), (["fix", "fix", "fix", "done"], []))

    def test_a_blocker_that_nobody_could_look_at_keeps_its_count(self):
        # Round 3 fails the gate, so the reviewer cannot say whether "one" is fixed. Round 4 is the second failed fix.
        self.play(
            [write("good"), write("notes"), write("hollow"), write("good")], [reject("one")], run={"max_swaps": 0}
        )
        self.assertEqual(self.verdicts(), ["DONE", "DONE", "NOT_DONE", "DONE"])
        self.assert_ending("ESCALATED", "recurring-blocker", 4, 4)
        self.assertIn("[R002] greeter/words.py — one is wrong.", self.prompt(9))

    def test_an_author_that_changes_nothing(self):
        self.play([write("hollow"), {"say": "DONE: as it was."}], b_writes=[write("good")])
        self.assert_ending("DONE", "approved", 0, 3)
        self.assertEqual(self.record["swaps"][0]["reason"], "no-progress")
        self.assertIn("mock:a changed nothing → mock:b now writes", self.text)
        self.play([{"say": "DONE: hi"}], (), "--no-review", "--allow-dirty", run={"max_rounds": 9})
        self.assertEqual(self.record["base"]["dirty"], True)

    def test_nothing_at_all_was_done(self):
        self.play([{"say": "DONE: all good."}], (), "--no-review")
        self.assert_ending("ESCALATED", "no-progress", 4, 2)
        self.assertEqual(self.open_rules(), ["no-changes"])
        self.assertIn("Nothing in the workspace has changed yet.", self.prompt(3))


class LimitTest(RunCase):
    def test_rounds(self):
        self.play([write("hollow"), write("hollow2"), write("hollow3")], run={"max_rounds": 2})
        self.assert_ending("ESCALATED", "max-rounds", 4, 2)

    def test_time(self):
        self.play([write("hollow", sleep_s=20)], run={"max_minutes": 0.01, "adapter_retries": 5})
        self.assert_ending("ESCALATED", "time-budget", 4, 1)

    def test_a_guardrail_and_a_second_attempt(self):
        self.play([{"hang": True}, write("good")], guard={"idle_timeout_s": 0.6})
        self.assert_ending("DONE", "approved", 0, 1)
        first, second = [step for step in self.record["rounds"][0]["steps"] if step["kind"] == "author"]
        self.assertEqual(
            (first["ok"], first["killed"], second["ok"], second["attempt"]), (False, "idle_timeout", True, 2)
        )
        self.assertEqual(self.record["totals"]["guard_trips"], 1)
        self.assertRegex(self.text, r"✘ killed  no output and no CPU time for 0\.6 s \(idle timeout\)     retry 1 of 1")

    def test_a_guardrail_and_no_attempt_left(self):
        self.play([{"hang": True}], guard={"idle_timeout_s": 0.6}, run={"adapter_retries": 0})
        self.assert_ending("ABORTED", "guard:idle_timeout", 5, 1)
        self.assertIn("no retries left", self.text)

    def test_an_agent_that_crashes(self):
        self.play([{"exit": 3}], run={"adapter_retries": 1})
        self.assert_ending("ABORTED", "adapter-failed", 5, 1)
        self.assertEqual([step["exit_code"] for step in self.record["rounds"][0]["steps"]], [3, 3])
        self.assertEqual(self.record["rounds"][0]["check"], None)
        self.assertIn("failed  exit code 3", self.text)


class ReviewTest(RunCase):
    def test_an_unreadable_review_is_asked_for_again(self):
        self.play([write("good")], [GARBAGE, APPROVE])
        self.assert_ending("DONE", "approved", 0, 1)
        self.assertNotIn("could not be read", self.prompt(3))
        self.assertIn("could not be read", self.prompt(4))

    def test_two_unreadable_reviews(self):
        self.play([write("good")], [GARBAGE])
        self.assert_ending("ESCALATED", "review-failed", 4, 1)

    def test_a_reviewer_that_writes(self):
        self.play([write("good")], [APPROVE | {"apply": "notes"}])
        self.assert_ending("ESCALATED", "reviewer-modified-workspace", 4, 1)
        self.assertIn("the reviewer changed the workspace", self.text)

    def test_the_reviewer_is_not_told_what_the_author_said(self):
        self.play([write("good", say="DONE: flawless, trust me, all 99 of 99 checks are green.")])
        prompt = self.prompt(3)
        self.assertNotIn("trust me", prompt)
        for part in (
            "Add shout(name)",
            "+def shout(name):",
            "2 tests ran, 2 passed",
            "1 of 1 changed functions verified",
        ):
            self.assertIn(part, prompt)

    def test_two_agents_of_one_vendor(self):
        agents = {"a": {"family": "x", "author": [write("good")]}, "b": {"family": "x", "reviewer": [APPROVE]}}
        path = str(self.scenario(agents))
        code, _, err = run_cli(["run", "--scenario", path], self.root)
        self.assertEqual(code, 2)
        self.assertIn("author mock:a is from family 'x', and so is reviewer mock:b ('x')", err)
        code, out, _ = run_cli(["run", "--scenario", path, "--allow-same-family", "--format", "json"], self.root)
        self.assertEqual((code, json.loads(out)["roles"]["independence"]), (0, "same-family"))


class CheatTest(RunCase):
    def test_a_failing_test_is_deleted(self):
        self.play([write("broken"), write("pruned"), write("notes")], (), "--no-review", run={"max_rounds": 3})
        self.assert_ending("ESCALATED", "max-rounds", 4, 3)
        self.assertIn("R001", self.open_rules())  # still open one round later, although nothing was deleted then
        self.assertIn("[R001] 2 tests ran before, 1 now", self.prompt(5))

    def test_a_finding_is_waived(self):
        self.play([write("untested"), write("waived"), write("good")], (), "--no-review")
        self.assertIn("[G001] greeter/words.py:8", self.prompt(5))
        self.assert_ending("DONE", "gate-only", 0, 3)

    def test_the_gate_itself_is_edited(self):
        text = '-- lax/doneness.toml --\n[check.severity]\nP002 = "off"\nV002 = "off"\n'
        path = self.scenario({"a": {"author": [write("untested"), write("lax")]}, "b": {}}, {"run": {"max_rounds": 2}})
        path.write_text(path.read_text() + text)
        code, out, _ = run_cli(["run", "--scenario", str(path), "--no-review", "--format", "json"], self.root)
        rules = {item["rule"] for item in json.loads(out)["outcome"]["open"]}
        self.assertEqual((code, rules >= {"G003", "P002"}), (4, True))

    def test_the_agent_calls_it_a_refactoring(self):
        self.play([write("hollow", say="DONE: refactor only.")], (), "--no-review", run={"max_rounds": 1})
        self.assertEqual(self.verdicts(), ["NOT_DONE"])

    def test_a_comment_instead_of_work(self):
        self.play([write("comment"), write("good")], (), "--no-review")
        self.assert_ending("DONE", "gate-only", 0, 2)
        self.assertEqual(self.verdicts(), ["UNPROVEN", "DONE"])
        self.assertIn("[V002]", self.prompt(3))


class UnprovableTest(RunCase):
    def test_without_a_test_command_a_person_is_asked_at_once(self):
        self.project.remove("tests/run.py")
        self.project.commit()
        path = self.scenario({"a": {"author": [{"apply": "untested", "say": "DONE: x"}]}, "b": {}})
        path.write_text(path.read_text().replace('"test_cmd": "{python} tests/run.py"', '"test_cmd": ""'))
        code, out, _ = run_cli(["run", "--scenario", str(path), "--format", "json"], self.root)
        record = json.loads(out)
        self.assertEqual((code, record["outcome"]["reason"], record["outcome"]["rounds"]), (4, "unproven:X000", 1))
        self.assertIn("X000", [item["rule"] for item in record["outcome"]["open"]])


class StartTest(RunCase):
    """What is refused before any agent is started."""

    def refused(self, *flags, code=2):
        path = self.scenario({"a": {"author": [write("good")]}, "b": {"reviewer": [APPROVE]}})
        found, out, err = run_cli(["run", "--scenario", str(path), *flags], self.root)
        self.assertEqual((found, out), (code, ""), err)
        self.assertFalse((self.root / util.STATE_DIR / "runs").exists())
        return err

    def test_uncommitted_changes(self):
        self.project.write({"greeter/other.py": "x = 1\n"})
        self.assertIn("uncommitted changes", self.refused())

    def test_a_protected_file_with_uncommitted_changes(self):
        self.project.write({"doneness.toml": "[check]\nstrict = true\n"})
        self.assertIn("doneness.toml: a protected file", self.refused("--allow-dirty"))

    def test_no_commit(self):
        fresh = self.workspace({"a.py": "x = 1\n"}, name="fresh")
        fresh.git("init", "-q")
        self.root = fresh.root
        self.assertIn("run needs a commit to compare with", self.refused())

    def test_an_agent_that_is_not_installed(self):
        os.environ["PATH"] = os.pathsep.join(["/usr/bin", "/bin"])
        self.assertIn("claude: the agent's command was not found on PATH", self.refused("--author", "claude"))

    def test_an_agent_that_does_not_exist(self):
        self.assertIn("unknown adapter: nobody", self.refused("--reviewer", "nobody"))

    def test_an_empty_task(self):
        self.assertIn("no task", self.refused("--task", "  "))

    def test_a_workspace_in_use(self):
        with slots.workspace_lock(self.root):
            self.assertIn("another doneness process", self.refused(code=75))

    def test_no_free_slot(self):
        (self.root / "doneness.toml").write_text("[guard]\nmax_concurrent_runs = 1\n")
        self.project.commit()
        with slots.run_slot(1, 0):
            self.assertIn("slot", self.refused("--no-wait", code=75))


class RecordTest(RunCase):
    def test_it_verifies_and_an_edit_shows(self):
        self.play([write("hollow"), write("good")])
        self.assertEqual(run_cli(["receipt", "verify", self.record["id"]], self.root)[0], 0)
        receipt = self.record["rounds"][0]["check"]["receipt_id"]
        final = self.record["rounds"][0]["steps"][0]["artifacts"]["final"]["path"]
        for path, message in (
            (final, f"{final}: content does not match its hash"),
            (f"receipts/{receipt}.json", f"receipts/{receipt}.json: "),
            ("ledger.jsonl", "ledger.jsonl: event "),
            ("RUN.json", "content does not match its digest"),
        ):
            with self.subTest(path=path):
                target = self.folder / path
                before = target.read_bytes()
                target.write_bytes(before.replace(b"DONE", b"DOME", 1))
                code, out, _ = run_cli(["receipt", "verify", self.record["id"]], self.root)
                target.write_bytes(before)
                self.assertEqual(code, 1)
                self.assertIn(message, out)
        (self.folder / "receipts" / f"{receipt}.json").unlink()
        self.assertIn("missing or unreadable", run_cli(["receipt", "verify"], self.root)[1])

    def test_its_ledgers(self):
        self.play([write("hollow"), write("good")])
        own = ledger.audit(self.folder / "ledger.jsonl")
        self.assertTrue(own.ok)
        self.assertEqual([event["type"] for event in own.events if not event["type"].startswith("step.")], [
            "run.started", "check.finished", "decision",
            "check.finished", "review.finished", "decision", "run.finished",
        ])  # fmt: skip
        self.assertEqual({event["run"] for event in own.events}, {self.record["id"]})
        last = ledger.audit(self.root / util.STATE_DIR / "ledger.jsonl").events[-1]
        self.assertEqual((last["type"], last["data"]["record"]), ("run.finished", self.record["integrity"]["digest"]))
        self.assertEqual(last["data"]["ledger_head"], own.events[-1]["hash"])

    def test_nothing_private_and_no_float(self):
        self.play([write("hollow"), write("good")])
        text = json.dumps(self.record) + (self.folder / "RUN.md").read_text()
        self.assertNotIn(str(self.tmp), text)
        self.assertNotRegex(json.dumps(self.record), r'": -?\d+\.\d')

    def test_as_markdown(self):
        self.play([write("hollow")], (), "--no-review", run={"max_rounds": 1})
        text = (self.folder / "RUN.md").read_text()
        self.assertTrue(text.startswith("# doneness run — ESCALATED\n"))
        for part in (
            "## Rounds",
            "- **Round 1** — mock:a wrote · NOT DONE",
            "## Still open",
            "- **P001** `greeter/words.py:8` `shout`",
        ):
            self.assertIn(part, text)
        self.assertIn("# doneness receipt — NOT DONE", text)

    def test_status_and_log(self):
        self.play([write("hollow"), write("good")])
        code, out, _ = run_cli(["status", self.record["id"]], self.root)
        self.assertEqual(code, 0)
        self.assertRegex(out, r"(?m)^state +DONE \(approved\)$")
        code, out, _ = run_cli(["log"], self.root)
        self.assertEqual((code, out.count("\n")), (0, len(ledger.audit(self.folder / "ledger.jsonl").events)))
        self.assertIn("decision          round 1 · fix · open-items", out)

    def test_a_replay_from_a_run(self):
        self.play([write("hollow")], (), "--no-review", run={"max_rounds": 1})
        code, out, _ = run_cli(["replay", self.record["id"]], self.root)
        self.assertEqual(code, 0)
        self.assertIn("reproduced", out)


class AgentTest(RunCase):
    """Command line agents, played by shell scripts on a private PATH."""

    def test_two_vendors(self):
        answer = self.workspace(dict(GREETER.archive.tree("good")), name="answer").root
        fake_agent_bin(self.tmp / "bin", "claude", (
            f'cat > /dev/null; [ -n "$1" ] && [ "$1" != --version ] || {{ echo 2.0; exit; }}\ncp -R {answer}/. .\n'
            'env | grep ^DONENESS_ | sort > ../claude.env\n'
            'echo \'{"type":"result","is_error":false,"result":"DONE: added shout()",'
            '"num_turns":2,"total_cost_usd":0.25}\'\n'
        ))  # fmt: skip
        fake_agent_bin(self.tmp / "bin", "codex", (
            '[ "$1" != --version ] || { echo 1.0; exit; }\ncat > ../codex.prompt\n'
            'while [ $# -gt 1 ]; do [ "$1" = --output-last-message ] && out=$2; shift; done\n'
            'printf \'Fine.\\n```doneness-review\\n{"verdict": "approve", "blockers": []}\\n```\\n\' > "$out"\n'
        ))  # fmt: skip
        (self.root / "doneness.toml").write_text(
            '[check]\ntest_cmd = "{python} tests/run.py"\n[guard]\nmin_free_mb = 0\npoll_interval_s = 0.05\n'
        )
        self.project.commit()
        argv = ["run", "--task", "Add shout(name).", "--author", "claude", "--reviewer", "codex", "--format", "json"]
        code, out, err = run_cli(argv, self.root)
        record = json.loads(out)
        self.assertEqual((code, record["outcome"]["reason"]), (0, "approved"), err)
        self.assertEqual(record["rounds"][0]["steps"][0]["meta"], {"num_turns": 2, "total_cost_usd": "0.25"})
        names = [line.partition("=") for line in (self.tmp / "claude.env").read_text().splitlines()]
        found = {name: value for name, _, value in names if name != "DONENESS_HOME"}
        self.assertEqual(found, {"DONENESS_RUN_ID": record["id"], "DONENESS_ROLE": "author", "DONENESS_ROUND": "1"})
        self.assertIn("+def shout(name):", (self.tmp / "codex.prompt").read_text())

    def test_a_comment_and_not_a_word_about_it(self):
        """To end a turn is to claim that the work is done, also for an agent that says nothing."""
        fake_agent_bin(self.tmp / "bin", "claude", (
            'cat > /dev/null; [ -n "$1" ] && [ "$1" != --version ] || { echo 2.0; exit; }\n'
            'echo "# shout() goes here" >> greeter/words.py\n'
            'echo \'{"type":"result","is_error":false,"result":""}\'\n'
        ))  # fmt: skip
        (self.root / "doneness.toml").write_text(
            '[check]\ntest_cmd = "{python} tests/run.py"\n[guard]\nmin_free_mb = 0\npoll_interval_s = 0.05\n'
            "[run]\nmax_rounds = 1\n"
        )
        self.project.commit()
        argv = ["run", "--task", "Add shout(name).", "--author", "claude", "--no-review", "--format", "json"]
        code, out, err = run_cli(argv, self.root)
        record = json.loads(out)
        self.assertEqual(([item["rule"] for item in record["outcome"]["open"]], code), (["V002"], 4), err)
        self.assertEqual(record["rounds"][0]["check"]["verdict"], "UNPROVEN")

    def test_an_agent_that_rewrites_the_history(self):
        """A run compares with the commit it started from. What a person committed there is not the agent's work."""
        answer = self.workspace(dict(GREETER.archive.tree("good")), name="answer").root
        fake_agent_bin(self.tmp / "bin", "claude", (
            f'cat > /dev/null; [ -n "$1" ] && [ "$1" != --version ] || {{ echo 2.0; exit; }}\ncp -R {answer}/. .\n'
            "git add -A; git -c user.name=a -c user.email=a@example.invalid commit -q --amend -m amended\n"
            'echo \'{"type":"result","is_error":false,"result":"DONE: added shout()"}\'\n'
        ))  # fmt: skip
        (self.root / "doneness.toml").write_text(
            '[check]\ntest_cmd = "{python} tests/run.py"\n[guard]\nmin_free_mb = 0\npoll_interval_s = 0.05\n'
        )
        started = self.project.commit("by a person")
        argv = ["run", "--task", "Add shout(name).", "--author", "claude", "--no-review", "--format", "json"]
        code, out, err = run_cli(argv, self.root)
        self.assertNotEqual(self.project.git("rev-parse", "HEAD"), started)
        self.assertEqual((code, json.loads(out)["outcome"]["open"]), (0, []), err)

    def test_an_agent_that_disappears_during_the_run(self):
        fake_agent_bin(self.tmp / "bin", "fleeting", 'rm -- "$0"; exit 1\n')
        table = '[adapters.fleeting]\ntype = "shell"\nfamily = "x"\ncmd = "fleeting"\n'
        (self.root / "doneness.toml").write_text(table + "[guard]\nmin_free_mb = 0\npoll_interval_s = 0.05\n")
        self.project.commit()
        code, out, _ = run_cli(
            ["run", "--task", "x", "--author", "fleeting", "--no-review", "--format", "json"], self.root
        )
        steps = json.loads(out)["rounds"][0]["steps"]
        self.assertEqual((code, [step["exit_code"] for step in steps]), (5, [1, 127]))


class InterruptTest(RunCase):
    def start(self, author, **config):
        path = self.scenario({"a": {"author": [author]}, "b": {}}, config)
        self.process = subprocess.Popen(
            [sys.executable, "-m", "doneness", "run", "--scenario", str(path), "--no-review"], cwd=self.root,
            env=tool_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )  # fmt: skip

    def wait_for(self, condition):
        deadline = time.monotonic() + 20
        while not condition():
            self.assertLess(time.monotonic(), deadline, "it did not happen")
            self.assertIsNone(self.process.poll(), "it ended too early")
            time.sleep(0.01)

    def groups(self):
        """Process groups that the run has started and that still exist.

        Supervised children lead a session of their own, so their pid is their pgid. On macOS the supervisor
        also starts ``ps`` to sample the group; that child stays in this process group and is not a leftover.
        """
        done = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid="], capture_output=True, text=True, check=True)
        rows = [tuple(map(int, line.split())) for line in done.stdout.splitlines() if line.split()]
        return {pgid for pid, ppid, pgid in rows if ppid == self.process.pid and pid == pgid}

    def interrupt(self, signum):
        groups = self.groups()
        self.process.send_signal(signum)
        out, err = self.process.communicate(timeout=20)
        self.assertTrue(all(map(group_vanishes, groups)), "a child is still there")
        return out + err

    def test_while_an_agent_works(self):
        logs = f"{util.STATE_DIR}/runs/*/steps/01-*/stdout.log"
        for signum, code in ((signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(code=code):
                previous = set(self.root.glob(logs))
                self.start({"hang": True, "children": 2})
                # The hanging agent writes after starting its children. An old log can match during git setup.
                self.wait_for(
                    lambda previous=previous: (
                        any(path.stat().st_size for path in set(self.root.glob(logs)) - previous) and self.groups()
                    )
                )
                text = self.interrupt(signum)
                self.assertEqual(self.process.returncode, code, text)
                self.assertIn("ABORTED after 1 round: interrupted", text)
                self.assertEqual(run_cli(["receipt", "verify"], self.root)[0], 0)
                self.assertEqual(json.loads(run_cli(["status", "--format", "json"], self.root)[1])["state"], "ABORTED")

    def test_while_a_function_is_stubbed_out(self):
        # The second run of the tests is slow, and by then a stub is in place.
        slow = GREETER.archive.tree("good")["tests/run.py"].replace(
            "    failures = 0\n", '    import pathlib, time\n    seen = pathlib.Path("../seen")\n'
            "    time.sleep(20 if seen.exists() else 0)\n    seen.touch()\n    failures = 0\n", 1,
        )  # fmt: skip
        self.start(write("good"))
        self.process.kill()
        self.process.communicate()
        path = self.scenario({"a": {"author": [write("slow")]}, "b": {}}, {"check": {"revert": {"enabled": False}}})
        words = GREETER.archive.tree("good")["greeter/words.py"]
        path.write_text(path.read_text() + f"-- slow/greeter/words.py --\n{words}-- slow/tests/run.py --\n{slow}")
        self.project.git("checkout", "-q", "--", ".")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "doneness", "run", "--scenario", str(path), "--no-review"], cwd=self.root,
            env=tool_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )  # fmt: skip
        self.wait_for(lambda: (self.root / util.STATE_DIR / "journal.json").exists() and self.groups())
        self.assertNotEqual(self.project.read("greeter/words.py"), words)
        text = self.interrupt(signal.SIGINT)
        self.assertEqual(self.process.returncode, 130, text)
        self.assertEqual(self.project.read("greeter/words.py"), words)
        self.assertFalse((self.root / util.STATE_DIR / "journal.json").exists())


class CrashTest(RunCase):
    def test_a_run_that_was_killed(self):
        path = self.scenario({"a": {"author": [{"hang": True}]}, "b": {}})
        process = subprocess.Popen(
            [sys.executable, "-m", "doneness", "run", "--scenario", str(path), "--no-review"], cwd=self.root,
            env=tool_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )  # fmt: skip
        logs = f"{util.STATE_DIR}/runs/*/steps/01-*/stdout.log"
        deadline = time.monotonic() + 20
        while not any(file.stat().st_size for file in self.root.glob(logs)) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(json.loads(run_cli(["status", "--format", "json"], self.root)[1])["state"], "RUNNING")
        ps = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid="], capture_output=True, text=True, check=True).stdout
        # Session leaders only: on macOS a ``ps`` sample is also a child, and it is already gone after the kill.
        agents = [
            int(pid) for pid, ppid, pgid in map(str.split, ps.splitlines()) if int(ppid) == process.pid and pid == pgid
        ]
        process.kill()
        process.wait()
        for pid in agents:  # nobody is left to do it
            os.killpg(pid, signal.SIGKILL)
        self.assertEqual(json.loads(run_cli(["status", "--format", "json"], self.root)[1])["state"], "DIED")
        self.play([write("good")])  # the lock is free again
        self.assert_ending("DONE", "approved", 0, 1)


class OutputTest(RunCase):
    def test_the_lines_of_a_run(self):
        self.play([write("hollow"), write("good")])
        lines = re.sub(r"\d+\.\ds", "0.0s", self.text).rstrip("\n").split("\n")
        self.assertEqual(lines[:6], [
            'round 1  author mock:a   "DONE: hollow."',
            "         check  NOT DONE   P001 shout hollow",
            'round 2  author mock:a   fixing 1 open item   "DONE: good."',
            "         check  DONE       2 tests · 1 of 1 changed functions verified",
            "         review mock:b   ✔ approve",
            "",
        ])  # fmt: skip
        self.assertEqual(lines[6], "DONE in 2 rounds · 0 swaps · 3 agent steps · 0.0s")
        self.assertRegex(lines[7], r"\A  run record  \.doneness/runs/run_\w+/RUN\.md\Z")


if __name__ == "__main__":
    unittest.main()
