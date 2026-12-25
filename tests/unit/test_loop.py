"""The parts of the run loop that need no agent. Whole runs are in tests/integration/test_run_loop.py."""

import unittest

from doneness import config, ledger, loop, slots, util
from doneness.errors import UsageError
from doneness.gates import Finding
from doneness.prompts import OpenItem
from tests.helpers import IsolatedCase, run_cli


class ChangeTextTest(IsolatedCase):
    """What the reviewer gets to read."""

    def setUp(self):
        super().setUp()
        self.project = self.workspace({"a.py": "x = 1\n", "gone.py": "y = 1\n", "same.py": "z = 1\n"})
        self.base = self.project.commit()

    def text(self, **settings):
        return loop.change_text(self.project.root, config.build(settings), self.base)

    def test_changed_deleted_and_new_files(self):
        self.project.write({"a.py": "x = 2\n", "new file.py": "n = 'ü'\nm = 2\n"})
        self.project.remove("gone.py")
        text = self.text()
        self.assertIn("diff --git a/a.py b/a.py\n", text)
        self.assertIn("-x = 1\n+x = 2\n", text)
        self.assertIn("deleted file mode", text)
        self.assertIn("+++ b/new file.py\n@@ -0,0 +1,2 @@\n+n = 'ü'\n+m = 2\n", text)
        self.assertNotIn("same.py", text)

    def test_committed_work_is_part_of_it(self):
        self.project.write({"a.py": "x = 2\n"})
        self.project.commit()
        self.assertIn("+x = 2", self.text())

    def test_binary_files_are_named_and_not_shown(self):
        self.project.write({"logo.png": b"\x89PNG\0\0"})
        self.assertIn("diff --git a/logo.png b/logo.png\nnew file\nBinary file, 6 bytes\n", self.text())

    def test_excluded_files_are_left_out(self):
        self.project.write({"a.py": "x = 2\n", "gen/b.py": "b = 1\n"})
        self.assertNotIn("gen/b.py", self.text(check={"exclude": ["gen/**"]}))

    def test_a_long_change_becomes_a_list(self):
        self.project.write({"a.py": "x = 2\n" * 400, "b.py": "x = 1\n"})
        self.project.remove("gone.py")
        self.assertEqual(self.text(run={"diff_max_kb": 1}), (
            "The change is larger than 1 kB. Read these files in the working directory:\n"
            "modified  a.py (400 lines)\nadded     b.py (1 line)\ndeleted   gone.py"
        ))  # fmt: skip


class WordingTest(unittest.TestCase):
    def test_durations(self):
        table = ((0, "0.0s"), (59_900, "59.9s"), (61_000, "1m 01s"), (3_720_000, "1h 02m"))
        self.assertEqual([loop._duration(ms) for ms, _ in table], [text for _, text in table])

    def test_the_closing_line_of_an_agent(self):
        table = (
            ("I did things.\nDONE: first\nmore\n  DONE: second\nbye", "DONE: second"),
            ("Just this.\nAnd that.", "Just this. And that."),
            ("DONE: " + "x" * 200, "DONE: " + "x" * 83 + "…"),
        )
        for message, expected in table:
            with self.subTest(message=message[:20]):
                self.assertEqual(loop._closing_line(message), expected)

    def test_labels(self):
        table = (
            (OpenItem("P001", "m", "h", "a.py", 3, "Box.parse"), "P001 parse hollow", "P001 parse"),
            (OpenItem("B001", "m", "h", "a.py", 3, "export"), "B001 export", "B001 export"),
            (OpenItem("W001", "m", "h", "a.py"), "W001 a.py", "W001 a.py"),
            (OpenItem("X002", "m", "h"), "X002 zero-tests-ran", "X002"),
            (OpenItem("R002", "m", "h", "a.py", name="refunds"), "R002 refunds", "R002 refunds"),
            (OpenItem("no-changes", "m", "h"), "no-changes", "no-changes"),
        )
        for item, long, short in table:
            with self.subTest(rule=item.rule):
                self.assertEqual((loop._label(item), loop._label(item, short=True)), (long, short))

    def test_an_event_nobody_described_is_shown_as_it_is(self):
        event = {"ts": "2027-01-12T09:15:02.118Z", "seq": 4, "type": "something.new", "data": {"a": 1}}
        self.assertEqual(loop.describe_event(event), '09:15:02    4  something.new     {"a": 1}')


class GapTest(unittest.TestCase):
    """Which gaps go back to the author, and which need a person."""

    def check(self, *findings, error=None):
        from doneness.gates import GateResult
        from doneness.verify import Check

        return Check(
            None,
            [GateResult("placebo", [Finding(rule, word, "m", symbol=rule) for rule, word in findings], error=error)],
        )

    def test_cause(self):
        table = (
            ((("P002", "gap"),), None, None),
            ((("B001", "gap"),), None, None),  # a method that raises NotImplementedError can be written
            ((("P002", "gap"), ("X000", "gap")), None, "X000"),
            ((("P003", "gap"),), None, "P003"),
            ((("B001", "block"), ("X000", "gap")), None, None),  # the block comes first; the author can fix that
            ((), "fell over", "placebo-gate-error"),
        )
        for findings, error, expected in table:
            with self.subTest(findings=findings):
                self.assertEqual(loop._beyond_the_author(self.check(*findings, error=error)), expected)

    def test_items(self):
        items = loop._items(self.check(("B001", "block"), ("P002", "gap"), ("P003", "gap"), ("T001", "warn")))
        self.assertEqual([item.rule for item in items.values()], ["B001", "P002"])
        self.assertEqual([item.rule for item in loop._items(self.check()).values()], ["no-changes"])


class StatusTest(IsolatedCase):
    """The state of a run is read from its ledger alone, so that it can be asked for while the run goes on."""

    def setUp(self):
        super().setUp()
        self.root = self.workspace({"a.py": "x = 1\n"}).root
        self.folder = self.root / util.STATE_DIR / "runs" / "run_20270112T091455Z_ab12cd34"
        self.folder.mkdir(parents=True)
        self.ledger = ledger.Ledger(self.folder / ledger.FILE_NAME)
        roles = {"author": {"adapter": "mock:a"}, "reviewer": {"adapter": "mock:b"}}
        self.ledger.append("run.started", {"roles": roles, "base": "9f2c1e7a"}, run=self.folder.name)
        self.ledger.append(
            "step.started", {"step": 1, "round": 1, "kind": "author", "adapter": "mock:a"}, run=self.folder.name
        )

    def test_while_it_runs(self):
        with slots.workspace_lock(self.root):
            found = loop.status(self.root, None)
        self.assertEqual((found["id"], found["state"], found["round"]), (self.folder.name, "RUNNING", 1))
        self.assertEqual(
            (found["author"], found["reviewer"], found["last_verdict"], found["open"]), ("mock:a", "mock:b", None, None)
        )
        self.assertIn("last check  none yet", loop.status_lines(found))

    def test_after_a_crash(self):
        found = loop.status(self.root, self.folder.name)
        self.assertEqual((found["state"], found["reason"]), ("DIED", "no outcome was recorded"))

    def test_after_a_swap_and_at_the_end(self):
        self.ledger.append(
            "check.finished",
            {"round": 3, "verdict": "NOT_DONE", "open": ["x"], "receipt_id": "r"},
            run=self.folder.name,
        )
        self.ledger.append(
            "swap", {"round": 3, "author": "mock:b", "reviewer": "mock:a", "fingerprints": ["x"]}, run=self.folder.name
        )
        self.ledger.append(
            "run.finished", {"state": "ESCALATED", "reason": "max-rounds", "rounds": 3}, run=self.folder.name
        )
        found = loop.status(self.root, None)
        self.assertEqual((found["author"], found["reviewer"], found["swaps"]), ("mock:b", "mock:a", 1))
        lines = loop.status_lines(found)
        self.assertIn("state       ESCALATED (max-rounds)", lines)
        self.assertIn("round       3 · 1 swap", lines)
        self.assertIn("last check  NOT DONE · 1 open", lines)

    def test_a_run_that_is_not_there(self):
        for name in ("run_20270112T091455Z_00000000", "nonsense", "run_../../x"):
            with self.subTest(name=name), self.assertRaisesRegex(UsageError, "no such run"):
                loop.find_run(self.root, name)
        with self.assertRaisesRegex(UsageError, "there is no run here yet"):
            loop.find_run(self.tmp, None)

    def test_the_log(self):
        code, out, _ = run_cli(["log"], self.root)
        self.assertEqual(code, 0)
        self.assertRegex(out, r"(?m)^\d\d:\d\d:\d\d +1  run\.started +author mock:a · reviewer mock:b · base 9f2c1e7$")
        self.assertRegex(out, r"(?m)^\d\d:\d\d:\d\d +2  step\.started +step 1 · round 1 · author mock:a$")
        code, out, _ = run_cli(["log", "--jsonl"], self.root)
        self.assertEqual(out, (self.folder / ledger.FILE_NAME).read_text())

    def test_the_log_of_a_ledger_that_was_edited(self):
        path = self.folder / ledger.FILE_NAME
        path.write_text(path.read_text().replace('"kind":"author"', '"kind":"nobody"'))
        code, _, err = run_cli(["log"], self.root)
        self.assertEqual(code, 0)
        self.assertRegex(err, r"the ledger is damaged: event 2 ")


if __name__ == "__main__":
    unittest.main()
