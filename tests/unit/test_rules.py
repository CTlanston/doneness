"""The rule catalogue."""

import json
import unittest

from doneness import gates, rules
from tests.helpers import REPO, IsolatedCase, run_cli

# id, default severity, severity in a refactoring
EXPECTED = """
S001 warn      B001 block     B002 warn      B003 warn      B004 info
T001 warn      T002 block     T003 warn      T004 warn      T005 block     T006 block     T007 warn
W001 gap       W002 warn      G001 block     G002 warn      G003 block
X000 gap       X001 block     X002 block     X003 info      X004 block     X005 block
V001 block     V002 gap       P001 block     P002 gap       P003 info      P004 warn      P005 gap
C001 block     C002 warn      C003 warn      C004 warn      R001 block     R002 block
""".split()


class CatalogueTest(unittest.TestCase):
    def test_ids_and_severities(self):
        found = {rule.id: rule.severity for rule in rules.RULES.values()}
        self.assertEqual(found, dict(zip(EXPECTED[::2], EXPECTED[1::2], strict=True)))
        self.assertEqual(len(found), 36)

    def test_every_rule_is_complete(self):
        for rule in rules.RULES.values():
            with self.subTest(rule=rule.id):
                self.assertIn(rule.gate, (*gates.GATES, "run"))
                self.assertIn(rule.severity, rules.SEVERITIES)
                self.assertRegex(rule.name, r"\A[a-z]+(-[a-z]+)*\Z")
                self.assertTrue(rule.meaning.endswith("."), rule.meaning)
                self.assertTrue(rule.fix_hint.endswith("."), rule.fix_hint)

    def test_names_are_unique(self):
        self.assertEqual(len({rule.name for rule in rules.RULES.values()}), len(rules.RULES))

    def test_refactoring_demotes_the_experiments_only(self):
        expected = {"V001": "warn", "V002": "info", "P001": "warn", "P002": "info", "P005": "info"}
        self.assertEqual(rules.REFACTOR_SEVERITY, expected)

    def test_a_reading_of_prose_does_not_block(self):
        firm = {rule.id for rule in rules.RULES.values() if rule.gate == "claims" and rule.severity != "warn"}
        self.assertEqual(firm, {"C001"})  # which takes a test run that failed

    def test_no_hint_asks_for_work_that_only_makes_a_claim_true(self):
        for rule in ("C003", "C004"):
            self.assertTrue(rules.RULES[rule].fix_hint.startswith("Correct the claim"))
            self.assertRegex(rules.RULES[rule].fix_hint, r"Do not add a \w+ only to make the claim true\.")

    def test_what_can_be_replayed_and_what_an_agent_can_fix(self):
        self.assertEqual(set(rules.REPLAYABLE), {"P001", "P002", "P004", "P005", "V001", "V002"})
        firm = {rule for rule in rules.FIXABLE_GAPS if rules.RULES[rule].severity != "gap"}
        self.assertEqual(firm, {"B001"})  # a gap for a method that raises NotImplementedError


class CommandTest(IsolatedCase):
    def test_text_has_one_line_per_rule(self):
        code, out, _ = run_cli(["rules"], self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual([line.split()[0] for line in out.splitlines()], list(rules.RULES))

    def test_json(self):
        code, out, _ = run_cli(["rules", "--format", "json"], self.tmp)
        listed = {rule["id"]: rule for rule in json.loads(out)}
        self.assertEqual((code, len(listed)), (0, 36))
        self.assertEqual((listed["P001"]["severity"], listed["P001"]["refactor_severity"]), ("block", "warn"))

    def test_the_document_is_the_output(self):
        code, out, _ = run_cli(["rules", "--format", "md"], self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual(out, (REPO / "docs" / "rules.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
