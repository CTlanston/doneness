"""Receipts: complete, tamper-evident, free of private detail, and replayable."""

import copy
import io
import json
import re
import unittest
from pathlib import Path

from doneness import config, demo, receipt, rules, util, verify
from doneness.adapters.mock import Scenario
from doneness.errors import UsageError
from doneness.gates import Claim
from tests.helpers import IsolatedCase, run_cli

FAKE = Scenario.load(demo.data_dir() / "scenarios" / "fake.txtar")
CLAIM = "DONE: Implemented parse_invoice(), apply_tax() and export_csv(). All 4 tests pass."

FIELDS = {
    "": "schema id created_at tool workspace scope change_kind claim config gates evidence findings notices summary "
        "integrity",
    "tool": "name version python platform",
    "workspace": "name git",
    "workspace.git": "head branch dirty",
    "scope": "kind resolution summary base files functions",
    "scope.files.0": "path status role lang changed_lines sha256",
    "change_kind": "value source",
    "claim": "source sha256 excerpt assertions",
    "claim.assertions.0": "rule text status",
    "config": "test_cmd strict severity_overrides source sha256",
    "gates.0": "gate status duration_ms skipped_reason error stats",
    "evidence": "exec revert placebo",
    "evidence.exec": "cmd exit_code killed duration_ms peak_rss_kb tests output_sha256 output_tail sampler",
    "evidence.exec.tests": "runner total passed failed errors skipped",
    "evidence.revert": "base reverted skipped exit_code killed tests duration_ms",
    "evidence.placebo": "cmd fail_fast probes waived stats",
    "evidence.placebo.probes.0": "file symbol line kind span file_sha256 result named_in_tests runs",
    "evidence.placebo.stats": "candidates probed verified hollow unobserved one_sided untested unprobed runs "
        "duration_ms",
    "findings.0": "rule gate severity file line symbol message evidence fingerprint waived",
    "summary": "verdict reasons block gap warn info waived test_runs duration_ms",
    "integrity": "algo digest",
}  # fmt: skip


def at(document, path):
    for part in filter(None, path.split(".")):
        document = document[int(part)] if part.isdigit() else document[part]
    return document


def values(document):
    if isinstance(document, dict):
        for item in document.values():
            yield from values(item)
    elif isinstance(document, list):
        for item in document:
            yield from values(item)
    else:
        yield document


class ReceiptCase(IsolatedCase):
    """Looks at one check of the project of the first demo story. The check is made once for all these tests."""

    @classmethod
    def issue_once(cls):
        holder = ReceiptCase()
        holder.setUp()
        unittest.addModuleCleanup(holder.doCleanups)
        project = holder.workspace(dict(FAKE.archive.tree("base")))
        project.commit()
        project.write(dict(FAKE.archive.tree("a1")))
        cls.root = project.root
        _, cls.document, cls.path = receipt.issue(
            cls.root, config.load(cls.root, None, [FAKE.overlay()]), verify.Options(claim=Claim(CLAIM, "arg")),
            in_git=True, directory=cls.root / util.STATE_DIR / "receipts", notices=["a notice"],
        )  # fmt: skip


def setUpModule():
    ReceiptCase.issue_once()


class DocumentTest(ReceiptCase):
    def test_every_field(self):
        for path, names in FIELDS.items():
            with self.subTest(table=path or "(top)"):
                self.assertEqual(set(at(self.document, path)), set(names.split()))
        self.assertEqual(self.document["schema"], "doneness.receipt/v1")
        self.assertRegex(self.document["id"], r"\Arcpt_\d{8}T\d{6}Z_[0-9a-f]{8}\Z")

    def test_content(self):
        document = self.document
        self.assertEqual([gate["gate"] for gate in document["gates"]], list(verify.GATES))
        self.assertEqual([found["rule"] for found in document["findings"]], ["P001", "P002", "B001", "T002", "W001"])
        self.assertEqual((document["summary"]["verdict"], document["summary"]["reasons"]),
                         ("NOT_DONE", ["3 blocking findings", "2 gaps"]))  # fmt: skip
        self.assertEqual((document["scope"]["kind"], document["scope"]["functions"]), ("diff", 4))
        self.assertEqual(document["claim"]["assertions"][0]["status"], "confirmed")
        self.assertEqual(document["evidence"]["exec"]["tests"]["passed"], 4)
        self.assertEqual(document["summary"]["test_runs"], 8)

    def test_no_float(self):
        self.assertEqual([value for value in values(self.document) if isinstance(value, float)], [])

    def test_nothing_private(self):
        text = json.dumps(self.document) + receipt.as_markdown(self.document) + receipt.as_text(self.document)
        for private in (str(self.root), str(self.root.parent), str(Path.home())):
            self.assertNotIn(private, text)

    def test_text_from_outside_is_redacted(self):
        home = str(Path.home())
        document = {"a": [f"{self.root}/x.py", {"b": f"{home}/notes"}], "n": 3, "none": None, "yes": True}
        self.assertEqual(receipt.redacted(document, util.Redactor(self.root)),
                         {"a": ["./x.py", {"b": "~/notes"}], "n": 3, "none": None, "yes": True})  # fmt: skip

    def test_both_files_are_written(self):
        self.assertEqual(self.path.name, f"{self.document['id']}.md")
        self.assertEqual(json.loads(self.path.with_suffix(".json").read_text(encoding="utf-8")), self.document)
        self.assertEqual(self.path.read_text(encoding="utf-8"), receipt.as_markdown(self.document))
        logs = self.path.parent / f"{self.document['id']}.logs"
        self.assertIn("Ran 4 tests", (logs / "exec.stderr.log").read_text(encoding="utf-8"))

    def test_a_directory_that_cannot_be_written(self):
        with self.assertRaisesRegex(UsageError, "cannot write to"):
            receipt.save(self.document, self.root / "README.md" / "sub")


class IntegrityTest(ReceiptCase):
    def test_untouched(self):
        self.assertEqual(receipt.problems_in(self.path, self.document), [])
        self.assertEqual(receipt.digest_of(self.document), self.document["integrity"]["digest"])

    def test_any_edit_shows(self):
        for path in (
            "summary.verdict",
            "findings.0.severity",
            "evidence.exec.tests.passed",
            "created_at",
            "scope.base",
        ):
            with self.subTest(path=path):
                document = copy.deepcopy(self.document)
                parent, _, name = path.rpartition(".")
                at(document, parent)[name] = "DONE"
                self.assertEqual(receipt.problems_in(self.path, document), ["content does not match its digest"])

    def test_one_byte_in_the_file(self):
        path = self.path.with_suffix(".json")
        before = path.read_bytes()
        self.addCleanup(path.write_bytes, before)
        path.write_bytes(before.replace(b'"NOT_DONE"', b'"NOT-DONE"', 1))
        self.assertEqual(
            receipt.problems_in(*receipt.find(self.root, self.document["id"])), ["content does not match its digest"]
        )

    def test_a_document_without_a_digest(self):
        self.assertIn("malformed document", receipt.problems_in(self.path, {"schema": receipt.RECEIPT_SCHEMA})[0])


class RenderingTest(ReceiptCase):
    def test_terminal(self):
        text = receipt.as_text(self.document, "r.md")
        self.assertLessEqual(text.count("\n"), 25)
        self.assertIn("NOT DONE · 3 blocking · 2 gaps · receipt r.md", text)
        self.assertIn("5 files changed vs HEAD (uncommitted) · 4 functions in scope", text)
        self.assertIn("4 tests ran, 4 passed", text)
        self.assertIn("1 of 3 changed functions verified", text)
        self.assertIn("  note       a notice", text)
        self.assertRegex(text, r"#1  billing/parse\.py:9 +parse_invoice +stubbed out → 4/4 tests still pass +P001")
        self.assertIn("replay any experiment:  doneness replay --finding 1", text)
        for found in self.document["findings"]:
            self.assertRegex(text, rf"(?m)^.*#\d+ .*{found['rule']}\b.*$")
        self.assertNotIn("\x1b", text)

    def test_colour_changes_nothing_else(self):
        plain, coloured = (receipt.as_text(self.document, "r.md", receipt.Style(on)) for on in (False, True))
        self.assertIn("\x1b[1;31mNOT DONE\x1b[0m", coloured)
        self.assertEqual(re.sub(r"\x1b\[[\d;]*m", "", coloured), plain)

    def test_markdown(self):
        text = receipt.as_markdown(self.document)
        self.assertTrue(text.startswith("# doneness receipt — NOT DONE\n"))
        self.assertIn("| Verdict | **NOT DONE** — 3 blocking · 2 gaps |", text)
        for number, found in enumerate(self.document["findings"], start=1):
            rule = rules.RULES[found["rule"]]
            self.assertIn(f"- **#{number} {rule.id} {rule.name}**", text)
            self.assertIn(f"Fix: {rule.fix_hint}", text)
        self.assertIn(f"Replay: `doneness replay {self.document['id']} --finding 1`", text)
        self.assertNotIn(f"Replay: `doneness replay {self.document['id']} --finding 3`", text)  # B001 is no experiment
        self.assertEqual(re.findall(r"^## (.+)$", text, re.MULTILINE), ["Blocking", "Gaps", "Evidence", "Gates"])
        self.assertIn("(4/4 passed with `return None` and with a sentinel object)", text)

    def test_text_from_outside_cannot_break_the_markdown(self):
        document = copy.deepcopy(self.document)
        document["claim"]["excerpt"] = "a | b\nc"
        document["evidence"]["exec"]["output_tail"] = "```\nnot the end\n```"
        text = receipt.as_markdown(document)
        self.assertIn('| Claim | "a \\| b c" |', text)
        self.assertIn("````text\n```\nnot the end\n```\n````", text)

    def test_a_long_list_is_cut_on_the_terminal_only(self):
        document = copy.deepcopy(self.document)
        document["findings"] = [dict(document["findings"][2], line=n) for n in range(1, 31)]
        self.assertIn("… 24 more in the receipt", receipt.as_text(document))
        self.assertIn("**#30 B001", receipt.as_markdown(document))

    def test_waived_findings_are_shown_apart(self):
        document = copy.deepcopy(self.document)
        document["findings"][2] |= {"waived": True, "waive_reason": "lands next week"}
        self.assertIn("raise NotImplementedError (waived)", receipt.as_text(document))
        text = receipt.as_markdown(document)
        self.assertIn("## Waived", text)
        self.assertIn("Waived: lands next week", text)

    def test_a_lenient_check_says_so(self):
        """What the experiments find only warns in a refactoring, and whoever reads the receipt has to know."""
        document = copy.deepcopy(self.document)
        for text in (receipt.as_text(document), receipt.as_markdown(document)):
            self.assertNotIn("refactoring", text)
        document["change_kind"] = {"value": "refactor", "source": "explicit"}
        self.assertIn(" · 4 functions in scope · judged as a refactoring\n", receipt.as_text(document))
        self.assertIn("\n| Kind | refactoring, so tests that notice nothing are ", receipt.as_markdown(document))
        document["change_kind"]["source"] = "same-code"
        self.assertIn(" · judged as a refactoring, because the code is the same\n", receipt.as_text(document))
        self.assertIn(
            "\n| Kind | refactoring (only comments, docstrings or layout changed), so ", receipt.as_markdown(document)
        )

    def test_the_line_about_the_revert_probe_follows_its_record(self):
        """The mark and the words come from the recorded run, not from the fact that the gate raised no finding."""

        def tests(**counts):
            return {"runner": "unittest", "total": 4, "passed": 4, "failed": 0, "errors": 0, "skipped": 0} | counts

        passed, failed = "tests pass with and without the change", "tests fail without the change"
        table = (
            # exit code, killed, tests, words, mark for a behaviour change, mark for a refactoring
            (0, None, tests(), passed, "–", "✔"),
            (0, None, None, passed, "–", "✔"),
            (1, None, tests(passed=3, failed=1), failed, "✔", "✔"),
            (1, None, None, failed, "✔", "✔"),
            (0, None, tests(passed=3, errors=1), failed, "✔", "✔"),  # a wrapper hid the exit code
            (None, "wall_timeout", None, "tests do not finish without the change", "✔", "✔"),
        )
        document = copy.deepcopy(self.document)
        for exit_code, killed, counts, words, *marks in table:
            document["evidence"]["revert"] |= {"exit_code": exit_code, "killed": killed, "tests": counts}
            for kind, mark in zip(("behavior", "refactor"), marks, strict=True):
                document["change_kind"]["value"] = kind
                with self.subTest(exit_code=exit_code, killed=killed, tests=counts, kind=kind):
                    self.assertRegex(receipt.as_text(document), rf"(?m)^  {mark} revert     {words} +\d")

    def test_a_placebo_probe_that_verified_nothing_gets_no_tick(self):
        document = copy.deepcopy(self.document)
        document["findings"] = []  # as when the kind of the change makes them notes
        gate = next(gate for gate in document["gates"] if gate["gate"] == "placebo")
        gate["status"] = "pass"
        for verified, mark in ((0, "–"), (1, "✔")):
            document["evidence"]["placebo"]["stats"]["verified"] = verified
            line = rf"(?m)^  {mark} placebo    {verified} of 3 changed functions"
            with self.subTest(verified=verified):
                self.assertRegex(receipt.as_text(document), line)

    def test_a_waiver_of_unknown_age_says_why_it_counts(self):
        finding = {"rule": "G001", "severity": "gap", "message": "x", "evidence": {"rules": ["P001"], "reason": "y"}}
        self.assertEqual(receipt.brief(finding, self.document), "waives P001; may be new, no base to compare with")
        self.assertEqual(receipt.brief(finding | {"severity": "block"}, self.document), "waives P001")

    def test_a_stub_that_may_be_meant_says_so(self):
        table = (
            ("block", "pass", None, "body is `pass`"),
            ("gap", "not-implemented", "method", "raise NotImplementedError"),
            ("warn", "pass", "method", "body is `pass`, maybe on purpose"),
            ("warn", "docstring-only", "decorated", "only a docstring, maybe on purpose"),
            ("warn", "docstring-only", "unchanged", "only a docstring, as before"),
            ("block", "docstring-only", "decorated", "only a docstring"),  # the config insists on it
        )
        for severity, form, context, expected in table:
            finding = {"rule": "B001", "severity": severity, "message": "m"}
            finding["evidence"] = {"form": form, "qualname": "f", "context": context}
            with self.subTest(severity=severity, form=form, context=context):
                self.assertEqual(receipt.brief(finding, self.document), expected)

    def test_phrases(self):
        document = copy.deepcopy(self.document)
        run = document["evidence"]["exec"]
        run["tests"] = {"runner": "x", "total": 5, "passed": 2, "failed": 1, "errors": 1, "skipped": 1}
        self.assertEqual(receipt.tests_phrase(document), "5 tests ran, 2 passed, 2 failed, 1 skipped")
        run["tests"] = None
        self.assertEqual(receipt.tests_phrase(document), "exit code 0, number of tests unknown")
        run["killed"] = "wall_timeout"
        self.assertEqual(receipt.tests_phrase(document), "the test run was stopped")
        document["evidence"]["exec"] = None
        self.assertEqual(receipt.tests_phrase(document), "no test run")
        self.assertEqual((receipt.seconds(61), receipt.seconds(12_345)), ("0.06s", "12s"))


class FindTest(ReceiptCase):
    def test_every_way_to_name_a_receipt(self):
        for reference in (None, self.document["id"], str(self.path), str(self.path.with_suffix(".json"))):
            with self.subTest(reference=reference):
                self.assertEqual(receipt.find(self.root, reference)[1], self.document)

    def test_what_is_not_there(self):
        for reference in ("rcpt_20270101T000000Z_00000000", "run_20270101T000000Z_00000000", "nonsense"):
            with self.subTest(reference=reference), self.assertRaisesRegex(UsageError, "no such receipt"):
                receipt.find(self.root, reference)
        with self.assertRaisesRegex(UsageError, "no receipt here yet"):
            receipt.find(self.root / "billing", None)

    def test_a_file_that_is_no_receipt(self):
        for content in ("{}", "not json", '{"schema": "other/v1"}', "[]"):
            path = self.root.parent / "other.json"
            path.write_text(content)
            with self.subTest(content=content), self.assertRaises(receipt.Malformed):
                receipt.find(self.root, str(path))

    def test_pick(self):
        number, found = receipt.pick(self.document, None)
        self.assertEqual((number, found["rule"]), (1, "P001"))
        self.assertEqual(receipt.pick(self.document, "2")[1]["rule"], "P002")
        self.assertEqual(receipt.pick(self.document, found["fingerprint"])[0], 1)
        with self.assertRaisesRegex(UsageError, "finding 3 is B001, which is not an experiment"):
            receipt.pick(self.document, "3")
        with self.assertRaisesRegex(UsageError, r"no finding 9 \(it has 5\)"):
            receipt.pick(self.document, "9")
        with self.assertRaisesRegex(UsageError, "records no experiment"):
            receipt.pick({"findings": []}, None)


class ReplayTest(IsolatedCase):
    """Each experiment is run for real; the test command is a plain script, so that this stays quick."""

    HEAD = "import sys\nsys.path.insert(0, '.')\nimport mod\n"
    BEFORE = {"mod.py": "def add(a, b):\n    return sum((a, b))\n", "tests/run.py": HEAD + "mod.add(1, 2)\n"}
    AFTER = {"mod.py": "def add(a, b):\n    return a + b\n", "tests/run.py": HEAD + "assert mod.add(1, 1)\n"}

    def issue(self, after, before=None):
        self.project = self.workspace(before or self.BEFORE)
        self.project.commit()
        self.project.write(after)
        self.cfg = config.load(
            self.project.root, None, [{"check": {"test_cmd": "{python} tests/run.py"}, "guard": {"min_free_mb": 0}}]
        )
        _, self.document, _ = receipt.issue(self.project.root, self.cfg, verify.Options(), in_git=True, directory=None)
        self.found = self.project.snapshot()

    def replay(self, rule):
        finding = next(found for found in self.document["findings"] if found["rule"] == rule)
        out = io.StringIO()
        reproduced = receipt.replay(self.project.root, self.cfg, self.document, finding, out)
        self.assertEqual(self.project.snapshot(), self.found)
        return reproduced, out.getvalue()

    def test_a_stub(self):
        self.issue(self.AFTER | {"tests/run.py": self.HEAD + "print('called')\nmod.add(1, 2)\n"})
        reproduced, text = self.replay("P001")
        self.assertTrue(reproduced)
        self.assertIn("patching mod.py: body of add → return None", text)
        self.assertRegex(text, r"(?m)^  \$ \S*python\S* tests/run\.py$")
        self.assertIn("  called\n", text)
        self.assertIn("restored mod.py (sha256 verified)", text)
        self.assertIn("reproduced: the tests pass with add gutted.", text)

    def test_a_function_that_never_ran(self):
        self.issue(self.AFTER | {"tests/run.py": self.HEAD + "assert mod.add\n"})
        reproduced, text = self.replay("P002")
        self.assertTrue(reproduced)
        self.assertIn("mod.py: body of add → raise", text)

    def test_the_change_taken_back(self):
        self.issue(self.AFTER)
        reproduced, text = self.replay("V001")
        self.assertTrue(reproduced)
        self.assertIn("patching mod.py → as at the base", text)
        self.assertIn("reproduced: the tests pass without the change.", text)

    def test_an_experiment_that_ends_differently(self):
        self.issue(self.AFTER | {"tests/run.py": self.HEAD + "mod.add(1, 2)\n"})
        self.project.write({"tests/run.py": self.HEAD + "assert mod.add(1, 2) == 3\n"})  # the test got better
        self.found = self.project.snapshot()
        reproduced, text = self.replay("P001")
        self.assertFalse(reproduced)
        self.assertIn(
            "not reproduced: the receipt says the tests pass with add gutted; now they fail (exit code 1)", text
        )

    def test_a_file_that_changed_since(self):
        self.issue(self.AFTER)
        self.project.write({"mod.py": "def add(a, b):\n    return 3\n"})
        for rule in ("P001", "V001"):
            base = self.document["scope"]["base"]
            evidence = {
                "file": "mod.py",
                "symbol": "add",
                "file_sha256": "0" * 64,
                "base": base,
                "reverted": ["mod.py"],
            }
            finding = {"rule": rule, "evidence": evidence}
            with (
                self.subTest(rule=rule),
                self.assertRaisesRegex(UsageError, r"mod\.py changed since this receipt was written"),
            ):
                receipt.replay(self.project.root, self.cfg, self.document, finding, io.StringIO())

    def test_a_base_that_is_not_here(self):
        self.issue(self.AFTER)
        finding = next(found for found in self.document["findings"] if found["rule"] == "V001")
        finding["evidence"]["base"] = "0" * 40
        receipt.seal(self.document)
        with self.assertRaisesRegex(UsageError, "base commit 000000000000 is not in this repository"):
            receipt.replay(self.project.root, self.cfg, self.document, finding, io.StringIO())

    def test_an_edited_receipt_runs_nothing(self):
        """Whoever replays a receipt runs the command in it, so an edit must not get that far."""
        self.issue(self.AFTER | {"tests/run.py": self.HEAD + "mod.add(2, 2)\n"})
        trap = self.tmp / "ran"
        for rule, table, name in (("P001", self.document["evidence"]["placebo"], "cmd"),
                                  ("V001", self.document["config"], "test_cmd")):  # fmt: skip
            with self.subTest(rule=rule):
                genuine, table[name] = table[name], f"touch {trap}"
                with self.assertRaisesRegex(UsageError, "edited or damaged, so nothing in it is run"):
                    self.replay(rule)
                table[name] = genuine
        self.assertFalse(trap.exists())
        self.assertEqual(self.project.snapshot(), self.found)
        del self.document["integrity"]
        with self.assertRaisesRegex(UsageError, "nothing in it is run: malformed document"):
            self.replay("P001")


class RevertLineTest(IsolatedCase):
    """What a person reads about the revert probe, next to what the same check recorded. Every check is real."""

    HEAD = "import sys\nsys.path.insert(0, '.')\nimport mod\n"
    OLD = {"mod.py": "def add(a, b):\n    return sum((a, b))\n", "tests/run.py": HEAD + "assert mod.add(1, 2) == 3\n"}
    REFACTORED = {"mod.py": "def add(a, b):\n    return a + b\n"}
    EXTENDED = {"mod.py": "def add(a, b, c=0):\n    return a + b + c\n",
                "tests/run.py": HEAD + "assert mod.add(1, 2, 3) == 6\n"}  # fmt: skip

    def check(self, change, *argv):
        """The line about the probe, the exit code that it recorded, and the exit code of the check."""
        self.tmp = self.tmp / "next"
        project = self.workspace(dict(self.OLD))
        project.commit()
        project.write(change)
        code, out, _ = run_cli(["check", "--test-cmd", "{python} tests/run.py", *argv], project.root)
        (record,) = (project.root / ".doneness" / "receipts").glob("rcpt_*.json")
        evidence = json.loads(record.read_text(encoding="utf-8"))["evidence"]["revert"]
        line = next(line for line in out.splitlines() if " revert " in line)
        return re.sub(r"\s+", " ", re.sub(r"\d+\.\d+s$", "", line)).strip(), evidence["exit_code"], code

    PASSES, FAILS = "tests pass with and without the change", "tests fail without the change"

    def test_a_refactoring(self):
        self.assertEqual(self.check(self.REFACTORED, "--kind", "refactor"), (f"✔ revert {self.PASSES}", 0, 0))

    def test_a_refactoring_that_nobody_called_one(self):
        line, recorded, code = self.check(self.REFACTORED)
        self.assertRegex(line, r"\A\? revert #\d+ the tests pass with and without the change, .* V002\Z")
        self.assertEqual((recorded, code), (0, 3))

    def test_new_behaviour_under_either_kind(self):
        for argv in ((), ("--kind", "refactor")):
            with self.subTest(argv=argv):
                self.assertEqual(self.check(self.EXTENDED, *argv), (f"✔ revert {self.FAILS}", 1, 0))

    def test_a_finding_that_the_config_keeps_quiet(self):
        for word in ("info", "off"):
            quiet = self.tmp / f"{word}.toml"
            quiet.parent.mkdir(exist_ok=True)
            quiet.write_text(f'[check.severity]\nV002 = "{word}"\n')
            with self.subTest(word=word):
                self.assertEqual(self.check(self.REFACTORED, "--config", str(quiet)), (f"– revert {self.PASSES}", 0, 0))


class OutputTest(IsolatedCase):
    """What the command prints."""

    def setUp(self):
        super().setUp()
        self.project = self.workspace({"README.md": "x\n"})
        self.project.commit()
        self.project.write({"a.sh": "echo\n"})
        self.argv = ["check", "--test-cmd", "echo 'Ran 1 test in 0.1s'; echo; echo OK"]

    def test_json_is_one_document_and_nothing_else(self):
        code, out, err = run_cli([*self.argv, "--format", "json"], self.project.root)
        self.assertEqual((code, err, json.loads(out)["schema"]), (3, "", "doneness.receipt/v1"))

    def test_quiet_is_one_line(self):
        code, out, _ = run_cli([*self.argv, "-q"], self.project.root)
        self.assertRegex(out, r"\AUNPROVEN · 1 gap · receipt \.doneness/receipts/rcpt_\w+\.md\n\Z")
        self.assertEqual(code, 3)

    def test_no_receipt(self):
        _, out, _ = run_cli([*self.argv, "--no-receipt"], self.project.root)
        self.assertNotIn("receipt ", out)
        self.assertFalse((self.project.root / ".doneness" / "receipts").exists())

    def test_another_directory(self):
        run_cli([*self.argv, "--receipt-dir", str(self.tmp / "out")], self.project.root)
        self.assertEqual(
            sorted(path.suffix for path in (self.tmp / "out").glob("rcpt_*") if path.is_file()), [".json", ".md"]
        )


if __name__ == "__main__":
    unittest.main()
