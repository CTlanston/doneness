"""What agents are told, and how the reviewer's answer is read."""

import inspect
import json
import unittest

from doneness import prompts
from doneness.prompts import OpenItem, parse_review

ITEMS = [
    OpenItem(
        "P001",
        "tests still pass with a stub",
        "Make a test assert on its result.",
        "billing/parse.py",
        9,
        "parse_invoice",
    ),
    OpenItem(
        "review:negative-amounts",
        "Negative amounts are accepted.",
        "Fix this.",
        "billing/parse.py",
        name="negative-amounts",
    ),
    OpenItem("X000", "no test command", "Set check.test_cmd."),
]


def block(value, info="doneness-review", fence="```"):
    return f"{fence}{info}\n{value if isinstance(value, str) else json.dumps(value)}\n{fence}\n"


def blocker(summary="Refunds are ignored.", **fields):
    return {"id": "refunds", "summary": summary} | fields


class TemplateTest(unittest.TestCase):
    def test_first_attempt(self):
        text = prompts.author_first("  Add tax.\n", ["doneness.toml", ".github/**"])
        self.assertIn("TASK\nAdd tax.\n\nRULES", text)
        self.assertIn("- Do not edit: doneness.toml, .github/**.", text)
        self.assertIn('one line that starts with "DONE:"', text)

    def test_fix(self):
        text = prompts.author_fix("Add tax.", ITEMS, ["doneness.toml"])
        self.assertIn("STILL OPEN (3)", text)
        self.assertIn("1. [P001] billing/parse.py:9 parse_invoice — tests still pass with a stub\n"
                      "   Make a test assert on its result.", text)  # fmt: skip
        self.assertIn("2. [review:negative-amounts] billing/parse.py — Negative amounts are accepted.", text)
        self.assertIn("3. [X000] no test command\n   Set check.test_cmd.", text)
        self.assertIn('Do not add "doneness: allow" comments', text)
        self.assertNotIn("Another agent", text)

    def test_the_note_after_a_swap(self):
        text = prompts.author_fix("Add tax.", ITEMS, [], failed_attempts=2)
        self.assertIn("Another agent attempted these fixes 2 times without success.", text)
        self.assertIn("1 time without", prompts.author_fix("Add tax.", ITEMS, [], failed_attempts=1))

    def test_review(self):
        text = prompts.reviewer("Add tax.", "+x = 1", "DONE", ["- refunds: Refunds are ignored."])
        for part in ("TASK THE AUTHOR WAS GIVEN\nAdd tax.", "THE CHANGE\n+x = 1", "- refunds: Refunds are ignored."):
            self.assertIn(part, text)
        self.assertIn('{"verdict": "approve or reject",', text)  # doubled braces are for the template only
        self.assertIn("PREVIOUSLY REPORTED BLOCKERS\nnone", prompts.reviewer("t", "d", "c", []))
        self.assertNotIn("could not be read", text)
        self.assertIn("could not be read", prompts.reviewer("t", "d", "c", [], reminder=True))

    def test_the_reviewer_never_sees_what_the_author_said(self):
        self.assertEqual(list(inspect.signature(prompts.reviewer).parameters),
                         ["task", "diff", "check_summary", "previous", "reminder"])  # fmt: skip

    def test_braces_in_a_task_or_a_diff_are_left_alone(self):
        text = prompts.reviewer("Use {task} and {{x}}", "+d = {'a': {}}", "{diff}", [])
        self.assertIn("Use {task} and {{x}}", text)
        self.assertIn("+d = {'a': {}}", text)
        self.assertIn("(already passed)\n{diff}", text)


class ReviewTest(unittest.TestCase):
    def test_approve(self):
        review = parse_review(
            "Looks right.\n\n" + block({"verdict": "approve", "blockers": [], "resolved": ["Old One"]})
        )
        self.assertEqual((review.approved, review.blockers, review.resolved), (True, (), ("old-one",)))

    def test_reject(self):
        answer = {"verdict": "reject", "blockers": [blocker(file="./a/b.py", evidence="line 3")], "resolved": []}
        review = parse_review(block(answer))
        self.assertFalse(review.approved)
        found = review.blockers[0]
        self.assertEqual((found.id, found.file, found.summary, found.evidence),
                         ("refunds", "a/b.py", "Refunds are ignored.", "line 3"))  # fmt: skip

    def test_an_approval_with_blockers_is_a_rejection(self):
        self.assertFalse(parse_review(block({"verdict": "approve", "blockers": [blocker()]})).approved)

    def test_the_last_block_counts(self):
        first, last = {"verdict": "approve"}, {"verdict": "reject", "blockers": [blocker()]}
        self.assertFalse(parse_review(block(first) + "On reflection:\n" + block(last)).approved)
        self.assertTrue(parse_review(block(last) + "On reflection:\n" + block(first)).approved)

    def test_a_broken_last_block_is_not_replaced_by_a_draft(self):
        self.assertIsNone(parse_review(block({"verdict": "approve"}) + block("{oops")))

    def test_fallbacks(self):
        answer = {"verdict": "approve", "blockers": []}
        for text in (
            block(answer, "json"),
            block(answer, ""),
            block(answer, "doneness-review", "~~~"),
            block(answer, "doneness-review", "`````"),
            f"My verdict: {json.dumps(answer)} — thanks.",
            json.dumps(answer, indent=2),
        ):
            with self.subTest(text=text[:30]):
                self.assertTrue(parse_review(text).approved)

    def test_the_named_block_beats_other_json(self):
        text = block({"verdict": "reject", "blockers": [blocker()]}) + block({"verdict": "approve"}, "json")
        self.assertFalse(parse_review(text).approved)

    def test_what_cannot_be_read_is_not_an_approval(self):
        for text in (
            "", "LGTM", "approve", "{", block("[]"), block("not json"), block({"verdict": "maybe"}),
            block({"verdict": "APPROVE"}), block({"blockers": []}), block({"verdict": "reject"}),
            block({"verdict": "reject", "blockers": []}), block({"verdict": "reject", "blockers": "many"}),
            block({"verdict": "reject", "blockers": [{"id": "x"}]}), block({"verdict": "approve", "blockers": ["x"]}),
            block({"verdict": "reject", "blockers": [{"id": "x", "summary": "  "}]}), block({"verdict": True}),
        ):  # fmt: skip
            with self.subTest(text=text):
                self.assertIsNone(parse_review(text))

    def test_ids(self):
        table = (
            ({"id": "Negative Amounts!"}, "negative-amounts"),
            ({"id": "a" * 80}, "a" * 48),
            ({"id": ""}, "refunds-are-ignored-when-the-total"),
            ({"id": 7}, "refunds-are-ignored-when-the-total"),
            ({"id": "§§"}, "refunds-are-ignored-when-the-total"),
        )
        for fields, expected in table:
            with self.subTest(fields=fields):
                entry = blocker("Refunds are ignored when the total is zero.") | fields
                self.assertEqual(
                    parse_review(block({"verdict": "reject", "blockers": [entry]})).blockers[0].id, expected
                )

    def test_a_blocker_named_twice_is_one(self):
        review = parse_review(block({"verdict": "reject", "blockers": [blocker("One."), blocker("Two.")]}))
        self.assertEqual([found.summary for found in review.blockers], ["Two."])

    def test_a_file_may_be_missing(self):
        for value in (None, "null", "", "None", 3):
            review = parse_review(block({"verdict": "reject", "blockers": [blocker(file=value)]}))
            self.assertIsNone(review.blockers[0].file)


if __name__ == "__main__":
    unittest.main()
