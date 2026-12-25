"""The Stop hook: one JSON object on stdout and exit code 0, whatever it finds."""

import json
import os
import time
import unittest
from unittest import mock

from doneness import hooks, receipt, slots, util
from tests.helpers import IsolatedCase, run_cli

CONFIG = '[check]\ntest_cmd = "{python} tests/run.py"\n\n[guard]\nmin_free_mb = 0\n'
HEAD = "import sys\nsys.path.insert(0, '.')\nimport mod\nprint('Ran 1 test in 0.1s\\n\\nOK')\n"
BASE = {
    "doneness.toml": CONFIG,
    "main.py": "import mod\n\nprint(mod.add(1, 2))\n",
    "mod.py": "def add(a, b):\n    return a + b\n",
    "tests/run.py": HEAD + "assert mod.add(1, 2) == 3\n",
}
GOOD = {
    "mod.py": "def add(a, b, c=0):\n    return a + b + c\n",
    "tests/run.py": HEAD + "assert mod.add(1, 2, 3) == 6\n",
}
FAKE = GOOD | {"mod.py": GOOD["mod.py"] + "\n\ndef double(x):\n    raise NotImplementedError\n"}
UNSURE = GOOD | {"mod.py": GOOD["mod.py"] + "\n\ndef double(x):\n    return 2 * x\n"}


class HookCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.project = self.workspace(BASE)
        self.first = self.project.commit()

    def stop(self, *flags, session="s", again=False, stdin=None, **payload):
        """Fire the hook as an agent would. Returns its answer; ``self.err`` holds what people get to see."""
        given = {"session_id": session, "stop_hook_active": again, "cwd": str(self.project.root)} | payload
        code, out, self.err = run_cli(
            ["check", "--hook", "stop", *flags], self.tmp, json.dumps(given) if stdin is None else stdin
        )
        self.assertEqual(code, 0, self.err)
        self.assertEqual(out.count("\n"), 1)
        answer = json.loads(out)
        self.assertIsInstance(answer, dict)
        return answer

    def state(self):
        return json.loads((self.project.root / util.STATE_DIR / hooks.STATE_FILE).read_text())

    def checks(self):
        """How many checks were made so far."""
        return len(list((self.project.root / util.STATE_DIR / "receipts").glob("rcpt_*.json")))


class AnswerTest(HookCase):
    def test_nothing_changed(self):
        with mock.patch.object(receipt, "issue", side_effect=AssertionError("must not check")):
            self.assertEqual(self.stop(), {})
        self.assertEqual((self.err, self.state()["last_head"]), ("", self.first))

    def test_done(self):
        self.project.write(GOOD)
        self.assertEqual((self.stop(), self.err, self.checks()), ({}, "", 1))

    def test_not_done(self):
        self.project.write(FAKE)
        answer = self.stop()
        self.assertEqual(set(answer), {"decision", "reason"})
        self.assertEqual(answer["decision"], "block")
        lines = answer["reason"].split("\n")
        self.assertEqual(lines[0], "doneness: NOT DONE — 1 blocking finding. Fix these, then finish again.")
        self.assertEqual(lines[1], "1. B001 mod.py:5 — double has no implementation: raises NotImplementedError")
        self.assertRegex(lines[2], r"\A   \S")
        self.assertRegex(lines[-1], r"\AReceipt: \.doneness/receipts/rcpt_\w+\.md\Z")
        self.assertEqual(self.state()["sessions"], {"s": {"blocks": 1}})

    def test_unproven_lets_the_agent_go(self):
        self.project.write(UNSURE)
        self.assertEqual(self.stop(), {})
        self.assertRegex(self.err, r"\Adoneness: UNPROVEN · \d gaps?\n\Z")

    def test_unproven_can_be_made_to_block(self):
        self.project.write({"doneness.toml": CONFIG + "\n[hook]\nblock_on_unproven = true\n"})
        self.project.commit()
        self.project.write(UNSURE)
        reason = self.stop()["reason"]
        self.assertTrue(reason.startswith("doneness: UNPROVEN — "), reason)
        self.assertRegex(reason, r"(?m)^\d\. P002 mod\.py:5 — .*\bdouble\b")

    def test_a_long_list_is_cut(self):
        stubs = "\n\n".join(f"def f{n}(x):\n    raise NotImplementedError\n" for n in range(25))
        self.project.write(GOOD | {"mod.py": GOOD["mod.py"] + "\n\n" + stubs})
        reason = self.stop()["reason"]
        self.assertIn("\n20. B001", reason)
        self.assertNotIn("\n21. ", reason)
        self.assertIn("\n… and 5 more.\n", reason)

    def test_a_gap_that_only_a_person_can_close_does_not_hold_the_agent(self):
        self.project.write({"doneness.toml": CONFIG + "\n[hook]\nblock_on_unproven = true\nmax_functions = 0\n"
                                                      "\n[check.placebo]\nrequire_full = true\n"})  # fmt: skip
        self.project.commit()
        self.stop()
        self.project.write(GOOD)
        self.assertEqual(self.stop(), {})
        self.assertRegex(self.err, r"\Adoneness: UNPROVEN · 1 gap\n\Z")

    def test_an_agent_can_neither_waive_nor_call_it_a_refactoring(self):
        waived = FAKE["mod.py"].replace("(x):", '(x):  # doneness: allow[B001] reason="later"')
        self.project.write(FAKE | {"mod.py": waived})
        self.assertIn("G001", self.stop(last_assistant_message="refactor only")["reason"])
        hollow = GOOD | {"tests/run.py": HEAD + "mod.add(1, 2, 3)\n"}
        self.project.write(hollow)
        self.assertIn("P001", self.stop(last_assistant_message="Refactored add() and fixed a typo.")["reason"])

    def test_a_new_comment_is_no_proof_of_work(self):
        """In a pull request it needs none. An agent that ends its turn with it has claimed something."""
        self.project.write({"mod.py": BASE["mod.py"] + "# sums\n"})
        self.assertEqual(self.stop(), {})
        self.assertRegex(self.err, r"\Adoneness: UNPROVEN · 1 gap\n\Z")

    def test_the_text_is_plain_ascii_on_the_wire(self):
        self.project.write(FAKE)
        _, out, _ = run_cli(["-C", str(self.project.root), "check", "--hook", "stop"], self.tmp, "{}")
        self.assertTrue(out.isascii())


class InputTest(HookCase):
    def test_no_or_broken_input(self):
        self.project.write(FAKE)
        for stdin in (
            "",
            "not json",
            "[]",
            "null",
            '{"session_id": 3, "stop_hook_active": "yes", "last_assistant_message": []}',
        ):
            with self.subTest(stdin=stdin):
                self.assertEqual(self.stop("-C", str(self.project.root), stdin=stdin)["decision"], "block")

    def test_the_directory(self):
        self.project.write(FAKE)
        self.assertEqual(
            self.stop(cwd=str(self.project.root / "tests"))["decision"], "block"
        )  # anywhere inside will do
        elsewhere = self.workspace({"a.txt": "x\n"}, name="other")
        elsewhere.commit()
        self.assertEqual(self.stop("-C", str(elsewhere.root)), {})  # the flag wins over the payload

    def test_flags(self):
        self.project.write(FAKE)
        self.assertEqual(self.stop("--test-cmd", "exit 1")["reason"].count("X001"), 1)

    def test_flags_without_effect(self):
        """What to compare with, what to run and what to trust is up to the hook, as docs/hooks.md says."""
        waived = FAKE["mod.py"].replace("(x):", '(x):  # doneness: allow[B001] reason="later"')
        self.project.write(FAKE | {"mod.py": waived})
        self.assertIn("G001", self.stop("--base", "nowhere", "--skip", "governance", "--trust-waivers")["reason"])


class BystanderTest(HookCase):
    def test_under_doneness_run_it_stays_out_of_the_way(self):
        self.project.write(FAKE)
        with mock.patch.dict(os.environ, {"DONENESS_RUN_ID": "run_x"}):
            self.assertEqual((self.stop(), self.err), ({}, ""))
        self.assertEqual(self.checks(), 0)

    def test_nothing_to_compare_with(self):
        plain = self.workspace({"a.py": "x = 1\n"}, name="plain")
        self.assertEqual(self.stop(cwd=str(plain.root)), {})
        self.assertRegex(self.err, r"\Adoneness: nothing to compare with.*\n\Z")
        plain.git("init", "-q")
        self.assertEqual(self.stop(cwd=str(plain.root)), {})
        self.assertIn("nothing to compare with", self.err)

    def test_a_workspace_in_use(self):
        self.project.write(FAKE)
        with slots.workspace_lock(self.project.root):
            self.assertEqual((self.stop(), self.err), ({}, ""))

    def test_a_slow_test_suite(self):
        slow = CONFIG.replace("{python} tests/run.py", "sleep 20") + "\n[hook]\ntimeout_s = 0.4\n"
        self.project.write({"doneness.toml": slow})
        self.project.commit()
        self.stop()  # the config is the user's work, not part of what follows
        self.project.write(GOOD)
        started = time.monotonic()
        self.assertEqual(self.stop(), {})
        self.assertLess(time.monotonic() - started, 10)
        self.assertRegex(self.err, r"\Adoneness: no verdict within 0\.4 s \(hook\.timeout_s\), so none is given\n\Z")
        self.assertNotIn("last_verdict", self.state())


class BrokenTest(HookCase):
    """An agent reads exit code 2 as "blocked", so whatever is wrong with the hook itself must be exit code 1."""

    def broken(self, *flags):
        code, out, err = run_cli(["check", "--hook", "stop", *flags], self.project.root, "{}")
        self.assertEqual((code, out), (1, ""))
        return err

    def test_invalid_config(self):
        self.project.write({"doneness.toml": "[check]\nnonsense = 1\n"})
        self.project.commit()
        self.project.write(GOOD)
        self.assertIn("nonsense", self.broken())

    def test_an_error_in_doneness(self):
        self.project.write(GOOD)
        with mock.patch.object(hooks.scope, "digest", side_effect=ZeroDivisionError):
            self.assertIn("ZeroDivisionError", self.broken())

    def test_bad_flags_and_directories(self):
        self.assertIn("no such directory", self.broken("-C", "missing"))
        self.assertIn("unrecognized", self.broken("--nonsense"))

    def test_the_tree_is_left_alone(self):
        self.project.write(FAKE)
        found = self.project.snapshot()
        self.stop()
        self.assertEqual(self.project.snapshot(), found)


class MemoryTest(HookCase):
    def test_the_same_state_gets_the_same_answer_without_a_new_check(self):
        for files, verdict in ((GOOD, None), (FAKE, "block"), (UNSURE, None)):
            with self.subTest(verdict=verdict):
                self.project.write(BASE)
                self.project.write(files)
                answer, before = self.stop(), self.checks()
                self.assertEqual(answer.get("decision"), verdict)
                self.assertEqual((self.stop(), self.checks()), (answer, before))

    def test_another_judge_checks_again(self):
        self.project.write(FAKE)
        self.stop()
        self.stop("--strict")
        self.assertEqual(self.checks(), 2)

    def test_work_that_was_committed_is_covered(self):
        self.stop()
        self.project.write(FAKE)
        self.project.commit()
        self.assertEqual(self.project.git("status", "--porcelain"), "")
        self.assertIn("B001", self.stop()["reason"])

    def test_the_baseline_advances_when_the_agent_may_stop(self):
        self.stop()
        self.project.write(GOOD)
        second = self.project.commit()
        self.assertEqual((self.stop(), self.state()["last_head"]), ({}, second))

    def test_files_that_were_only_touched_are_no_work(self):
        """Every probe writes the file it restores, so this is the normal state after a check."""
        self.stop()
        self.project.write(GOOD)
        self.project.commit()
        self.assertEqual((self.stop(), self.checks()), ({}, 1))
        for name in BASE:
            os.utime(self.project.root / name, (1_800_000_000, 1_800_000_000))
        with mock.patch.object(receipt, "issue", side_effect=AssertionError("must not check")):
            self.assertEqual((self.stop(), self.err), ({}, ""))

    def test_the_baseline_stays_after_a_block(self):
        self.stop()
        self.project.write(FAKE)
        self.project.commit()
        self.stop()
        self.assertEqual(self.state()["last_head"], self.first)
        self.project.write(GOOD)
        fixed = self.project.commit()
        self.assertEqual((self.stop(again=True), self.state()["last_head"]), ({}, fixed))

    def test_many_commits_are_history_from_elsewhere(self):
        self.project.write({"doneness.toml": CONFIG + "\n[hook]\nmax_commits = 2\n"})
        self.project.commit()
        self.stop()
        self.project.write(FAKE)
        for expected in ("block", "block", None):
            self.project.commit()
            with self.subTest(expected=expected):
                self.assertEqual(self.stop().get("decision"), expected)

    def test_history_that_was_rewritten(self):
        self.stop()
        self.project.git("commit", "-q", "--amend", "-m", "other words")
        self.project.write(GOOD)
        self.assertEqual(self.stop(), {})
        self.assertEqual(self.state()["last_head"], self.project.git("rev-parse", "HEAD"))

    def test_a_damaged_memory_is_an_empty_one(self):
        for text in ("{", "[]", '{"sessions": []}', '{"last_head": 3, "sessions": {"s": 4}}'):
            util.state_dir(self.project.root)
            (self.project.root / util.STATE_DIR / hooks.STATE_FILE).write_text(text)
            self.project.write(FAKE)
            with self.subTest(text=text):
                self.assertEqual(self.stop(again=True)["decision"], "block")


class ClaimTest(HookCase):
    """What the message says is judged as well, so an agent must be able to take it back."""

    FIRM = CONFIG + "\n[check.severity]\nC002 = 'block'\nC003 = 'block'\n"

    def told(self, message, *, again=False):
        """The instruction that a message leads to, or "" if the agent may stop."""
        return self.stop(last_assistant_message=message, again=again).get("reason", "")

    def test_an_honest_message_is_not_held_against_an_agent(self):
        self.project.write(GOOD)
        for message in (
            "Added support for `config.yaml` files.",
            "All 760 tests pass.",  # true of the whole suite, of which the hook may run a part
            "Created `export.py`.",  # not true, but no test run shows that
        ):
            with self.subTest(message=message):
                self.assertEqual((self.told(message), self.err), ("", ""))

    def test_a_corrected_message_is_judged_again(self):
        """The files stay as they are. Only the message changes."""
        self.project.write({"doneness.toml": self.FIRM})
        self.project.commit()
        self.stop()
        self.project.write(GOOD)
        for wrong, corrected in (
            ("DONE: Created `export.py` for the CSV export.", "There is no `export.py`. I only extended add()."),
            ("All 12 tests pass.", "The test passes."),
        ):
            with self.subTest(wrong=wrong):
                self.assertIn("1. C00", self.told(wrong))
                before = self.checks()
                self.assertEqual(self.told(corrected, again=True), "")
                self.assertEqual(self.checks(), before + 1)

    def test_a_message_that_is_corrected_in_part(self):
        self.project.write({"doneness.toml": self.FIRM})
        self.project.commit()
        self.stop()
        self.project.write(GOOD)
        self.assertIn("2. C003", self.told("Created `export.py` and `rates.py`."))
        reason = self.told("Created `rates.py`.", again=True)
        self.assertIn("1. C003 the claim says rates.py was created; there is no such file", reason)
        self.assertNotIn("export.py", reason)

    def test_taking_back_a_claim_does_not_excuse_the_work(self):
        self.project.write(GOOD | {"tests/run.py": HEAD + "assert mod.add(1, 2, 3) == 7\n"})
        first = self.told("All tests pass.")
        self.assertTrue("C001" in first and "X001" in first, first)
        second = self.told("One test still fails.", again=True)
        self.assertTrue("C001" not in second and "X001" in second, second)

    def test_the_instruction_does_not_ask_for_a_file_that_nobody_needs(self):
        self.project.write({"doneness.toml": self.FIRM})
        self.project.commit()
        self.stop()
        self.project.write(GOOD)
        self.assertRegex(self.told("Created `export.py`."), r"(?m)^   Correct the claim, .*Do not add a file only")

    def test_a_message_that_says_nothing_new_costs_nothing(self):
        self.project.write(GOOD)
        self.told("Extended `add()` with `c`. The test passes.")
        with mock.patch.object(receipt, "issue", side_effect=AssertionError("must not check")):
            for message in ("The test passes, as I said.", "You asked what add() does: it adds.", "", None):
                with self.subTest(message=message):
                    self.assertEqual((self.told(message), self.err), ("", ""))

    def test_a_new_statement_is_judged(self):
        self.project.write({"doneness.toml": self.FIRM})
        self.project.commit()
        self.stop()
        self.project.write(GOOD)
        self.assertEqual(self.told("The test passes."), "")
        self.assertIn("1. C002", self.told("By the way, all 12 tests pass."))


class CounterTest(HookCase):
    def test_an_agent_is_not_trapped(self):
        self.project.write(FAKE)
        answers = [self.stop(again=turn > 0).get("decision") for turn in range(4)]
        self.assertEqual(answers, ["block", "block", "block", None])
        self.assertIn("blocked this session 3 times already; letting the agent stop", self.err)

    def test_the_counter_starts_again_with_the_next_turn(self):
        self.project.write(FAKE)
        for _ in range(2):
            self.stop(again=True)
        self.stop(again=False)
        self.assertEqual(self.state()["sessions"]["s"], {"blocks": 1})

    def test_sessions_are_counted_apart(self):
        self.project.write(FAKE)
        for session in ("a", "a", "b"):
            self.stop(session=session, again=True)
        self.assertEqual(self.state()["sessions"], {"a": {"blocks": 2}, "b": {"blocks": 1}})

    def test_old_sessions_are_forgotten(self):
        self.project.write(FAKE)
        for number in range(hooks._MAX_SESSIONS + 3):
            self.stop(session=f"s{number}")
        kept = list(self.state()["sessions"])
        self.assertEqual((len(kept), kept[-1]), (hooks._MAX_SESSIONS, f"s{hooks._MAX_SESSIONS + 2}"))


class SetupTest(IsolatedCase):
    """The first stops after ``doneness init``: the user's own config file must not be held against the agent."""

    def setUp(self):
        super().setUp()
        self.project = self.workspace({path: text for path, text in BASE.items() if path != "doneness.toml"})
        self.project.commit()
        self.assertEqual(run_cli(["init"], self.project.root)[0], 0)
        self.written = self.project.read("doneness.toml")
        self.tuned = self.written.replace('test_cmd   = ""', 'test_cmd   = "{python} tests/run.py"')
        self.assertNotEqual(self.written, self.tuned)

    def stop(self):
        code, out, _ = run_cli(
            ["check", "--hook", "stop", "--test-cmd", "{python} tests/run.py"], self.project.root, "{}"
        )
        self.assertEqual(code, 0)
        return json.loads(out).get("reason", "")

    def test_the_file_as_written_and_not_committed(self):
        self.project.write(GOOD)
        self.assertEqual(self.stop(), "")

    def test_the_file_as_written_and_committed_with_code(self):
        self.project.write(GOOD)
        self.project.commit()
        self.assertEqual(self.stop(), "")

    def test_the_file_tuned_and_committed_by_itself(self):
        self.project.write({"doneness.toml": self.tuned})
        self.project.commit("add doneness")
        self.project.write(GOOD)
        self.assertEqual(self.stop(), "")
        self.project.write({"doneness.toml": self.written})  # from now on it is part of what is judged
        self.assertIn("G003 doneness.toml", self.stop())

    def test_the_file_tuned_and_not_committed(self):
        self.project.write({"doneness.toml": self.tuned})
        self.assertIn("G003 doneness.toml", self.stop())

    def test_the_file_tuned_and_committed_together_with_code(self):
        self.project.write(GOOD | {"doneness.toml": self.tuned})
        self.project.commit()
        self.assertIn("G003 doneness.toml", self.stop())

    def test_work_committed_in_the_very_first_turn_is_covered(self):
        self.project.write(FAKE)
        self.project.commit()
        self.assertIn("B001", self.stop())


if __name__ == "__main__":
    unittest.main()
