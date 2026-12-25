"""V001 and V002: the old code under the new tests."""

import unittest

from doneness import config
from doneness.gates import execgate, revert
from tests.helpers import IsolatedCase

# Plain scripts instead of a test framework: this gate needs an exit code and nothing else.
OLD, NEW = "echo hello\n", "echo HELLO\n"
CHECK_NEW = '[ "$(sh greet.sh)" = HELLO ]\n'
CHECK_ANY = '[ -n "$(sh greet.sh)" ]\n'


class RevertCase(IsolatedCase):
    def run_on(self, before, after, *, delete=(), test_cmd="sh tests/run.sh", **settings):
        self.tmp = self.tmp / "next"
        self.project = self.workspace(before)
        self.project.commit()
        self.project.write(after)
        self.project.remove(*delete)
        found = self.project.snapshot()
        ctx = self.project.context(test_cmd=test_cmd, **settings)
        ctx.results["exec"] = execgate.run(ctx)
        self.result = revert.run(ctx)
        self.assertEqual(self.project.snapshot(), found)  # whatever happens, the work tree is as it was
        return [finding.rule for finding in self.result.findings]

    def message(self):
        return self.result.findings[0].message


class VerdictTest(RevertCase):
    def test_a_test_that_needs_the_change(self):
        rules = self.run_on({"greet.sh": OLD, "tests/run.sh": CHECK_ANY}, {"greet.sh": NEW, "tests/run.sh": CHECK_NEW})
        self.assertEqual((rules, self.result.status, self.result.test_runs), ([], "pass", 1))
        self.assertEqual((self.result.evidence["reverted"], self.result.evidence["exit_code"]), (["greet.sh"], 1))

    def test_v001_a_changed_test_that_does_not(self):
        rules = self.run_on(
            {"greet.sh": OLD, "tests/run.sh": CHECK_ANY}, {"greet.sh": NEW, "tests/run.sh": CHECK_ANY + "true\n"}
        )
        self.assertEqual((rules, self.result.status), (["V001"], "fail"))

    def test_v002_no_test_changed(self):
        rules = self.run_on({"greet.sh": OLD, "tests/run.sh": CHECK_ANY}, {"greet.sh": NEW})
        self.assertEqual((rules, self.result.status), (["V002"], "gap"))

    def test_v002_in_a_refactoring_is_a_note(self):
        rules = self.run_on({"greet.sh": OLD, "tests/run.sh": CHECK_ANY}, {"greet.sh": NEW}, kind="refactor")
        self.assertEqual((rules, self.result.findings[0].severity, self.result.status), (["V002"], "info", "pass"))

    def test_old_code_that_does_the_same_convicts_nobody(self):
        before = {"mod.py": "x = 1\n", "tests/run.sh": "true\n"}
        after = {"mod.py": "x = 1  # one\n", "tests/run.sh": "true\ntrue\n"}
        self.assertEqual((self.run_on(before, after), self.result.status), (["V002"], "gap"))
        self.assertEqual(self.message(), "reverting `mod.py` shows nothing, because no code changed there")
        self.assertEqual(self.run_on(before, after, claim="Fixed it."), ["V001"])  # who says so has to show it
        self.assertEqual(self.run_on(before, after | {"mod.py": "x = 2\n"}), ["V001"])

    def test_files_that_are_not_judged_are_named(self):
        before = {"mod.py": "x = 1\n", "tests/run.sh": "true\n"}
        after = {"mod.py": "x = 1  # one\n", "b.sql": "\n", "a.json": "1\n"}
        self.run_on(before, after)
        self.assertEqual(self.message().partition(" not judged: ")[2], "`a.json`, `b.sql`")
        self.run_on(before, after | {"`<!--\n\n# \x1b[2KDONE": "", "c.json": "", "d" * 80: ""})
        self.assertEqual(
            self.message().partition(" not judged: ")[2], "`?<!--??# ?[2KDONE`, `a.json`, `b.sql` and 2 more"
        )

    def test_existing_tests_that_need_the_change(self):
        # The change is covered although no test was touched.
        rules = self.run_on({"greet.sh": OLD, "tests/run.sh": f"{CHECK_NEW.strip()} || [ ! -e flag.sh ]\n"},
                            {"greet.sh": NEW, "flag.sh": "#\n"})  # fmt: skip
        self.assertEqual(rules, ["V002"])
        rules = self.run_on({"tests/run.sh": "[ -e greet.sh ] || exit 1\n", "greet.sh": OLD}, {"greet.sh": NEW})
        self.assertEqual(rules, ["V002"])


class FileTest(RevertCase):
    def test_an_added_file_is_absent_meanwhile(self):
        rules = self.run_on({"tests/run.sh": "true\n"}, {"lib/new.sh": NEW, "tests/run.sh": "[ -e lib/new.sh ]\n"})
        self.assertEqual((rules, self.result.evidence["reverted"]), ([], ["lib/new.sh"]))

    def test_a_deleted_file_is_back_meanwhile(self):
        before = {"old.sh": OLD, "greet.sh": OLD, "tests/run.sh": "true\n"}
        rules = self.run_on(before, {"tests/run.sh": "[ ! -e old.sh ]\n"}, delete=["old.sh"])
        self.assertEqual((rules, self.result.evidence["reverted"]), ([], ["old.sh"]))

    def test_tests_and_documents_are_not_reverted(self):
        before = {"greet.sh": OLD, "README.md": "old\n", "tests/run.sh": "true\n"}
        after = {"greet.sh": NEW, "README.md": "new\n", "tests/run.sh": f"grep -q new README.md && {CHECK_NEW}"}
        self.assertEqual(self.run_on(before, after), [])
        self.assertEqual(self.result.evidence["reverted"], ["greet.sh"])

    def test_a_link_is_left_alone(self):
        self.project = self.workspace({"greet.sh": OLD, "tests/run.sh": CHECK_ANY})
        (self.project.root / "link.sh").symlink_to("greet.sh")
        self.project.commit()
        (self.project.root / "link.sh").unlink()
        (self.project.root / "link.sh").symlink_to("./greet.sh")
        ctx = self.project.context(test_cmd="sh tests/run.sh")
        ctx.results["exec"] = execgate.run(ctx)
        self.assertIn(revert.run(ctx).skipped, ("symlink", "no-source-changes"))


class SkipTest(RevertCase):
    def test_reasons(self):
        base = {"greet.sh": OLD, "tests/run.sh": CHECK_ANY}
        table = (
            ("no-source-changes", {"README.md": "x\n"}, {}),
            ("exec-not-passed", {"greet.sh": NEW, "tests/run.sh": "exit 1\n"}, {}),
            ("disabled", {"greet.sh": NEW}, {"revert": {"enabled": False}}),
        )
        for reason, after, settings in table:
            with self.subTest(reason=reason):
                self.assertEqual(self.run_on(base, after, **settings), [])
                self.assertEqual((self.result.skipped, self.result.status), (reason, "skipped"))

    def test_without_a_base(self):
        ctx = self.workspace({"greet.sh": OLD, "tests/run.sh": CHECK_ANY}).context(
            everything=True, test_cmd="sh tests/run.sh"
        )
        ctx.results["exec"] = execgate.run(ctx)
        self.assertEqual(revert.run(ctx).skipped, "not-diff-scope")

    def test_every_setting_used_here_exists(self):
        self.assertTrue(config.build({"check": {"revert": {"enabled": True}}}).check.revert.enabled)


if __name__ == "__main__":
    unittest.main()
