"""The hash chain: edits and deletions show, a crash in the middle of a write is not one of them."""

import json
import unittest

from doneness import ledger
from tests.helpers import IsolatedCase


class ChainTest(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.path = self.tmp / "ledger.jsonl"

    def fill(self, count=3):
        book = ledger.Ledger(self.path)
        return [book.append("step.finished", {"n": n}, run="run_x") for n in range(1, count + 1)]

    def lines(self):
        return self.path.read_text(encoding="utf-8").splitlines(keepends=True)

    def test_the_first_event_follows_the_genesis_hash(self):
        event = self.fill(1)[0]
        self.assertEqual(
            (event["seq"], event["prev"], event["type"], event["run"]), (1, "0" * 64, "step.finished", "run_x")
        )
        self.assertEqual(json.loads(self.lines()[0]), event)

    def test_every_event_commits_to_the_one_before(self):
        events = self.fill()
        self.assertEqual([event["prev"] for event in events[1:]], [event["hash"] for event in events[:-1]])

    def test_an_intact_chain(self):
        events = self.fill()
        audit = ledger.audit(self.path)
        self.assertTrue(audit.ok)
        self.assertEqual((audit.events, audit.head, audit.torn), (events, events[-1]["hash"], False))

    def test_a_missing_file_is_an_empty_chain(self):
        audit = ledger.audit(self.path)
        self.assertEqual((audit.ok, audit.events, audit.head), (True, [], ledger.GENESIS))

    def test_an_edited_event_fails_at_its_place(self):
        self.fill()
        lines = self.lines()
        lines[1] = lines[1].replace('"n":2', '"n":9')
        self.path.write_text("".join(lines))
        audit = ledger.audit(self.path)
        self.assertEqual((audit.bad_seq, audit.problem), (2, "content does not match its hash"))
        self.assertEqual(len(audit.events), 1)

    def test_an_event_rewritten_with_a_new_hash_breaks_the_next_one(self):
        self.fill()
        lines = self.lines()
        event = json.loads(lines[1])
        event["data"] = {"n": 9}
        event["hash"] = ledger._event_hash(event)
        lines[1] = json.dumps(event) + "\n"
        self.path.write_text("".join(lines))
        audit = ledger.audit(self.path)
        self.assertEqual((audit.bad_seq, audit.problem), (3, "does not follow from the event before it"))

    def test_a_deleted_event(self):
        self.fill()
        lines = self.lines()
        self.path.write_text(lines[0] + lines[2])
        audit = ledger.audit(self.path)
        self.assertEqual((audit.bad_seq, audit.problem), (2, "expected seq 2, found 3"))

    def test_a_line_that_is_no_event(self):
        self.fill(1)
        with self.path.open("a") as handle:
            handle.write("[]\n")
        audit = ledger.audit(self.path)
        self.assertEqual((audit.bad_seq, audit.problem), (2, "not a valid event"))

    def test_a_torn_last_line_is_no_failure(self):
        self.fill(2)
        with self.path.open("a") as handle:
            handle.write('{"v":1,"seq":3,"ty')
        audit = ledger.audit(self.path)
        self.assertEqual((audit.ok, audit.torn, len(audit.events)), (True, True, 2))

    def test_appending_after_a_torn_line(self):
        self.fill(2)
        with self.path.open("a") as handle:
            handle.write('{"v":1,"seq":3,"ty')
        ledger.Ledger(self.path).append("next", {})
        audit = ledger.audit(self.path)
        self.assertEqual((audit.ok, audit.torn, [event["seq"] for event in audit.events]), (True, False, [1, 2, 3]))

    def test_appending_after_damage_leaves_the_damage_visible(self):
        self.fill(2)
        lines = self.lines()
        self.path.write_text(lines[0] + "damaged\n")
        event = ledger.Ledger(self.path).append("next", {})
        self.assertEqual(event["seq"], 3)
        self.assertEqual(ledger.audit(self.path).bad_seq, 2)

    def test_a_second_writer_continues_the_chain(self):
        self.fill(2)
        self.fill(2)
        audit = ledger.audit(self.path)
        self.assertEqual((audit.ok, len(audit.events)), (True, 4))

    def test_the_workspace_ledger_is_hidden_from_git(self):
        book = ledger.workspace_ledger(self.tmp)
        book.append("check.finished", {})
        self.assertEqual(book.path, self.tmp / ".doneness" / "ledger.jsonl")
        self.assertTrue((self.tmp / ".doneness" / ".gitignore").exists())


if __name__ == "__main__":
    unittest.main()
