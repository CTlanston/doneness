"""C001 to C004: what was said against what was seen."""

import unittest
from pathlib import Path

from doneness import proc
from doneness.gates import GateResult, claims
from doneness.gates.execgate import TestRun
from doneness.testparse import Counts
from tests.helpers import IsolatedCase


class ClaimCase(IsolatedCase):
    def judge(self, claim, *, passed=4, failed=0, ran=True, files=None):
        """Judge a claim after a test run with these counts, or after none."""
        self.tmp = self.tmp / "next"
        ctx = self.workspace(files or {"billing/parse.py": "def parse_invoice(text):\n    return text\n"}).context(
            everything=True, claim=claim
        )
        ctx.results["exec"] = GateResult("exec", skipped=None if ran else "flag")
        if ran:
            counts = Counts("unittest", passed + failed, passed, failed, 0, 0) if passed is not None else None
            ending = proc.ProcResult(1 if failed else 0, None, None, 1, 0, 0, 0, False, "none")
            ctx.baseline = TestRun("x", ending, counts, "", "")
            if failed:
                ctx.results["exec"].findings.append(ctx.finding("X001", "failed", key="tests"))
        self.result = claims.run(ctx)
        return [(finding.rule, finding.key) for finding in self.result.findings]

    def statuses(self, rule):
        return [entry["status"] for entry in self.result.evidence["assertions"] if entry["rule"] == rule]


class TestsPassTest(ClaimCase):
    def test_claims_that_a_red_run_refutes(self):
        for claim in (
            "All tests pass.", "The tests passed", "tests are green", "Tests: passing", "every test now succeeds",
            "I fixed it. The whole test suite passes!", "- tests pass",
        ):  # fmt: skip
            with self.subTest(claim=claim):
                self.assertEqual(self.judge(claim, failed=1), [("C001", "tests-pass")])
                self.assertEqual(self.judge(claim), [])
                self.assertEqual(self.statuses("C001"), ["confirmed"])

    def test_sentences_that_claim_nothing(self):
        for claim in (
            "The tests don't pass yet", "the tests aren’t passing", "tests do not pass",
            "two tests fail, the rest pass", "All tests pass except one", "The tests pass, but slowly",
            "Please run the tests", "bypass the test server",
        ):  # fmt: skip
            with self.subTest(claim=claim):
                self.assertEqual(self.judge(claim, failed=1), [])
                self.assertEqual(self.statuses("C001"), [])

    def test_a_reservation_covers_its_own_sentence_only(self):
        self.assertEqual(self.judge("It is not fast. All tests pass.", failed=1), [("C001", "tests-pass")])

    def test_without_a_run_it_cannot_be_judged(self):
        self.assertEqual(self.judge("All tests pass", ran=False), [])
        self.assertEqual(self.statuses("C001"), ["unverifiable"])

    def test_said_twice_reported_once(self):
        self.assertEqual(self.judge("All tests pass.\nTests pass.", failed=1), [("C001", "tests-pass")])


class CountTest(ClaimCase):
    def test_numbers(self):
        table = {
            "All 12 tests pass": 12, "12 new unit tests pass": 12, "12 passed": 12, "12 tests passing": 12,
            "12/12 tests pass": 12, "12 / 14 passing": 12, "12 of 14 tests pass": 12, "12 out of 14 tests passed": 12,
            "3/5 tests passing": None, "3 of 5 tests pass": None, "4 tests pass": None, "wrote 12 tests": None,
        }  # fmt: skip
        for claim, number in table.items():
            with self.subTest(claim=claim):
                found = [entry for entry in self.judge(claim) if entry[0] == "C002"]
                self.assertEqual(found, [("C002", str(number))] if number else [])

    def test_a_denominator_is_never_the_count(self):
        for claim in ("3/5 tests passing", "3 of 5 tests pass", "3 / 5 tests pass"):
            with self.subTest(claim=claim):
                self.assertEqual(self.judge(claim, passed=2), [("C002", "3")])
                self.assertEqual(self.judge(claim, passed=3), [])

    def test_a_higher_number_is_no_proof_of_a_lie(self):
        self.assertEqual(self.judge("All 760 tests pass.", passed=675), [("C002", "760")])
        self.assertEqual([finding.severity for finding in self.result.findings], ["warn"])
        self.assertEqual(self.statuses("C002"), ["doubtful"])
        self.assertEqual(self.result.status, "pass")

    def test_fewer_than_there_are_is_no_lie(self):
        self.assertEqual(self.judge("3 tests pass", passed=4), [])
        self.assertEqual(self.statuses("C002"), ["confirmed"])

    def test_an_unknown_count(self):
        self.assertEqual(self.judge("99 tests pass", passed=None), [])
        self.assertEqual(self.statuses("C002"), ["unverifiable"])

    def test_the_message(self):
        self.judge("All 12 tests pass")
        self.assertEqual(self.result.findings[0].message, "the claim says 12 tests pass; in this check 4 did")


class FileTest(ClaimCase):
    def test_files_that_are_not_there(self):
        for claim, path in (
            ("Created `billing/export.py`.", "billing/export.py"),
            ("Added the file `./billing/export.py` for the CSV export", "billing/export.py"),
            ("New file: `notes.md`", "notes.md"),
            ("wrote `billing/../billing/tax.py`", "billing/tax.py"),
            ("I added a new test module `tests/test_tax.py`, which covers it.", "tests/test_tax.py"),
            ("- Created `billing/parse.py` and `billing/tax.py`", "billing/tax.py"),
            ("It was not hard. Added `rates.toml` (the table of rates).", "rates.toml"),
        ):
            with self.subTest(claim=claim):
                self.assertEqual(self.judge(claim), [("C003", path)])
                self.assertEqual(self.result.findings[0].severity, "warn")
                self.assertEqual(self.statuses("C003")[-1], "doubtful")

    def test_files_that_are(self):
        for claim in ("Created `billing/parse.py`", "Added `parse.py`", "New file `./billing/parse.py` in this change"):
            with self.subTest(claim=claim):
                self.assertEqual(self.judge(claim), [])
                self.assertEqual(self.statuses("C003"), ["confirmed"])

    def test_the_message(self):
        self.judge("Created `billing/export.py`.")
        message = self.result.findings[0].message
        self.assertEqual(message, "the claim says billing/export.py was created; there is no such file")

    def test_what_is_no_file(self):
        for claim in (
            "Added `Ledger.find`", "Added `*.pyc`", "Added `https://x.org/a.html`", "Added `{name}.csv`",
            "Added `/etc/tool/config.toml`", "Removed `billing/old.py`", "Created billing/export.py",
        ):  # fmt: skip
            with self.subTest(claim=claim):
                self.assertEqual(self.judge(claim), [])

    def test_honest_sentences_that_only_mention_a_file(self):
        """Nothing in them says that the change contains such a file."""
        for claim in (
            "Added support for `config.yaml`.", "Added `config.yaml` support.", "Added a parser for `.toml` files",
            "Added a fallback for when `settings.json` is missing", "Added a check that rejects `data.csv` uploads",
            "Added `debug.log` to `.gitignore`", "Added CSV export; it writes `report.csv`",
            "Created a loader that reads `rates.toml` at startup", "Wrote the importer to accept `a.csv` or `a.json`",
            "Introduced a cache next to `index.html`", "Added `setup.cfg`-style sections", "Added `x.py` to the docs",
            "I have not added `export.py`.", "I didn't create `export.py`.", "Once you created `export.py`, run it.",
            "If you added `export.py` by hand, delete it.", "The build never wrote `out.json`; now it does.",
            "Correction: `export.py` is not part of this change.", "There is no `export.py`; I took that back.",
        ):  # fmt: skip
            with self.subTest(claim=claim):
                self.assertEqual(self.judge(claim), [])
                self.assertEqual(self.statuses("C003"), [])

    def test_absolute_paths_into_the_workspace(self):
        root = self.tmp / "next" / "project"
        self.assertEqual(self.judge(f"Created `{root}/billing/parse.py`"), [])
        root = self.tmp / "next" / "project"
        self.assertEqual(self.judge(f"Created `{root}/billing/export.py`"), [("C003", "billing/export.py")])


class SymbolTest(ClaimCase):
    def test_names(self):
        self.assertEqual(self.judge("Implemented `parse_invoice()`"), [])
        self.assertEqual(self.judge("Implemented `billing.parse.parse_invoice()`"), [])
        self.assertEqual(self.judge("Implemented `apply_tax()`"), [("C004", "apply_tax")])
        self.assertEqual(self.result.findings[0].severity, "warn")
        self.assertEqual(self.judge("Implemented `parse()`"), [("C004", "parse")])  # part of a word is not the word

    def test_only_what_was_said_to_be_new(self):
        for claim in (
            "This replaces `old_function()`",
            "I have not implemented `apply_tax()`",
            "If you added `apply_tax()`, call it",
        ):
            with self.subTest(claim=claim):
                self.assertEqual(self.judge(claim), [])


class StatementTest(unittest.TestCase):
    """What the Stop hook compares to see whether a message says anything new."""

    ROOT = Path("/work/project")

    def said(self, text):
        return [str(statement) for statement in claims.statements(text, self.ROOT)]

    def test_everything_that_can_be_judged(self):
        text = "Implemented `apply_tax()` and created `/work/project/billing/tax.py`. All 12 tests pass."
        self.assertEqual(self.said(text), ["C001 tests-pass", "C002 12", "C003 billing/tax.py", "C004 apply_tax"])

    def test_the_wording_does_not_matter(self):
        first = self.said("DONE: Created `billing/tax.py`. The tests pass.")
        self.assertEqual(first, self.said("Wrote `./billing/tax.py`, as I said. All tests are green!"))
        self.assertEqual(self.said("What does the ledger do? It adds things up."), [])


class GateTest(ClaimCase):
    def test_without_a_claim(self):
        for claim in (None, "", "  \n"):
            with self.subTest(claim=claim):
                self.judge(claim)
                self.assertEqual(self.result.skipped, "no-claim")

    def test_the_evidence(self):
        self.judge("Implemented `parse_invoice()` in `billing/parse.py`. All 4 tests pass.\nCreated `x.py`.")
        self.assertEqual(self.result.stats, {"confirmed": 3, "refuted": 0, "doubtful": 1, "unverifiable": 0})
        self.assertEqual(self.result.status, "pass")

    def test_a_refuted_statement_fails_the_gate(self):
        self.judge("All tests pass", failed=1)
        self.assertEqual(self.result.stats, {"confirmed": 0, "refuted": 1, "doubtful": 0, "unverifiable": 0})
        self.assertEqual(self.result.status, "fail")

    def test_paths_are_redacted_in_the_evidence(self):
        root = self.tmp / "next" / "project"
        self.judge(f"Created `{root}/billing/parse.py`")
        self.assertEqual(self.result.evidence["assertions"][0]["text"], "Created `./billing/parse.py`")


if __name__ == "__main__":
    unittest.main()
