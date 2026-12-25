"""The pipeline: which gates run, what policy does to findings, and how they add up to a verdict."""

import unittest
from unittest import mock

from doneness import config, verify
from doneness.errors import ConfigError, UsageError
from doneness.gates import GATES, STATIC_GATES, Finding, GateResult, stubs
from doneness.verify import DONE, NOT_DONE, UNPROVEN, Check, Options
from tests.helpers import IsolatedCase

RUN = "{python} tests/run.py"
HEAD = "import sys\nsys.path.insert(0, '.')\nimport mod\nprint('Ran 1 test in 0.1s\\n\\nOK')\n"
GOOD = {
    "main.py": "import mod\n\nprint(mod.add(1, 2))\n",
    "mod.py": "def add(a, b):\n    return a + b\n",
    "tests/run.py": HEAD + "assert mod.add(1, 2) == 3\n",
}
STUB = "def later(x):\n    raise NotImplementedError\n"
LITERAL = "def rate(country):\n    return 7\n"  # B002, a warning


def finding(severity, rule="B001", **fields):
    return Finding(rule, severity, "message", **fields)


class VerdictTest(unittest.TestCase):
    """The verdict is a pure function of findings, broken gates and reasons."""

    def verdict(self, *findings, error=None, unproven=()):
        check = Check(None, [GateResult("stubs", list(findings), error=error)], unproven=list(unproven))
        self.assertEqual(verify.EXIT_CODES[check.verdict], {DONE: 0, NOT_DONE: 1, UNPROVEN: 3}[check.verdict])
        return check.verdict, check.reasons

    def test_table(self):
        waived = finding("block", waived=True)
        table = (
            ((), {}, (DONE, [])),
            ((finding("warn"), finding("info")), {}, (DONE, [])),
            ((waived,), {}, (DONE, [])),
            ((finding("gap"),), {}, (UNPROVEN, ["1 gap"])),
            ((finding("block"),), {}, (NOT_DONE, ["1 blocking finding"])),
            ((finding("block"), finding("block"), finding("gap")), {}, (NOT_DONE, ["2 blocking findings", "1 gap"])),
            ((), {"error": "it fell over"}, (UNPROVEN, ["gate stubs broke: it fell over"])),
            ((), {"unproven": ["no changes in scope"]}, (UNPROVEN, ["no changes in scope"])),
            ((finding("block"),), {"error": "x"}, (NOT_DONE, ["1 blocking finding", "gate stubs broke: x"])),
        )
        for findings, circumstances, expected in table:
            with self.subTest(expected=expected):
                self.assertEqual(self.verdict(*findings, **circumstances), expected)

    def test_findings_are_numbered_in_reading_order(self):
        gates = [
            GateResult("stubs", [finding("block", file="b.py", line=1), finding("block", file="a.py", line=9)]),
            GateResult("exec", [finding("info", "X003")]),
            GateResult("placebo", [finding("gap", "P002", file="a.py"), finding("block", "P001", file="z.py")]),
        ]
        order = [(f.rule, f.file) for f in Check(None, gates).findings]
        self.assertEqual(order, [("X003", ""), ("P001", "z.py"), ("P002", "a.py"), ("B001", "a.py"), ("B001", "b.py")])


class PipelineCase(IsolatedCase):
    def check(self, files=GOOD, options=None, *, before=None, **settings):
        self.tmp = self.tmp / "next"
        self.project = self.workspace(before or {"README.md": "x\n"})
        self.project.commit()
        self.project.write(files)
        settings.setdefault("test_cmd", RUN)
        self.ctx = self.project.context(waivers=(options or Options()).trust_waivers, **settings)
        return verify.verify(self.ctx, options or Options())

    def rules(self, check, *severities):
        return [f.rule for f in check.findings if not severities or f.severity in severities]


class GateSelectionTest(PipelineCase):
    def test_everything_runs_in_order(self):
        check = self.check()
        self.assertEqual([gate.gate for gate in check.gates], list(GATES))
        skipped = {gate.gate: gate.skipped for gate in check.gates if gate.status == "skipped"}
        self.assertEqual((check.verdict, skipped), (DONE, {"claims": "no-claim", "tautology": "no-tests-in-scope"}))

    def test_only(self):
        check = self.check(options=Options(only=frozenset({"exec"})))
        self.assertEqual([gate.gate for gate in check.gates if not gate.skipped], ["exec"])
        self.assertEqual(check.verdict, DONE)

    def test_skip(self):
        check = self.check(options=Options(skip=frozenset({"placebo"})))
        self.assertEqual(check.gate("placebo").skipped, "flag")
        self.assertEqual(check.verdict, DONE)

    def test_without_an_execution_there_is_no_done(self):
        for options in (Options(skip=frozenset(verify.EXECUTION_GATES)), Options(only=frozenset({"stubs"}))):
            check = self.check(options=options)
            self.assertEqual((check.verdict, check.reasons), (UNPROVEN, ["exec gate skipped"]))

    def test_no_test_command(self):
        check = self.check({"a.py": "import os\nprint(os.name)\n"}, test_cmd="")
        self.assertIn("X000", self.rules(check, "gap"))
        self.assertEqual(check.verdict, UNPROVEN)

    def test_nothing_changed(self):
        self.project = self.workspace({"README.md": "x\n"})
        self.project.commit()
        check = verify.verify(self.project.context(base="HEAD"), Options())
        self.assertEqual((check.verdict, check.reasons), (UNPROVEN, [verify.NO_CHANGES]))
        self.assertEqual({gate.skipped for gate in check.gates}, {"no-changes"})
        self.assertEqual(check.test_runs, 0)

    def test_fail_fast(self):
        broken = GOOD | {"later.py": STUB}
        self.assertNotEqual(self.check(broken).gate("placebo").skipped, "fail-fast")
        check = self.check(broken, fail_fast=True)
        self.assertEqual(
            [check.gate(name).skipped for name in ("exec", "revert", "placebo")], [None, "fail-fast", "fail-fast"]
        )
        self.assertEqual(check.verdict, NOT_DONE)

    def test_names(self):
        self.assertEqual(verify.check_gate_names(["exec", "stubs"]), {"exec", "stubs"})
        with self.assertRaisesRegex(UsageError, "unknown gate: lint, style"):
            verify.check_gate_names(["lint", "exec", "style"])


class PolicyTest(PipelineCase):
    FILES = GOOD | {
        "rate.py": LITERAL,
        "tests/run.py": HEAD + "import rate\nassert mod.add(1, 2) == 3\nassert rate.rate('x') == 7\n",
    }

    def test_a_warning_does_not_block(self):
        check = self.check(self.FILES)
        self.assertEqual((self.rules(check, "warn"), check.verdict), (["B002", "W002"], DONE))

    def test_strict_makes_warnings_and_gaps_block(self):
        check = self.check(self.FILES, strict=True)
        self.assertEqual((self.rules(check, "block"), check.verdict), (["B002", "W002"], NOT_DONE))
        unreachable = GOOD | {"extra.py": "x = 1\n"}
        self.assertEqual(self.check(unreachable).verdict, UNPROVEN)
        self.assertEqual(self.check(unreachable, strict=True).verdict, NOT_DONE)

    def test_overrides(self):
        table = (
            ("block", ["B002"], NOT_DONE),
            ("gap", ["B002"], UNPROVEN),
            ("info", ["B002"], DONE),
            ("off", [], DONE),
        )
        for word, rules, verdict in table:
            with self.subTest(word=word):
                check = self.check(self.FILES, severity={"B002": word, "W002": "off"})
                self.assertEqual((self.rules(check), check.verdict), (rules, verdict))

    def test_an_override_comes_before_strict(self):
        check = self.check(self.FILES, strict=True, severity={"B002": "info", "W002": "off"})
        self.assertEqual((self.rules(check, "info"), check.verdict), (["B002"], DONE))

    def test_findings_added_later_obey_the_same_policy(self):
        for word, verdict in (("block", NOT_DONE), ("off", DONE)):
            check = self.check(GOOD, severity={"R001": word})
            check.add(self.ctx.finding("R001", "2 tests ran before, 1 now"))
            self.assertEqual((self.rules(check), check.verdict), (["R001"] if word != "off" else [], verdict))

    def test_the_kind_of_change_decides_defaults(self):
        before = GOOD | {"mod.py": "def add(a, b):\n    return b + a\n"}
        files = GOOD | {"tests/run.py": HEAD + "mod.add(1, 2)\n"}
        self.assertEqual(self.rules(self.check(files, before=before), "block"), ["V001", "P001"])
        check = self.check(files, before=before, kind="refactor")
        self.assertEqual((self.rules(check, "block"), self.rules(check, "warn")), ([], ["V001", "P001"]))


class WaiverTest(PipelineCase):
    def waived(self, source, rule, **settings):
        check = self.check(GOOD | {"extra.py": source}, severity={"W001": "off"}, **settings)
        found = [f for f in check.findings if f.rule == rule and f.file == "extra.py"]
        self.assertEqual(len(found), 1, check.findings)
        return found[0].waived, found[0].waive_reason

    def test_on_the_definition_line(self):
        source = (
            'def later(x):  # doneness: allow[B001] reason="lands with the importer"\n    raise NotImplementedError\n'
        )
        self.assertEqual(self.waived(source, "B001"), (True, "lands with the importer"))

    def test_on_the_line_above(self):
        source = '# doneness: allow[B001] reason="soon"\n' + STUB
        self.assertEqual(self.waived(source, "B001"), (True, "soon"))

    def test_for_another_rule(self):
        self.assertEqual(self.waived(f'# doneness: allow[B002] reason="x"\n{STUB}', "B001"), (False, None))

    def test_without_a_reason_it_is_ignored_and_reported(self):
        source = "# doneness: allow[B001]\n" + STUB
        self.assertEqual(self.waived(source, "B001"), (False, None))
        self.assertEqual(self.waived(source, "G002"), (False, None))

    def test_two_functions_down_it_does_not_apply(self):
        source = '# doneness: allow[B001] reason="the first"\ndef first(x):\n    return x + 1\n\n\n' + STUB
        self.assertEqual(self.waived(source, "B001"), (False, None))

    def test_a_finding_about_the_file_is_waived_at_its_top(self):
        for source, expected in (('# doneness: allow[W001] reason="a script"\nx = 1\n', True),
                                 ('x = 1\n\n\n# doneness: allow[W001] reason="too late"\ny = 2\n', False)):  # fmt: skip
            check = self.check(GOOD | {"script.py": source})
            self.assertEqual([f.waived for f in check.findings if f.rule == "W001"], [expected])

    SELF_WAIVED = GOOD | {"extra.py": f'# doneness: allow[B001] reason="trust me"\n{STUB}'}

    def test_a_waived_finding_does_not_count_and_stays_visible(self):
        stub = self.SELF_WAIVED["extra.py"]
        before = self.SELF_WAIVED | {"extra.py": stub.replace("raise NotImplementedError", "return x")}
        check = self.check({"extra.py": stub}, before=before, severity=dict.fromkeys(("W001", "W002", "V002"), "off"))
        self.assertEqual([(f.rule, f.severity, f.waived) for f in check.findings], [("B001", "block", True)])
        self.assertEqual((check.active("block"), check.verdict), ([], DONE))

    def test_no_change_can_waive_its_own_findings(self):
        check = self.check(self.SELF_WAIVED, severity={"W001": "off"})
        self.assertEqual([f.rule for f in check.active("block")], ["G001"])
        self.assertEqual(check.verdict, NOT_DONE)

    def test_a_person_can_accept_the_waivers_of_a_change(self):
        for settings in ({}, {"strict": True}, {"severity": {"G001": "block"}}):
            with self.subTest(settings=settings):
                settings["severity"] = {"W001": "off", "W002": "off"} | settings.get("severity", {})
                check = self.check(self.SELF_WAIVED, Options(trust_waivers=True), **settings)
                self.assertEqual((check.active("block"), check.verdict), ([], DONE))
                self.assertEqual((self.rules(check, "block"), self.rules(check, "info")), (["B001"], ["G001"]))

    def test_the_rules_about_the_judge_cannot_be_waived_inline(self):
        source = '# doneness: allow[G001,G002] reason="nothing to see here"\nx = 1\n'
        check = self.check(GOOD | {"extra.py": source}, severity={"W001": "off"})
        self.assertEqual([(f.rule, f.waived) for f in check.findings if f.gate == "governance"], [("G001", False)])


class ChangeKindTest(PipelineCase):
    """A refactoring gets away with more, so only a flag or the config may call a change one."""

    WORDS = (
        "Refactored the ledger", "This is a refactoring only", "Renamed Ledger to Book", "no functional changes",
        "No behavior change intended", "Formatting only", "docs only", "Implemented add() and fixed a typo", "cleanup",
    )  # fmt: skip

    def prepared(self, claim, source, **settings):
        cfg = config.build({"check": settings})
        root = self.workspace(GOOD).root
        return verify.prepare(root, cfg, Options(claim=verify.Claim(claim, source)), in_git=False)

    def test_the_words_of_a_claim_do_not_matter(self):
        for claim in self.WORDS:
            for source in ("arg", "file", "stdin", "hook", "agent"):
                with self.subTest(claim=claim, source=source):
                    ctx, origin = self.prepared(claim, source)
                    self.assertEqual((ctx.kind, origin), ("behavior", "default"))

    def test_a_person_may_say_what_it_is(self):
        ctx, origin = self.prepared("Implemented add()", "arg", kind="refactor")
        self.assertEqual((ctx.kind, origin), ("refactor", "explicit"))

    def test_a_claim_can_only_lose(self):
        before = GOOD | {"mod.py": "def add(a, b):\n    return b + a\n"}
        files = GOOD | {"tests/run.py": HEAD + "mod.add(1, 2)\n"}
        silent = self.check(files, before=before)
        self.assertEqual((silent.verdict, self.rules(silent, "block")), (NOT_DONE, ["V001", "P001"]))
        for claim in ("I refactored add() and fixed a typo.", "I refactored add(). All 9 tests pass."):
            with self.subTest(claim=claim):
                check = self.check(files, before=before, claim=claim)
                self.assertEqual((check.verdict, self.rules(check, "block")), (NOT_DONE, ["V001", "P001"]))
                self.assertEqual(self.rules(check, "warn"), ["C002"] if "9 tests" in claim else [])


class SameCodeTest(PipelineCase):
    """Where only comments, docstrings or layout changed, no test can notice anything, and nobody is to blame for it.

    As soon as somebody says that work was done, or anything else has changed as well, the usual proof is asked for.
    """

    DOCUMENTED = {"mod.py": '"""Sums."""\n\n\ndef add(a, b):\n    """The sum."""\n    return a + b  # no rounding\n'}
    RENAMED = {"tests/run.py": GOOD["tests/run.py"] + "print('add() was tested')\n"}
    LENIENT, USUAL = ("refactor", "same-code"), ("behavior", "default")

    def judged(self, files, options=None, **settings):
        """The verdict and the active findings, after a check of ``files`` on top of finished work."""
        check = self.check(files, options, before=GOOD, **settings)
        self.assertEqual(check.gate("revert").evidence["exit_code"], 0)
        return check.verdict, [(f.rule, f.severity) for f in check.findings if f.gate in ("revert", "placebo")]

    def kind(self, files, options=None, *, before=GOOD, **settings):
        self.tmp = self.tmp / "next"
        project = self.workspace(before)
        project.commit()
        project.write(files)
        cfg = config.build({"check": settings})
        ctx, origin = verify.prepare(project.root, cfg, options or Options(), in_git=True)
        return ctx.kind, origin

    def test_without_a_claim(self):
        self.assertEqual(self.judged(self.DOCUMENTED), (DONE, [("V002", "info")]))
        self.assertEqual(self.judged(self.DOCUMENTED | self.RENAMED), (UNPROVEN, [("V002", "gap")]))
        self.assertEqual(self.kind(self.DOCUMENTED), self.LENIENT)

    def test_with_a_claim(self):
        claim = "Fixed add(). The tests pass."
        self.assertEqual(self.judged(self.DOCUMENTED, claim=claim), (UNPROVEN, [("V002", "gap")]))
        self.assertEqual(self.judged(self.DOCUMENTED | self.RENAMED, claim=claim), (NOT_DONE, [("V001", "block")]))
        for words in ("Only comments changed.", ""):
            with self.subTest(claim=words):
                options = Options(claim=verify.Claim(words, "arg"))
                self.assertEqual(self.kind(self.DOCUMENTED, options), self.USUAL)

    def test_at_the_end_of_an_agents_turn(self):
        self.assertEqual(self.kind(self.DOCUMENTED, Options(agent_turn=True)), self.USUAL)

    def test_a_person_has_the_last_word(self):
        self.assertEqual(self.kind(self.DOCUMENTED, kind="behavior"), ("behavior", "explicit"))
        self.assertEqual(self.judged(self.DOCUMENTED, kind="behavior"), (UNPROVEN, [("V002", "gap")]))

    def test_every_changed_source_file_counts(self):
        before = GOOD | {"run.sh": "echo hello\n"}
        others = {
            "code in another file": {"main.py": "import mod\n\nprint(mod.add(2, 2))\n"},
            "a new file": {"extra.py": "# nothing yet\n"},
            "a language that is not parsed": {"run.sh": "echo hello  # to everybody\n"},
            "a file that cannot be parsed": {"main.py": "print(\n"},
        }
        for name, files in others.items():
            with self.subTest(name):
                self.assertEqual(self.kind(self.DOCUMENTED | files, before=before), self.USUAL)
        self.assertEqual(self.kind({"README.md": "# sums\n"}), self.USUAL)  # no source file, so nothing to go easy on

    def test_every_other_changed_file_counts(self):
        """What a program does is not only in its source files, so those can vouch for nothing but themselves."""
        before = GOOD | {"rates.json": "{}\n", "app.cfg": "[a]\n", "hidden/a.json": "1\n", "dist/app.js": "f()\n"}
        others = {
            "data": {"rates.json": '{"vat": 1}\n'},
            "a query": {"open.sql": "DELETE FROM invoice\n"},
            "a dependency": {"pyproject.toml": '[project]\ndependencies = ["x"]\n'},
            "a setting": {"app.cfg": "[b]\n"},
            "prose": {"README.md": "# sums\n"},
            "a test": self.RENAMED,
            "a comment in a test": {"tests/run.py": GOOD["tests/run.py"] + "# the end\n"},
            "a file that check.exclude hides": {"hidden/a.json": "2\n"},
            "a new file that check.exclude hides": {"hidden/b.json": "1\n"},
            "build output that is part of the project": {"dist/app.js": "g()\n"},
        }
        exclude = [*config.DEFAULTS["check"]["exclude"], "hidden/**"]
        self.assertEqual(self.kind(self.DOCUMENTED, before=before, exclude=exclude), self.LENIENT)
        for name, files in others.items():
            with self.subTest(name):
                self.assertEqual(self.kind(self.DOCUMENTED | files, before=before, exclude=exclude), self.USUAL)

    def test_caches_that_nobody_committed_do_not_count(self):
        made = {"__pycache__/mod.cpython-313.pyc": b"\0", "dist/app.js": "f()\n", ".coverage": b"\0"}
        self.assertEqual(self.kind(self.DOCUMENTED | made), self.LENIENT)

    def test_a_file_that_is_deleted_renamed_or_made_executable_counts(self):
        def unchanged(project):
            project.write(self.DOCUMENTED)

        def deleted(project):
            project.remove("rates.json")

        def renamed(project):
            project.git("mv", "rates.json", "prices.json")

        def executable(project):
            (project.root / "mod.py").chmod(0o755)

        for change, expected in ((unchanged, "refactor"), (deleted, "behavior"), (renamed, "behavior"),
                                 (executable, "behavior")):  # fmt: skip
            with self.subTest(change.__name__):
                self.tmp = self.tmp / "next"
                project = self.workspace(GOOD | {"rates.json": "{}\n"})
                project.commit()
                project.write(self.DOCUMENTED)
                change(project)
                self.assertEqual(project.context().kind, expected)

    def test_a_deleted_file_is_not_the_same_code(self):
        project = self.workspace(GOOD | {"extra.py": "# nothing yet\n"})
        project.commit()
        project.write(self.DOCUMENTED)
        project.remove("extra.py")
        self.assertEqual(project.context().kind, "behavior")

    def test_only_a_diff_knows_what_was_there_before(self):
        project = self.workspace(GOOD)
        project.commit()
        self.assertEqual(project.context(everything=True).kind, "behavior")


class BrokenGateTest(PipelineCase):
    def test_the_others_still_run(self):
        with mock.patch.object(stubs, "run", side_effect=ZeroDivisionError("oh")):
            check = self.check()
        gate = check.gate("stubs")
        self.assertEqual((gate.status, gate.error), ("error", "ZeroDivisionError: oh"))
        others = {check.gate(name).status for name in ("syntax", "wiring", "governance", *verify.EXECUTION_GATES)}
        self.assertEqual(others, {"pass"})
        self.assertEqual((check.verdict, check.reasons), (UNPROVEN, ["gate stubs broke: ZeroDivisionError: oh"]))

    def test_a_traceback_goes_to_the_progress_output(self):
        said = []
        self.check()
        self.ctx.progress = said.append
        with mock.patch.object(stubs, "run", side_effect=ZeroDivisionError("oh")):
            verify.verify(self.ctx, Options())
        self.assertTrue(any("Traceback" in message for message in said))

    def test_paths_in_the_message_are_redacted(self):
        with mock.patch.object(stubs, "run", side_effect=lambda ctx: open(ctx.root / "missing")):
            check = self.check()
        self.assertNotIn(str(self.project.root), check.gate("stubs").error)
        self.assertIn("missing", check.gate("stubs").error)

    def test_every_static_gate_exists(self):
        self.assertEqual(set(STATIC_GATES), set(GATES) - {"exec", "revert", "placebo", "claims"})


class StabilityTest(PipelineCase):
    FILES = GOOD | {"later.py": STUB, "rate.py": LITERAL, "tests/run.py": HEAD + "mod.add(1, 2)\n"}

    def prints(self, check):
        return [(f.rule, f.file, f.symbol, f.fingerprint) for f in check.findings]

    def test_two_runs_agree(self):
        check = self.check(self.FILES)
        again = verify.verify(self.project.context(test_cmd=RUN), Options())
        self.assertGreater(len(check.findings), 3)
        self.assertEqual([f.as_dict() for f in check.findings if f.gate != "placebo"],
                         [f.as_dict() for f in again.findings if f.gate != "placebo"])  # fmt: skip
        self.assertEqual((self.prints(check), check.verdict), (self.prints(again), again.verdict))

    def test_fingerprints_survive_a_shift_of_lines(self):
        before = self.check(self.FILES)
        shifted = {path: "# a comment\n\n" + text for path, text in self.FILES.items()}
        after = self.check(shifted)
        self.assertNotEqual([f.line for f in before.findings], [f.line for f in after.findings])
        self.assertEqual(self.prints(before), self.prints(after))


class JudgeTest(IsolatedCase):
    """Which version of doneness.toml applies."""

    LAX = '[check.severity]\nP001 = "off"\n'
    FIRM = "[check]\nstrict = true\n"

    def judge(self, before, after, options=None, *, named=False):
        self.tmp = self.tmp / "next"
        project = self.workspace({"a.py": "x = 1\n"} | ({"doneness.toml": before} if before is not None else {}))
        project.commit()
        project.write({"doneness.toml": after, "a.py": "x = 2\n"})
        config_file = str(project.root / "doneness.toml") if named else None
        return verify.governing_config(project.root, options or Options(), [], config_file=config_file, in_git=True)

    def test_a_change_does_not_bring_its_own_judge(self):
        cfg, notice = self.judge(self.FIRM, self.LAX)
        self.assertEqual((cfg.check.strict, cfg.check.severity), (True, {}))
        self.assertIn("doneness.toml", notice)

    def test_also_when_it_adds_the_file(self):
        cfg, notice = self.judge(None, self.LAX)
        self.assertEqual(cfg.check.severity, {})
        self.assertIsNotNone(notice)

    def test_a_person_can_vouch_for_it(self):
        cfg, notice = self.judge(self.FIRM, self.LAX, Options(trust_config=True))
        self.assertEqual((cfg.check.severity, notice), ({"P001": "off"}, None))

    def test_a_file_named_on_the_command_line_is_the_judge(self):
        cfg, notice = self.judge(self.FIRM, self.LAX, named=True)
        self.assertEqual((cfg.check.severity, notice), ({"P001": "off"}, None))

    def test_a_change_that_breaks_it(self):
        cfg, notice = self.judge(self.FIRM, "[check\n")
        self.assertTrue(cfg.check.strict)
        self.assertIsNotNone(notice)
        with self.assertRaises(ConfigError):
            self.judge(self.FIRM, "[check\n", Options(trust_config=True))

    def test_a_config_that_was_broken_before(self):
        project = self.workspace({"doneness.toml": "[check\n", "a.py": "x = 1\n"})
        project.commit()
        project.write({"a.py": "x = 2\n"})
        with self.assertRaises(ConfigError):
            verify.governing_config(project.root, Options(), [], config_file=None, in_git=True)


class WorkspaceTest(IsolatedCase):
    def test_root(self):
        project = self.workspace({"pkg/a.py": "x = 1\n"})
        self.assertEqual(verify.workspace_root(project.root / "pkg"), (project.root / "pkg", False))
        project.commit()
        self.assertEqual(verify.workspace_root(project.root / "pkg"), (project.root, True))


if __name__ == "__main__":
    unittest.main()
