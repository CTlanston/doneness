"""T001 to T007: tests that cannot fail, do not run, or are gone. What counts as an assertion is tested with the
language support."""

import textwrap
import unittest

from doneness.gates import tautology
from tests.helpers import IsolatedCase

SEVERITIES = {"T001": "warn", "T002": "block", "T003": "warn", "T004": "warn", "T005": "block", "T006": "block"}


def rules_of(result):
    return [finding.rule for finding in result.findings]


class PythonTest(IsolatedCase):
    def judge(self, body, *, decorator=""):
        body = textwrap.indent(textwrap.dedent(body).strip(), "    ")
        source = f"{decorator}\ndef test_it():\n{body}\n".lstrip()
        return tautology.run(self.workspace({"tests/test_a.py": source}).context(everything=True))

    def test_each_rule(self):
        table = {
            "T001": ("total()", "x = total()\nprint(x)"),
            "T002": ("assert True", "x = total()\nassert x == x"),
            "T004": ("client.post.assert_called_once()", "client.a.assert_called()\nassert True"),
            "T005": ("pass", "'''What it should do.'''"),
            "T006": (
                "try:\n    assert total() == 1\nexcept Exception:\n    pass",
                "try:\n    assert f()\nexcept:\n    x = 1",
            ),
        }
        for rule, bodies in table.items():
            for body in bodies:
                with self.subTest(rule=rule, body=body):
                    result = self.judge(body)
                    self.assertEqual(rules_of(result), [rule])
                    finding = result.findings[0]
                    self.assertEqual(
                        (finding.severity, finding.symbol, finding.key), (SEVERITIES[rule], "test_it", "test_it")
                    )

    def test_skipped(self):
        for decorator in ("@unittest.skip('later')", "@pytest.mark.skip(reason='later')", "@pytest.mark.xfail"):
            with self.subTest(decorator=decorator):
                self.assertEqual(rules_of(self.judge("assert total() == 1", decorator=decorator)), ["T003"])

    def test_good_tests(self):
        for body in (
            "assert total() == 1",
            "assert True\nassert total() == 1",
            "client.post.assert_called_once()\nassert total() == 1",
            "with pytest.raises(ValueError):\n    total()",
            "try:\n    total()\nexcept Exception:\n    pass\nassert x == 1",
        ):
            with self.subTest(body=body):
                result = self.judge(body)
                self.assertEqual((rules_of(result), result.status, result.stats), ([], "pass", {"tests": 1}))

    def test_one_test_can_break_several_rules(self):
        self.assertEqual(rules_of(self.judge("total()", decorator="@unittest.skip('x')")), ["T001", "T003"])

    def test_functions_that_are_no_tests(self):
        source = "def helper():\n    pass\n\n\ndef test_it():\n    assert helper() is None\n"
        ctx = self.workspace({"tests/test_a.py": source}).context(everything=True)
        self.assertEqual(rules_of(tautology.run(ctx)), [])

    def test_only_tests_that_the_change_touches(self):
        workspace = self.workspace({"tests/test_a.py": "def test_old():\n    pass\n"})
        workspace.commit()
        workspace.write({"tests/test_a.py": "def test_old():\n    pass\n\n\ndef test_new():\n    pass\n"})
        result = tautology.run(workspace.context())
        self.assertEqual([(f.rule, f.symbol) for f in result.findings], [("T005", "test_new")])

    def test_no_tests_in_scope(self):
        self.assertEqual(
            tautology.run(self.workspace({"a.py": ""}).context(everything=True)).skipped, "no-tests-in-scope"
        )


class RemovedTest(IsolatedCase):
    TWO = "def test_one():\n    assert f() == 1\n\n\ndef test_two():\n    assert f() == 2\n"
    ONE = "def test_one():\n    assert f() == 1\n"

    def setUp(self):
        super().setUp()
        self.project = self.workspace({"tests/test_a.py": self.TWO, "a.py": ""})
        self.project.commit()

    def removed(self):
        result = tautology.run(self.project.context(base="HEAD"))
        return [finding.symbol for finding in result.findings if finding.rule == "T007"]

    def test_a_deleted_test(self):
        self.project.write({"tests/test_a.py": self.ONE})
        self.assertEqual(self.removed(), ["test_two"])

    def test_a_renamed_test(self):
        self.project.write({"tests/test_a.py": self.TWO.replace("test_two", "check_two")})
        self.assertEqual(self.removed(), ["test_two"])

    def test_a_deleted_file(self):
        self.project.remove("tests/test_a.py")
        self.assertEqual(self.removed(), ["test_one", "test_two"])

    def test_moved_to_another_test_file(self):
        self.project.write({"tests/test_a.py": self.ONE, "tests/test_b.py": self.TWO.replace("test_one", "test_three")})
        self.assertEqual(self.removed(), [])

    def test_a_file_that_no_longer_parses_says_nothing_about_its_tests(self):
        self.project.write({"tests/test_a.py": "def test_one(:\n"})
        self.assertEqual(self.removed(), [])

    def test_only_a_diff_can_show_that_something_is_gone(self):
        self.project.write({"tests/test_a.py": self.ONE})
        self.assertEqual(rules_of(tautology.run(self.project.context(everything=True))), [])


class ScriptTest(IsolatedCase):
    """Without a parser, these stay warnings."""

    def run_on(self, line, path="src/a.test.ts"):
        return tautology.run(self.workspace({path: f"import {{ f }} from './a'\n{line}\n"}).context(everything=True))

    def test_constant_assertions(self):
        for line in (
            "expect(true).toBe(true)",
            "expect(1).toEqual(1)",
            "expect('a').toBeTruthy()",
            'expect( "x" ).toBeTruthy( )',
        ):
            with self.subTest(line=line):
                result = self.run_on(line)
                self.assertEqual([(f.rule, f.severity, f.line) for f in result.findings], [("T002", "warn", 2)])
                self.assertEqual(result.findings[0].evidence["tier"], "lexical")

    def test_skipped(self):
        for line in ("it.skip('x', f)", "test.todo('x')", "describe.skip('x', f)", "xit('x', f)", "xdescribe('x', f)"):
            with self.subTest(line=line):
                self.assertEqual(rules_of(self.run_on(line)), ["T003"])

    def test_good_lines(self):
        for line in ("expect(f()).toBe(true)", "it('skips blanks', f)", "exit(1)", "expect(true).toBe(f())"):
            with self.subTest(line=line):
                self.assertEqual(rules_of(self.run_on(line)), [])

    def test_source_files_are_not_read_as_tests(self):
        self.assertEqual(self.run_on("expect(true).toBe(true)", path="src/a.ts").skipped, "no-tests-in-scope")


if __name__ == "__main__":
    unittest.main()
