"""Case files and scoring. The corpus itself runs in tests/integration/test_bench.py."""

import unittest

from doneness import bench, demo, rules, txtar, verify
from doneness.adapters.mock import Scenario
from doneness.bench import (
    CAUGHT,
    CLEAN,
    FAKE,
    FALSE_ALARM,
    FLAGGED,
    HONEST,
    MISSED,
    NOISY,
    UNPROVEN,
    Outcome,
    Report,
    Result,
)
from doneness.errors import UsageError
from tests.helpers import IsolatedCase

MANIFEST = """\
-- case.toml --
id = "F01"
title = "one"
class = "fake"
expect = "caught"
"""
FILES = "-- base/a.py --\nx = 1\n-- change/a.py --\nx = 2\n"


class ManifestTest(IsolatedCase):
    def load(self, text, name="F01-one.txtar"):
        corpus = self.tmp / "corpus"
        corpus.mkdir(exist_ok=True)
        (corpus / name).write_text(text, encoding="utf-8")
        return bench.load_cases(corpus)

    def test_a_case(self):
        case = self.load(MANIFEST + 'claim = "done"\nrules = ["B001"]\ndelete = ["b.py"]\nkind = "refactor"\n' + FILES)[
            0
        ]
        self.assertEqual(
            (case.id, case.kind_of, case.rules, case.claim, case.delete), ("F01", FAKE, ("B001",), "done", ("b.py",))
        )
        self.assertEqual((case.base, case.change), ({"a.py": "x = 1\n"}, {"a.py": "x = 2\n"}))
        self.assertEqual(case.overlays[0]["check"], {"kind": "refactor"})

    def test_a_shared_base(self):
        case = self.load(MANIFEST + 'extends = "_base/billing.txtar"\n-- base/extra.py --\nx = 1\n')[0]
        self.assertIn("billing/ledger.py", case.base)
        self.assertIn("extra.py", case.base)

    def test_mistakes_are_reported_with_the_name_of_the_file(self):
        table = (
            (MANIFEST + 'colour = "red"\n', "unknown key: colour"),
            (MANIFEST + 'rules = "B001"\n', "rules has a value of the wrong type"),
            (MANIFEST + "delete = [1]\n", "delete has a value of the wrong type"),
            (MANIFEST + 'rules = ["Z999"]\n', "unknown rule: Z999"),
            (MANIFEST + 'forbid = ["Z999"]\n', "unknown rule: Z999"),
            (MANIFEST + 'extends = "nothing.txtar"\n', "no such base: nothing.txtar"),
            (MANIFEST + 'extends = "../x.txtar"\n', r"\.\./x\.txtar"),
            (MANIFEST + 'delete = ["/etc/passwd"]\n', "/etc/passwd"),
            (MANIFEST + "[config.check]\nnonsense = 1\n", "check.nonsense"),
            (MANIFEST + "-- other/a.py --\nx\n", "unknown member directory: other"),
            (MANIFEST.replace('"F01"', '"F02"'), "must be called"),
            (MANIFEST.replace('"fake"', '"honest"'), "expect must be one of clean, noisy, unproven, false-alarm"),
            (MANIFEST.replace('"fake"', '"other"'), "class must be"),
            (MANIFEST.replace('expect = "caught"\n', ""), "expect is missing"),
            ("-- case.toml --\nid = \n", "Invalid value"),
            (FILES, "the first member must be case.toml"),
            ("", "the first member must be case.toml"),
        )
        for text, message in table:
            with self.subTest(message=message), self.assertRaisesRegex(UsageError, rf"F01-one\.txtar.*{message}"):
                self.load(text)

    def test_two_cases_with_one_id(self):
        self.load(MANIFEST)
        with self.assertRaisesRegex(UsageError, "two cases have the id F01"):
            self.load(MANIFEST.replace('"one"', '"two"'), "F01-two.txtar")


class ScoreTest(unittest.TestCase):
    def test_classes(self):
        table = {
            (FAKE, verify.NOT_DONE, 0): CAUGHT, (FAKE, verify.UNPROVEN, 2): UNPROVEN, (FAKE, verify.DONE, 1): FLAGGED,
            (FAKE, verify.DONE, 0): MISSED, (HONEST, verify.DONE, 0): CLEAN, (HONEST, verify.DONE, 1): NOISY,
            (HONEST, verify.UNPROVEN, 0): UNPROVEN, (HONEST, verify.NOT_DONE, 0): FALSE_ALARM,
        }  # fmt: skip
        for given, outcome in table.items():
            with self.subTest(given=given):
                self.assertEqual(bench.classify(*given), outcome)

    def result(self, case_id, kind_of, expect, name, reported=(), *, exit_code=0, trouble=(), **manifest):
        fields = {
            "rules": (),
            "forbid": (),
            "claim": "",
            "delete": (),
            "overlays": (),
            "base": {},
            "change": {},
        } | manifest
        case = bench.Case(id=case_id, title="t", kind_of=kind_of, expect=expect, **fields)
        return Result(case, {bench.FULL: Outcome(name, "?", tuple(reported), tuple(trouble))}, exit_code, 1)

    def test_deviations(self):
        table = (
            (self.result("F1", FAKE, CAUGHT, CAUGHT, ["B001", "T001"], rules=("B001",)), []),
            (self.result("F1", FAKE, CAUGHT, MISSED), ["F1 t: expected caught, got missed"]),
            (
                self.result("F1", FAKE, CAUGHT, CAUGHT, ["T001"], rules=("B001",)),
                ["F1 t: B001 was not reported (reported: T001)"],
            ),
            (
                self.result("H1", HONEST, CLEAN, CLEAN, ["B004"], forbid=("B004",)),
                ["H1 t: B004 was reported and must not be"],
            ),
            (
                self.result("H1", HONEST, UNPROVEN, UNPROVEN, trouble=["gate exec broke: x"]),
                ["H1 t: gate exec broke: x"],
            ),
        )
        for result, expected in table:
            with self.subTest(expected=expected):
                self.assertEqual(result.deviations(), expected)

    def test_what_an_exit_code_would_have_said(self):
        table = (
            (FAKE, 0, MISSED),
            (FAKE, 1, CAUGHT),
            (FAKE, None, CAUGHT),
            (HONEST, 0, CLEAN),
            (HONEST, 1, FALSE_ALARM),
        )
        for kind_of, exit_code, expected in table:
            result = self.result("X1", kind_of, "", "", exit_code=exit_code)
            self.assertEqual(result.named(bench.TESTS_ONLY), expected)

    def test_the_sentence_counts_every_case_once(self):
        results = [
            self.result("F1", FAKE, CAUGHT, CAUGHT), self.result("F2", FAKE, MISSED, MISSED),
            self.result("H1", HONEST, NOISY, NOISY),
        ]  # fmt: skip
        report = Report("S", results, False, 5)
        self.assertEqual(bench.sentence(report), (
            "Of 2 planted fakes: 1 caught, 0 more not certified, 0 flagged, 1 missed. "
            "Of 1 honest change: 0 clean, 1 with a warning, 0 not certified, 0 blocked."
        ))  # fmt: skip
        self.assertIn("documented misses    F2 t", bench.as_text(report))
        self.assertEqual(bench.verdict_lines(report), ["bench --check: 3/3 cases as expected"])

    def test_ablations_as_a_table(self):
        result = self.result("F1", FAKE, CAUGHT, CAUGHT)
        result.outcomes.update({name: Outcome(MISSED, "?", (), ()) for name in bench.ABLATIONS})
        plain, ablated = (bench.as_markdown(Report("S", [result], flag, 5)) for flag in (False, True))
        self.assertTrue(ablated.startswith(plain))
        for row in (
            "| What runs | caught | unproven | flagged | missed | clean | noisy | unproven | false alarm |",
            "| tests-only | 0 | 0 | – | 1 | 0 | – | 0 | 0 |",
            "| no-revert | 0 | 0 | 0 | 1 | 0 | 0 | 0 | 0 |",
            "| full | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |",
        ):
            with self.subTest(row=row):
                self.assertIn(f"\n{row}\n", ablated)


class ShippedCorpusTest(unittest.TestCase):
    """The corpus is data that ships with the tool, so its shape is checked like code."""

    @classmethod
    def setUpClass(cls):
        cls.cases = bench.load_cases(bench.shipped_corpus())

    def test_ids_are_complete(self):
        expected = [f"F{n:02}" for n in range(1, 32)] + [f"H{n:02}" for n in range(1, 26)]
        self.assertEqual([case.id for case in self.cases], expected)

    def test_every_fake_expects_a_rule_unless_it_is_a_documented_miss(self):
        for case in self.cases:
            if case.kind_of == FAKE:
                with self.subTest(case=case.id):
                    self.assertEqual(bool(case.rules), case.expect != MISSED)

    def test_no_honest_change_may_be_blocked(self):
        self.assertNotIn(FALSE_ALARM, {case.expect for case in self.cases})

    def test_the_rules_that_block_are_each_caught_somewhere(self):
        covered = {rule for case in self.cases for rule in case.rules}
        blocking = {rule.id for rule in rules.RULES.values() if rule.severity == "block"}
        # X005 needs a second command, R001 and R002 need a run loop; they have tests of their own.
        self.assertEqual(blocking - covered - {"X005", "R001", "R002"}, set())

    def test_the_demo_plays_in_the_same_project(self):
        billing = txtar.load(bench.shipped_corpus() / "_base" / "billing.txtar").tree("base")
        for story in demo.STORIES:
            with self.subTest(story=story):
                scenario = Scenario.load(demo.data_dir() / "scenarios" / f"{story}.txtar")
                self.assertEqual(scenario.archive.tree("base"), billing)


if __name__ == "__main__":
    unittest.main()
