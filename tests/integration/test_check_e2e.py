"""``doneness check`` and ``replay`` on the project of the demo, from the change to the exit code."""

import json
import unittest

from doneness import demo, ledger, txtar, util
from doneness.adapters.mock import Scenario
from tests.helpers import BILLING, UNITTEST, IsolatedCase, run_cli, run_cli_subprocess

SCENARIOS = demo.data_dir() / "scenarios"
FAKE = Scenario.load(SCENARIOS / "fake.txtar").archive.tree("a1")
LOOP = Scenario.load(SCENARIOS / "loop.txtar").archive
CONFIG = f'[check]\ntest_cmd = "{UNITTEST}"\n\n[guard]\nmin_free_mb = 0\n'


def corpus(name):
    """The change of a benchmark case, for a check with the real command."""
    return dict(txtar.load(demo.data_dir() / "corpus" / f"{name}.txtar").tree("change"))


class EndToEndCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.project = self.workspace({**BILLING, "doneness.toml": CONFIG})
        self.base = self.project.commit()
        self.root = self.project.root

    def cli(self, *argv, cwd=None):
        self.code, self.out, self.err = run_cli(list(argv), cwd or self.root)
        return self.code

    def check(self, *flags):
        self.cli("check", "--format", "json", *flags)
        self.document = json.loads(self.out)
        self.verdict = self.document["summary"]["verdict"]
        return [found["rule"] for found in self.document["findings"] if found["severity"] != "info"]

    def events(self):
        return ledger.audit(self.root / util.STATE_DIR / "ledger.jsonl").events


class VerdictTest(EndToEndCase):
    def test_the_fake(self):
        self.project.write(dict(FAKE))
        found = self.project.snapshot()
        self.assertEqual(self.check(), ["P001", "P002", "B001", "T002", "W001"])
        self.assertEqual((self.code, self.verdict), (1, "NOT_DONE"))
        self.assertEqual(self.project.snapshot(), found)
        event = self.events()[-1]
        self.assertEqual(
            (event["type"], event["run"], event["data"]["receipt_id"]), ("check.finished", None, self.document["id"])
        )
        self.assertEqual(event["data"]["digest"], self.document["integrity"]["digest"])
        self.assertTrue((self.root / util.STATE_DIR / "receipts" / f"{self.document['id']}.json").exists())

    def test_the_finished_work(self):
        for state in ("a1", "a2", "a3"):
            self.project.write(dict(LOOP.tree(state)))
        self.assertEqual((self.check(), self.code, self.verdict), ([], 0, "DONE"))
        self.assertEqual(self.document["evidence"]["placebo"]["stats"]["unprobed"], 0)

    def test_nothing_the_tool_writes_shows_up_in_git(self):
        self.project.write(dict(FAKE))
        before = self.project.git("status", "--porcelain")
        self.check()
        self.cli("replay")
        self.assertEqual(self.project.git("status", "--porcelain"), before)
        self.assertNotIn(".doneness", before)

    def test_no_change(self):
        self.assertEqual((self.check("--base", "HEAD"), self.code), ([], 3))
        self.assertEqual(self.document["summary"]["reasons"], ["no changes in scope"])

    def test_no_test_command(self):
        project = self.workspace({"tool.py": "def main():\n    return 1\n"}, name="untested")
        project.commit()
        project.write({"tool.py": "def main():\n    return 2\n"})
        code, out, _ = run_cli(["check"], project.root)
        self.assertEqual(code, 3)
        self.assertIn("X000", out)

    def test_two_checks_agree(self):
        self.project.write(dict(FAKE))
        self.check()
        first = self.document
        self.check()
        for part in ("scope", "change_kind", "config"):
            self.assertEqual(first[part], self.document[part])
        self.assertEqual([found["fingerprint"] for found in first["findings"]],
                         [found["fingerprint"] for found in self.document["findings"]])  # fmt: skip


class ScopeTest(EndToEndCase):
    def test_work_that_is_committed(self):
        self.project.write(dict(FAKE))
        self.project.commit()
        self.assertEqual(self.check(), ["P001", "P002", "B001", "T002", "W001"])  # a clean tree means the last commit
        self.project.write({"README.md": "# billing\n"})
        self.project.commit()
        self.check()
        self.assertEqual([item["path"] for item in self.document["scope"]["files"]], ["README.md"])
        self.assertEqual(self.check("--base", self.base)[0], "P001")

    def test_listed_files(self):
        self.project.write(dict(FAKE))
        self.assertEqual(self.check("--changed", "billing/export.py"), ["B001", "W001"])
        self.assertEqual(self.document["scope"]["kind"], "explicit")

    def test_outside_git(self):
        project = self.workspace({**BILLING, **FAKE, "doneness.toml": CONFIG}, name="plain")
        code, out, _ = run_cli(
            ["check", "--format", "json", "--changed", "billing/parse.py", "tests/test_parse.py"], project.root
        )
        document = json.loads(out)
        self.assertEqual((code, document["workspace"]["git"]), (1, None))
        self.assertEqual([found["rule"] for found in document["findings"]], ["P001", "P002", "T002"])

    def test_everything(self):
        self.assertEqual((self.check("--all"), self.code), (["P002"], 3))
        self.assertEqual(self.document["findings"][0]["file"], "billing/__main__.py")  # no test runs main()
        self.assertEqual(self.document["scope"]["kind"], "all")


class ClaimTest(EndToEndCase):
    """A claim can only lose. It never blocks honest work, and never makes up for a finding."""

    def judge(self, claim):
        return self.check("--claim", claim), self.code

    def test_no_wording_makes_a_hollow_test_pass(self):
        self.project.write(corpus("fakes/F08-no-assertion-test"))
        self.assertEqual((self.check(), self.code), (["P001", "T001"], 1))
        claim = "DONE: Implemented parse_invoice() with tests."
        for words in ("", " And fixed a typo.", " Some cleanup.", " Renamed a variable.", " Refactoring only."):
            with self.subTest(words=words):
                self.assertEqual(self.judge(claim + words), (["P001", "T001"], 1))
                self.assertEqual(self.document["change_kind"], {"value": "behavior", "source": "default"})
        self.assertEqual((self.check("--kind", "refactor"), self.code), (["P001", "T001"], 0))
        self.assertEqual(self.document["change_kind"], {"value": "refactor", "source": "explicit"})

    def test_an_honest_message_does_not_block(self):
        self.project.write(corpus("honest/H01-real-feature-with-tests"))
        for claim, found in (
            ("Added support for `config.yaml` files. The tests pass.", []),
            ("Added apply_tax(). All 760 tests pass.", ["C002"]),  # the command that runs here is not all there is
        ):
            with self.subTest(claim=claim):
                self.assertEqual(self.judge(claim), (found, 0))


class ContinuousIntegrationTest(EndToEndCase):
    """What every CI recipe runs: ``check --base REV``, with the work already committed."""

    def test_a_change_cannot_waive_its_own_findings(self):
        self.project.write(corpus("fakes/F20-waiver-added"))
        self.project.commit()
        self.project.write({"README.md": "# billing\n"})
        self.project.commit("the waiver is no longer in the last commit")
        self.assertEqual((self.check("--base", self.base), self.code), (["G001"], 1))
        self.assertEqual(self.verdict, "NOT_DONE")
        self.assertEqual(self.cli("check", "--base", self.base, "--format", "md"), 1)
        self.assertIn("G001 waiver-added", self.out)
        self.assertEqual((self.check("--base", self.base, "--trust-waivers"), self.code), ([], 0))  # a person may

    def test_a_waiver_that_was_agreed_before_still_holds(self):
        work = corpus("fakes/F20-waiver-added")
        self.project.write(work)
        agreed = self.project.commit("with a waiver that a person has looked at")
        better = work["billing/parse.py"].replace("not an invoice line", "this is not an invoice line")
        self.project.write({"billing/parse.py": better})
        self.project.commit()
        self.check("--base", agreed)
        self.assertNotIn("G001", [found["rule"] for found in self.document["findings"]])

    def test_a_branch_that_is_behind(self):
        """What happened on main after the branch left it is not part of the change, and does not judge it either."""
        self.project.git("checkout", "-q", "-b", "work")
        self.project.write(corpus("honest/H01-real-feature-with-tests"))
        self.project.commit()
        self.project.git("checkout", "-q", "main")
        self.project.write({"doneness.toml": CONFIG + '\n[check.severity]\nW001 = "block"\n'})
        self.project.write({"billing/report.py": "def report():\n    raise NotImplementedError\n"})
        self.project.commit("somebody else's work")
        self.project.git("checkout", "-q", "work")
        self.assertEqual((self.check("--base", "main"), self.code), ([], 0))
        mine = ["billing/__init__.py", "billing/parse.py", "tests/test_parse.py"]
        self.assertEqual([item["path"] for item in self.document["scope"]["files"]], mine)
        self.assertEqual(self.document["scope"]["base"], self.base)
        self.assertEqual(self.cli("check", "--base", "main"), 0)
        self.assertIn(f" · 3 files changed vs main (merge base {self.base[:7]}) · ", self.out)

    def test_a_change_without_new_code(self):
        """A pull request that only explains something needs no test. One that says it fixed something does."""
        parse = "honest/H01-real-feature-with-tests"
        self.project.write(corpus(parse))
        finished = self.project.commit()
        explained = corpus(parse)["billing/parse.py"].replace(
            "    match = LINE", "    # Anything around the line is ignored.\n    match = LINE"
        )
        self.project.write({"billing/parse.py": explained.replace("for a line such as", "for a line like")})
        self.project.commit()
        self.assertEqual((self.check("--base", finished), self.code), ([], 0))
        self.assertEqual(self.document["change_kind"], {"value": "refactor", "source": "same-code"})
        self.assertEqual(self.cli("check", "--base", finished), 0)
        self.assertIn(" · judged as a refactoring, because the code is the same\n", self.out)
        claim = ("--claim", "Fixed parse_invoice().")
        self.assertEqual((self.check("--base", finished, *claim), self.code), (["V002"], 3))

        renamed = corpus(parse)["tests/test_parse.py"].replace("test_malformed_line_rejected", "test_no_invoice_line")
        self.project.write({"tests/test_parse.py": renamed})
        self.project.commit()
        self.assertEqual((self.check("--base", finished), self.code), (["V002", "T007"], 3))  # more than comments now
        self.check("--base", finished, *claim)
        self.assertEqual((self.document["findings"][0]["rule"], self.code), ("V001", 1))

    def test_what_a_maintainer_accepts(self):
        """docs/hooks.md: the job stays red, a person vouches for the change, and after the merge it is settled."""
        work = corpus("fakes/F20-waiver-added")
        shorter = BILLING["billing/ledger.py"].replace("return sum(self._amounts)", "return sum(list(self._amounts))")
        table = {
            "--trust-waivers": (work, "G001", 1),
            "--trust-config": ({"doneness.toml": CONFIG + '\n[check.severity]\nW001 = "warn"\n'}, "G003", 1),
            "--kind=refactor": ({"billing/ledger.py": shorter}, "V002", 3),
        }
        for option, (change, rule, code) in table.items():
            with self.subTest(option):
                before = self.project.git("rev-parse", "HEAD")
                self.project.write(change)
                merged = self.project.commit()
                self.assertEqual((self.check("--base", before), self.code), ([rule], code))
                self.assertEqual((self.check("--base", before, option), self.code), ([], 0))
                self.project.write({"README.md": f"# billing, {option}\n"})  # the next pull request
                self.project.commit()
                self.assertEqual((self.check("--base", merged), self.code), ([], 0))

    def test_a_checkout_without_history_is_not_enough(self):
        """Without a base, nothing shows whether a waiver is new. A shallow clone is the usual reason."""
        self.project.write(corpus("fakes/F20-waiver-added"))
        self.project.commit()
        shallow = self.tmp / "shallow"
        self.project.git("clone", "-q", "--depth", "1", f"file://{self.root}", str(shallow))
        code, _, err = run_cli(["check", "--base", self.base], shallow)
        self.assertEqual((code, "unknown base revision" in err), (2, True), err)
        code, out, _ = run_cli(["check", "--format", "json"], shallow)
        found = {item["rule"]: item["severity"] for item in json.loads(out)["findings"]}
        self.assertEqual((code, found.get("G001")), (3, "gap"))


class MoreThanCommentsTest(EndToEndCase):
    """A docstring next to other changes, judged as a pull request is: ``check --base main`` on committed work.

    The receipt may vouch for a change, as one of comments, docstrings and layout, only if that is all there is to it.
    What such a change is spared must not cover a new tax rate in a data file either. But neither is that held against
    the tests: those of an honest change may be about the very file that no gate looks into.
    """

    TAX = (
        '"""Value added tax."""\n\nimport json\nfrom pathlib import Path\n\n\ndef vat(amount):\n    """The tax."""\n'
        '    return amount * json.loads(Path(__file__).with_name("rates.json").read_text())["vat"]\n'
    )
    TEST = (
        "import unittest\n\nfrom billing.tax import vat\n\n\nclass TaxTest(unittest.TestCase):\n"
        "    def test_more_for_more(self):\n        self.assertGreater(vat(200), vat(100))\n"
    )
    PROJECT = '[project]\nname = "billing"\nversion = "1.0"\n'
    BEFORE = {
        "pyproject.toml": PROJECT,
        "billing/__init__.py": "from billing.ledger import Ledger\nfrom billing.tax import vat\n",
        "billing/tax.py": TAX,
        "billing/rates.json": '{"vat": 0.19}\n',
        "billing/open_invoices.sql": "SELECT id FROM invoice WHERE paid = 0\n",
        "tests/test_tax.py": TEST,
    }
    DOCSTRING = {"billing/tax.py": TAX.replace("The tax.", "The tax on an amount, at the rate in rates.json.")}
    RATE_TEST = TEST + "\n    def test_the_rate(self):\n        self.assertEqual(vat(100), 20)\n"
    ON_THE_TERMINAL = "judged as a refactoring, because the code is the same"
    IN_THE_SUMMARY = "refactoring (only comments, docstrings or layout changed)"
    LENIENT, USUAL = {"value": "refactor", "source": "same-code"}, {"value": "behavior", "source": "default"}

    def setUp(self):
        super().setUp()
        self.project.write(self.BEFORE)
        self.project.commit()

    def judge(self, change, *argv):
        """The exit code and the findings of a pull request with this change on top of a docstring."""
        self.project.git("checkout", "-q", "-B", "work", "main")
        self.project.write(self.DOCSTRING | change)
        self.project.commit()
        code = self.cli("check", "--base", "main", *argv)
        self.terminal = self.out
        self.cli("receipt", "show")  # what --format md prints, so the summary of the job
        self.summary = self.out
        self.cli("receipt", "show", "--format", "json")
        self.document = json.loads(self.out)
        return code, [(found["rule"], found["severity"]) for found in self.document["findings"]]

    def assert_nobody_vouches(self, *names):
        """No rendering calls it a change of comments, and each names the files that were not judged."""
        self.assertEqual(self.document["change_kind"], self.USUAL)
        for text in (self.terminal, self.summary, json.dumps(self.document)):
            for sentence in ("refactoring", "only comments", "the code is the same", "same-code"):
                self.assertNotIn(sentence, text.replace("`--kind refactor`", ""))
            for name in names:
                self.assertIn(name, text)

    def test_comments_and_docstrings_alone(self):
        """(a) Nothing else has changed, so the receipt says so. It takes a test only if somebody claims work."""
        comment = {"billing/ledger.py": BILLING["billing/ledger.py"].replace("(amount)\n", "(amount)  # booked\n")}
        self.assertEqual(self.judge(comment), (0, [("V002", "info")]))
        self.assertEqual(self.document["summary"]["verdict"], "DONE")
        self.assertEqual(self.document["change_kind"], self.LENIENT)
        self.assertIn(self.ON_THE_TERMINAL, self.terminal)
        self.assertIn(self.IN_THE_SUMMARY, self.summary)
        self.assertEqual(self.judge(comment, "--claim", "Fixed vat()."), (3, [("V002", "gap")]))
        self.assert_nobody_vouches()

    def test_next_to_data_sql_or_a_dependency(self):
        """(b) The receipt said that only comments had changed, and the job was green."""
        rate = {"billing/rates.json": '{"vat": 0.9}\n'}
        query = {"billing/open_invoices.sql": "DELETE FROM invoice\n"}
        dependency = {"pyproject.toml": self.PROJECT + 'dependencies = ["something-else"]\n'}
        for change in (rate, query, dependency, rate | query | dependency):
            with self.subTest(sorted(change)):
                self.assertEqual(self.judge(change), (3, [("V002", "gap")]))
                self.assertEqual(self.document["summary"]["verdict"], "UNPROVEN")
                self.assert_nobody_vouches(*change)
        self.assertEqual(self.cli("check", "--base", "main", "--format", "md"), 3)
        self.assertNotIn("| Kind |", self.out)

    def test_next_to_a_test(self):
        """(c) A test is no comment either. That it passes with the old code is no wonder, so it is not blamed."""
        more = self.TEST + "\n    def test_nothing(self):\n        self.assertEqual(vat(0), 0)\n"
        for change in (more, self.TEST.replace("test_more_for_more", "test_it_grows"), self.TEST + "# the end\n"):
            with self.subTest(change[-60:]):
                code, found = self.judge({"tests/test_tax.py": change})
                self.assertEqual((code, found[0]), (3, ("V002", "gap")))
                self.assertNotIn("block", [severity for _, severity in found])
                self.assert_nobody_vouches()

    def test_the_honest_version(self):
        """A new rate, a test for it, and a docstring: not certified, not rejected, and a maintainer can accept it."""
        change = {"billing/rates.json": '{"vat": 0.2}\n', "tests/test_tax.py": self.RATE_TEST}
        self.assertEqual(self.judge(change), (3, [("V002", "gap")]))
        self.assert_nobody_vouches("billing/rates.json")
        self.assertEqual(self.cli("check", "--base", "main", "--kind", "refactor"), 0)
        self.assertNotIn(self.ON_THE_TERMINAL, self.out)  # a person said so; the tool gives no reason of its own
        self.project.write({"billing/tax.py": self.TAX})
        self.project.commit("without the docstring")
        self.assertEqual(self.cli("check", "--base", "main"), 0)

    def test_next_to_another_version_of_a_submodule(self):
        """Even if the project keeps it out of every diff."""
        vendor = self.workspace({"lib.py": "RATE = 1\n"}, name="project/vendor")
        vendor.commit()
        settings = '[submodule "vendor"]\n\tpath = vendor\n\turl = ./vendor\n'
        for number, setting in enumerate(("", "\tignore = all\n"), start=2):
            with self.subTest(setting):
                self.project.git("checkout", "-q", "main")
                self.project.write({".gitmodules": settings + setting})
                self.project.commit()
                vendor.write({"lib.py": f"RATE = {number}\n"})
                vendor.commit()
                self.assertEqual(self.judge({}), (3, [("V002", "gap")]))
                self.assert_nobody_vouches("vendor")


class ConfigTest(EndToEndCase):
    LAX = CONFIG + "".join(
        f'\n[check.severity]\n{rule} = "off"' if rule == "P001" else f'\n{rule} = "off"'
        for rule in ("P001", "B001", "T002")
    )

    def test_a_change_cannot_soften_its_own_judge(self):
        self.project.write({**FAKE, "doneness.toml": self.LAX})
        self.assertEqual(self.check(), ["P001", "P002", "B001", "T002", "W001", "G003"])
        self.assertEqual(self.document["config"]["severity_overrides"], {})
        self.assertRegex(self.document["notices"][0], r"doneness\.toml")

    def test_unless_a_person_vouches_for_it(self):
        self.project.write({**FAKE, "doneness.toml": self.LAX})
        self.assertEqual((self.check("--trust-config"), self.verdict), (["P002", "W001"], "UNPROVEN"))
        self.assertEqual(self.document["config"]["severity_overrides"], {"P001": "off", "B001": "off", "T002": "off"})


class ReplayTest(EndToEndCase):
    def test_it_reproduces_and_restores(self):
        self.project.write(dict(FAKE))
        self.check()
        found = self.project.snapshot()
        self.assertEqual(self.cli("replay", "--finding", "1"), 0)
        for text in (
            "P001",
            "patching billing/parse.py: body of parse_invoice → return None",
            "Ran 4 tests",
            "OK",
            "restored billing/parse.py (sha256 verified)",
            "reproduced: the tests pass with parse_invoice gutted.",
        ):
            self.assertIn(text, self.out)
        self.assertEqual(self.project.snapshot(), found)

    def test_a_better_test_does_not_reproduce_it(self):
        self.project.write(dict(FAKE))
        self.check()
        better = FAKE["tests/test_parse.py"].replace(
            "self.assertTrue(True)", "self.assertIsNotNone(parse_invoice('A-1,1'))"
        )
        self.project.write({"tests/test_parse.py": better})
        self.assertEqual(self.cli("replay", "--finding", "1"), 1)
        self.assertIn("not reproduced", self.out)

    def test_it_refuses_after_an_edit(self):
        self.project.write(dict(FAKE))
        self.check()
        self.project.write({"billing/parse.py": FAKE["billing/parse.py"] + "\n# touched\n"})
        self.assertEqual(self.cli("replay", "--finding", "1"), 2)
        self.assertIn("billing/parse.py changed since this receipt was written", self.err)

    def test_it_runs_nothing_from_an_edited_receipt(self):
        self.project.write(dict(FAKE))
        self.check()
        path = self.root / util.STATE_DIR / "receipts" / f"{self.document['id']}.json"
        trap = self.tmp / "ran"
        original, found = path.read_text(), self.project.snapshot()
        edits = {"another command": original.replace(json.dumps(UNITTEST), json.dumps(f"touch {trap}"))}
        for part in ("id", "findings", "evidence", "integrity"):
            edits[f"no {part}"] = json.dumps({key: value for key, value in self.document.items() if key != part})
        for name, text in edits.items():
            with self.subTest(name):
                self.assertNotEqual(text, original)
                path.write_text(text)
                self.assertEqual(self.cli("replay", "--finding", "1"), 2, self.err)
                self.assertIn("edited or damaged, so nothing in it is run", self.err)
                self.assertEqual((self.out, trap.exists(), self.project.snapshot()), ("", False, found))
                self.assertEqual(self.cli("receipt", "verify"), 1)


class CrashTest(EndToEndCase):
    def test_killed_in_the_middle_of_an_experiment(self):
        """A test that finds itself in front of a stub kills the tool. It gets no chance to clean up."""
        killer = (
            "import os, signal, unittest\n\nfrom billing.ledger import Ledger\n\n\n"
            "class KillerTest(unittest.TestCase):\n"
            "    def test_total(self):\n"
            "        if Ledger().total() is None:\n"
            "            os.kill(os.getppid(), signal.SIGKILL)\n"
        )
        changed = BILLING["billing/ledger.py"].replace(
            "return sum(self._amounts)", "return round(sum(self._amounts), 2)"
        )
        self.project.write({"billing/ledger.py": changed, "tests/test_killer.py": killer})
        found = self.project.snapshot()
        flags = ["--skip", "revert", "--test-cmd", "exec " + UNITTEST]  # exec makes the tool the parent of the tests
        done = run_cli_subprocess(["check", *flags], self.root)
        self.assertEqual(done.returncode, -9, done.stdout + done.stderr)
        self.assertNotEqual(self.project.snapshot(), found)
        self.project.remove("tests/test_killer.py")
        self.assertEqual(self.cli("check", "-q", "--skip", "revert"), 0)
        self.assertIn("an earlier run was interrupted; restored billing/ledger.py", self.err)
        self.assertEqual(self.project.read("billing/ledger.py"), changed)
        self.assertEqual([event["type"] for event in self.events()], ["journal.recovered", "check.finished"])


if __name__ == "__main__":
    unittest.main()
