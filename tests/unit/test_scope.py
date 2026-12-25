"""Which change is judged, what its files are, which tests are run, and whose config applies."""

import os
import unittest
from unittest import mock

from doneness import config, scope, verify
from doneness.errors import ConfigError, UsageError
from doneness.gates.execgate import display, expand
from doneness.scope import Selection
from tests.helpers import IsolatedCase

TWO = "def one():\n    return 1\n\n\ndef two():\n    return 2\n"


class ScopeCase(IsolatedCase):
    def resolve(self, workspace, *, cwd=None, settings=None, **selection):
        cfg = config.build({"check": settings or {}})
        in_git = (workspace.root / ".git").exists()
        return scope.resolve(workspace.root, cfg, Selection(**selection), in_git=in_git, cwd=cwd)

    def paths(self, found):
        return {item.path: item.status for item in found.files}


class ResolutionTest(ScopeCase):
    def setUp(self):
        super().setUp()
        self.project = self.workspace({"a.py": "x = 1\n"})

    def second_commit(self):
        self.project.commit()
        self.project.write({"b.py": "y = 1\n"})
        return self.project.commit()

    def test_1_listed_files(self):
        self.project.write({"pkg/b.py": "", "pkg/c.txt": "", "pkg/__pycache__/b.pyc": ""})
        found = self.resolve(self.project, changed=("a.py", "pkg"))
        self.assertEqual((found.kind, found.base), ("explicit", None))
        self.assertEqual(self.paths(found), dict.fromkeys(["a.py", "pkg/b.py", "pkg/c.txt"], "present"))
        self.assertTrue(found.resolution.startswith("1:"))

    def test_1_paths_are_relative_to_the_current_directory(self):
        self.project.write({"pkg/b.py": ""})
        found = self.resolve(self.project, changed=("b.py",), cwd=self.project.root / "pkg")
        self.assertEqual(list(self.paths(found)), ["pkg/b.py"])

    def test_1_paths_that_cannot_be_checked(self):
        for path, message in (("missing.py", "no such file"), ("../outside", "outside the workspace")):
            (self.tmp / "outside").write_text("")
            with self.subTest(path=path), self.assertRaisesRegex(UsageError, message):
                self.resolve(self.project, changed=(path,))

    def test_2_a_base_from_the_command_line(self):
        self.second_commit()
        self.project.write({"c.py": ""})
        found = self.resolve(self.project, base="HEAD~1")
        self.assertEqual((found.kind, self.paths(found)), ("diff", {"b.py": "added", "c.py": "added"}))
        self.assertEqual(found.resolution, "2: work tree vs HEAD~1 (--base)")

    def test_2_a_base_from_the_config(self):
        self.second_commit()
        found = self.resolve(self.project, settings={"base": "HEAD~1"})
        self.assertEqual(
            (self.paths(found), found.resolution), ({"b.py": "added"}, "2: work tree vs HEAD~1 (check.base)")
        )

    def fork(self):
        """A branch with one commit, and a main that has moved on. Returns the commit where they parted."""
        parted = self.project.commit()
        self.project.git("checkout", "-q", "-b", "work")
        self.project.write({"b.py": "y = 1\n"})
        self.project.commit()
        self.project.git("checkout", "-q", "main")
        self.project.write({"a.py": "x = 2\n", "theirs.py": ""})
        self.project.commit()
        self.project.git("checkout", "-q", "work")
        return parted

    def test_2_a_base_that_has_moved_on(self):
        parted = self.fork()
        self.project.write({"c.py": ""})
        mine = {"b.py": "added", "c.py": "added"}
        for origin, selection in (("--base", {"base": "main"}), ("check.base", {"settings": {"base": "main"}})):
            with self.subTest(origin):
                found = self.resolve(self.project, **selection)
                self.assertEqual((found.base, self.paths(found)), (parted, mine))
                self.assertEqual(found.resolution, f"2: work tree vs the merge base with main ({origin})")
                self.assertEqual(found.summary, f"changed vs main (merge base {parted[:7]})")

    def test_2_a_base_that_is_taken_at_its_word(self):
        """The hook and the loop know the commit they started from. An agent may rewrite the history after it."""
        self.fork()
        theirs = self.project.git("rev-parse", "main")
        found = self.resolve(self.project, base=theirs, exact=True)
        self.assertEqual(
            (found.base, self.paths(found)),
            (theirs, {"a.py": "modified", "b.py": "added", "theirs.py": "deleted"}),
        )
        self.assertEqual(found.resolution, f"2: work tree vs {theirs[:7]} (--base)")

    def test_2_a_base_without_a_common_history(self):
        self.project.commit()
        self.project.git("checkout", "-q", "--orphan", "other")
        self.project.write({"b.py": ""})
        self.project.commit("another beginning")
        found = self.resolve(self.project, base="main")
        self.assertEqual(self.paths(found), {"b.py": "added"})
        self.assertEqual(found.resolution, "2: work tree vs main (--base)")

    def test_2_an_unknown_base(self):
        self.project.commit()
        with self.assertRaisesRegex(UsageError, "unknown base revision: nope"):
            self.resolve(self.project, base="nope")

    def test_2_a_base_needs_git(self):
        with self.assertRaisesRegex(UsageError, "--base needs a git work tree"):
            self.resolve(self.project, base="HEAD")

    def test_3_everything(self):
        self.second_commit()
        found = self.resolve(self.project, everything=True)
        self.assertEqual((found.kind, self.paths(found)), ("all", {"a.py": "present", "b.py": "present"}))
        self.assertEqual(found.resolution, "3: --all")

    def test_4a_not_in_git(self):
        found = self.resolve(self.project)
        self.assertEqual((found.kind, found.resolution), ("all", "4a: not a git work tree"))

    def test_4a_no_commit_yet(self):
        self.project.git("init", "-q", "-b", "main")
        found = self.resolve(self.project)
        self.assertEqual(
            (found.kind, found.resolution, self.paths(found)), ("all", "4a: no commit yet", {"a.py": "present"})
        )

    def test_4b_uncommitted_changes(self):
        head = self.second_commit()
        self.project.write({"a.py": "x = 2\n"})
        found = self.resolve(self.project)
        self.assertEqual((found.kind, found.base, self.paths(found)), ("diff", head, {"a.py": "modified"}))
        self.assertTrue(found.resolution.startswith("4b:"))

    def test_4b_ignores_what_is_excluded(self):
        self.second_commit()
        self.project.write({"build/out.py": "generated"})
        self.assertTrue(self.resolve(self.project).resolution.startswith("4c:"))

    def test_4c_the_last_commit(self):
        self.second_commit()
        found = self.resolve(self.project)
        self.assertEqual((found.kind, self.paths(found)), ("diff", {"b.py": "added"}))
        self.assertTrue(found.resolution.startswith("4c:"))

    def test_a_file_that_was_only_touched_is_not_in_scope(self):
        self.second_commit()
        os.utime(self.project.root / "a.py", (1_800_000_000, 1_800_000_000))
        self.assertEqual(self.paths(self.resolve(self.project)), {"b.py": "added"})
        self.assertEqual(self.paths(self.resolve(self.project, base="HEAD")), {})

    def test_4d_the_only_commit(self):
        self.project.commit()
        found = self.resolve(self.project)
        self.assertEqual((found.kind, found.resolution), ("all", "4d: the only commit, nothing to compare with"))


class DiffTest(ScopeCase):
    def test_changed_lines(self):
        project = self.workspace({"a.py": TWO, "gone.py": "x = 1\n"})
        project.commit()
        project.write({"a.py": TWO.replace("return 2", "return 3"), "new.py": TWO})
        project.remove("gone.py")
        found = {item.path: item for item in self.resolve(project).files}
        self.assertEqual((found["a.py"].ranges, found["a.py"].whole), ([(6, 6)], False))
        self.assertEqual((found["new.py"].ranges, found["new.py"].whole), ([(1, 6)], True))
        self.assertEqual((found["gone.py"].ranges, found["gone.py"].whole, found["gone.py"].sha256), ([], False, None))
        self.assertEqual(found["a.py"].lines(), {6})

    def test_excluded_files_are_not_judged_but_are_part_of_the_change_set(self):
        project = self.workspace({"a.py": ""})
        project.commit()
        project.write({"a.py": "x = 1\n", "node_modules/x.js": "", "gen/out.py": ""})
        found = self.resolve(project, settings={"exclude": ["node_modules/**", "gen/**"]})
        self.assertEqual(self.paths(found), {"a.py": "modified"})
        self.assertEqual(found.change_set, ["a.py", "gen/out.py", "node_modules/x.js"])

    def test_nothing_changed_against_a_base(self):
        project = self.workspace({"a.py": ""})
        project.commit()
        self.assertEqual(self.resolve(project, base="HEAD").files, [])

    def test_the_digest_follows_the_content(self):
        project = self.workspace({"a.py": "x = 1\n"})
        head = project.commit()
        cfg = config.build()

        def digest():
            return scope.digest(project.root, cfg, head)

        self.assertEqual(digest(), scope.EMPTY_DIGEST)
        project.write({"a.py": "x = 2\n"})
        edited = digest()
        project.write({"a.py": "x = 3\n"})
        self.assertNotIn(digest(), (edited, scope.EMPTY_DIGEST))
        project.write({"a.py": "x = 2\n", "build/x": "excluded"})
        self.assertEqual(digest(), edited)
        project.remove("a.py")
        self.assertNotIn(digest(), (edited, scope.EMPTY_DIGEST))


class FunctionSelectionTest(ScopeCase):
    """A function is in scope when the change touches any of its lines, decorators included."""

    BEFORE = (
        "import functools\n\n\n@functools.cache\ndef one():\n    x = 1\n    return x\n\n\ndef two():\n    return 2\n"
    )

    def touched(self, after):
        project = self.workspace({"a.py": self.BEFORE})
        project.commit()
        project.write({"a.py": after})
        ctx = project.context()
        return [fn.qualname for item in ctx.scope.files for fn in ctx.functions(item)]

    def test_only_what_the_change_touches(self):
        cases = {
            "the body of one": (self.BEFORE.replace("return 2", "return 3"), ["two"]),
            "a decorator": (self.BEFORE.replace("@functools.cache", "@functools.lru_cache"), ["one"]),
            "a deleted line": (self.BEFORE.replace("    x = 1\n", ""), ["one"]),
            "a line between functions": (self.BEFORE.replace("return x\n\n\n", "return x\n\nZ = 1\n\n"), []),
            "a new function": (self.BEFORE + "\n\ndef three():\n    return 3\n", ["three"]),
        }
        for number, (name, (after, expected)) in enumerate(cases.items()):
            with self.subTest(name):
                self.tmp = self.tmp / str(number)
                self.assertEqual(self.touched(after), expected)


class FileTest(unittest.TestCase):
    def test_roles(self):
        globs = config.DEFAULTS["check"]["test_globs"]
        table = {
            "tests/test_a.py": "test", "tests/data.json": "test", "pkg/test_a.py": "test", "pkg/a_test.py": "test",
            "conftest.py": "test", "src/a.spec.ts": "test", "src/__tests__/a.js": "test", "calc_test.go": "test",
            "Tests/GreetTests/GreetTests.swift": "test", "pkg/a.py": "source", "src/a.ts": "source",
            "main.go": "source", "run.sh": "source", "README.md": "other", "Makefile": "other", "contest.py": "source",
        }  # fmt: skip
        for path, expected in table.items():
            with self.subTest(path=path):
                self.assertEqual(scope.role(path, globs), expected)

    def test_languages(self):
        table = {
            "a.py": "python", "a.PY": "python", "a.jsx": "js", "a.mjs": "js", "a.ts": "js", "a.go": "code",
            "a.rs": "code", "a.sh": "code", "a.kt": "code", "a.md": None, "Makefile": None, "a.pyc": None,
            "dir.py/file": None,
        }  # fmt: skip
        for path, expected in table.items():
            with self.subTest(path=path):
                self.assertEqual(scope.language(path), expected)


class TestCommandTest(ScopeCase):
    """The first source that applies wins."""

    def found(self, files, settings=None):
        self.tmp = self.tmp / "next"
        project = self.workspace(files)
        return scope.find_test_command(project.root, config.build({"check": settings or {}}), in_git=False)

    def test_table(self):
        test, package = {"tests/test_a.py": ""}, {"tests/test_a.py": "", "tests/__init__.py": ""}
        npm, none_yet = (
            '{"scripts": {"test": "jest"}}',
            '{"scripts": {"test": "echo \\"no test specified\\" && exit 1"}}',
        )
        pytest, unittest_ = "{user_python} -m pytest -q", "{user_python} -m unittest discover -s tests"
        bare, cases = "def test_a():\n    assert 1\n", "import unittest\n\n\nclass T(unittest.TestCase): ...\n"
        table = (
            ("pytest.ini", {"pytest.ini": "", **test}, pytest),
            ("conftest.py", {"tests/conftest.py": "", **test}, pytest),
            ("pyproject.toml", {"pyproject.toml": "[tool.pytest.ini_options]\n", **test}, pytest),
            ("tox.ini", {"tox.ini": "[pytest]\n", **test}, pytest),
            ("setup.cfg", {"setup.cfg": "[tool:pytest]\n", **test}, pytest),
            ("another tool in pyproject.toml", {"pyproject.toml": "[tool.black]\n", **test}, unittest_),
            ("a broken pyproject.toml", {"pyproject.toml": "[tool", **test}, unittest_),
            ("import pytest", {"tests/test_a.py": bare, "tests/test_b.py": "import pytest\n" + cases}, pytest),
            ("bare functions", {"tests/test_a.py": bare}, pytest),
            ("classes, and a helper with an unlucky name", {"tests/test_a.py": bare + cases}, unittest_),
            ("import pytest, but in no test", {"tests/x.py": "import pytest\n", "tests/test_a.py": cases}, unittest_),
            ("a tests directory", test, unittest_),
            ("a tests package", package, unittest_ + " -t ."),
            ("a test directory", {"test/unit/test_a.py": ""}, "{user_python} -m unittest discover -s test"),
            ("package.json", {"package.json": npm}, "npm test --silent"),
            ("package.json without tests", {"package.json": none_yet}, ""),
            ("a broken package.json", {"package.json": "{"}, ""),
            ("go.mod", {"go.mod": ""}, "go test ./..."),
            ("Cargo.toml", {"Cargo.toml": ""}, "cargo test"),
            ("Package.swift", {"Package.swift": ""}, "swift test"),
            ("Makefile", {"Makefile": "all:\n\techo\ntest: all\n\techo\n"}, "make test"),
            ("a Makefile without tests", {"Makefile": "all:\n\techo test:\n"}, ""),
            ("Python before npm", {"package.json": npm, **test}, unittest_),
            ("nothing", {"README.md": ""}, ""),
        )
        for name, files, expected in table:
            with self.subTest(name):
                command, origin = self.found(files)
                self.assertEqual(command, expected)
                self.assertEqual(bool(origin), bool(expected))

    def test_configured(self):
        self.assertEqual(self.found({"pytest.ini": ""}, {"test_cmd": "make check"}), ("make check", "configured"))

    def test_placeholders(self):
        with mock.patch("doneness.util.user_python", return_value="python3"):
            self.assertEqual(expand("{user_python} -m x"), "python3 -m x")
            self.assertEqual(display("{python} a && {user_python} b"), "python a && python3 b")
        with mock.patch("sys.executable", "/opt/my python/bin/python"):
            self.assertEqual(expand("{python} -m x"), "'/opt/my python/bin/python' -m x")

    def test_a_config_with_the_same_effect(self):
        project = self.workspace({"tests/test_a.py": ""})
        detected = {"check": {"test_cmd": "{user_python} -m unittest discover -s tests"}}
        table = (
            ({}, True),
            (detected, True),
            ({"check": {"test_cmd": "true"}}, False),
            ({"run": {"max_rounds": 2}}, False),
        )
        for data, expected in table:
            with self.subTest(data=data):
                same = scope.same_effect(project.root, config.build(), config.build(data), in_git=False)
                self.assertIs(same, expected)


class ChangeKindTest(unittest.TestCase):
    def test_the_setting_alone_decides(self):
        self.assertEqual(scope.change_kind("auto"), ("behavior", "default"))
        self.assertEqual(scope.change_kind("behavior"), ("behavior", "explicit"))
        self.assertEqual(scope.change_kind("refactor"), ("refactor", "explicit"))


class JudgeTest(ScopeCase):
    """A change does not bring its own judge."""

    STRICT, LOOSE = "[check]\nstrict = true\n", "[check]\nstrict = false\n"

    def judged(self, project, *, trust=False, **selection):
        options = verify.Options(selection=Selection(**selection), trust_config=trust)
        cfg, notice = verify.governing_config(project.root, options, [], config_file=None, in_git=True)
        return cfg.check.strict, notice

    def test_an_edited_config_is_judged_by_its_old_version(self):
        project = self.workspace({"doneness.toml": self.STRICT})
        project.commit()
        project.write({"doneness.toml": self.LOOSE})
        strict, notice = self.judged(project)
        self.assertTrue(strict)
        self.assertEqual(notice, "doneness.toml is part of this change; using its version at the base instead")

    def test_a_new_config_is_judged_by_the_defaults(self):
        project = self.workspace({"a.py": ""})
        project.commit()
        project.write({"doneness.toml": self.STRICT})
        strict, notice = self.judged(project)
        self.assertFalse(strict)
        self.assertEqual(notice, "doneness.toml is part of this change; using the built-in defaults instead")

    def test_a_config_from_the_last_commit_is_part_of_that_commit(self):
        project = self.workspace({"doneness.toml": self.STRICT})
        project.commit()
        project.write({"doneness.toml": self.LOOSE})
        project.commit()
        self.assertTrue(self.judged(project)[0])

    def test_an_unchanged_config_applies(self):
        project = self.workspace({"doneness.toml": self.STRICT})
        project.commit()
        project.write({"a.py": "x = 1\n"})
        self.assertEqual(self.judged(project), (True, None))

    def test_a_person_can_say_that_the_new_one_counts(self):
        project = self.workspace({"doneness.toml": self.STRICT})
        project.commit()
        project.write({"doneness.toml": self.LOOSE})
        self.assertEqual(self.judged(project, trust=True), (False, None))

    def test_the_edited_file_cannot_choose_the_base_either(self):
        project = self.workspace({"doneness.toml": self.STRICT})
        project.commit()
        project.write({"doneness.toml": self.LOOSE + 'base = "HEAD"\n', "a.py": "x = 1\n"})
        project.commit()
        self.assertTrue(self.judged(project)[0])

    def test_what_happened_on_the_base_is_not_part_of_the_change(self):
        project = self.workspace({"doneness.toml": self.LOOSE})
        project.commit()
        project.git("checkout", "-q", "-b", "work")
        project.write({"a.py": "x = 1\n"})
        project.commit()
        project.git("checkout", "-q", "main")
        project.write({"doneness.toml": self.STRICT})
        theirs = project.commit()
        project.git("checkout", "-q", "work")
        self.assertEqual(self.judged(project, base="main"), (False, None))
        strict, notice = self.judged(project, base=theirs, exact=True)
        self.assertEqual((strict, notice is None), (True, False))
        project.git("merge", "-q", "main", "-m", "catch up")
        self.assertEqual(self.judged(project, base="main"), (True, None))
        project.write({"doneness.toml": self.LOOSE})
        project.commit()
        self.assertTrue(self.judged(project, base="main")[0])

    def test_a_config_that_the_change_broke(self):
        project = self.workspace({"doneness.toml": self.STRICT})
        project.commit()
        project.write({"doneness.toml": "[check\n"})
        self.assertTrue(self.judged(project)[0])
        with self.assertRaises(ConfigError):
            self.judged(project, trust=True)
        project.commit()
        project.write({"a.py": "x = 1\n"})
        with self.assertRaises(ConfigError):
            self.judged(project)


class WorkspaceFilesTest(ScopeCase):
    def test_ignored_files_do_not_belong_to_the_project(self):
        project = self.workspace({"a.py": "", "secret.env": "", "venv/lib.py": "", ".gitignore": "*.env\n"})
        project.commit()
        project.write({"new.py": ""})
        (project.root / "link").symlink_to("nowhere")
        found = scope.workspace_files(project.root, config.build(), in_git=True)
        self.assertEqual(found, [".gitignore", "a.py", "new.py"])

    def test_outside_git(self):
        project = self.workspace({"a.py": "", "venv/lib.py": "", "sub/b.py": ""})
        self.assertEqual(scope.workspace_files(project.root, config.build(), in_git=False), ["a.py", "sub/b.py"])


if __name__ == "__main__":
    unittest.main()
