"""Reading git, whatever the repository, the file names and the environment look like."""

import os
import unittest
from pathlib import Path
from unittest import mock

from doneness import gitio
from doneness.errors import GitError
from tests.helpers import IsolatedCase


def changes(workspace, base="HEAD"):
    return {change.path: change.status for change in gitio.changes(workspace.root, base)}


class RepositoryTest(IsolatedCase):
    def test_top_level_from_below(self):
        workspace = self.workspace({"pkg/sub/a.py": ""})
        workspace.commit()
        self.assertEqual(gitio.toplevel(workspace.root / "pkg" / "sub"), workspace.root)

    def test_outside_a_repository(self):
        self.assertIsNone(gitio.toplevel(self.tmp))

    def test_a_variable_from_an_outer_git_hook_is_ignored(self):
        workspace = self.workspace({"a.py": "x = 1\n"})
        first = workspace.commit()
        with mock.patch.dict(os.environ, {"GIT_DIR": "/nonexistent", "GIT_WORK_TREE": "/", "GIT_INDEX_FILE": "/x"}):
            self.assertEqual(gitio.toplevel(workspace.root), workspace.root)
            self.assertEqual(gitio.head(workspace.root), first)
            self.assertEqual(changes(workspace), {})

    def test_without_git_installed(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.tmp)}):
            self.assertIsNone(gitio.toplevel(self.tmp))
            self.assertIsNone(gitio.version())
            with self.assertRaisesRegex(GitError, "git is not installed"):
                gitio.files(self.tmp)

    def test_a_failing_command_says_why(self):
        with self.assertRaisesRegex(GitError, "git ls-files failed: .*not a git repository"):
            gitio.files(self.tmp)

    def test_version(self):
        self.assertRegex(gitio.version(), r"\A\d+\.\d+")


class RevisionTest(IsolatedCase):
    def test_resolution(self):
        workspace = self.workspace({"a.py": "x = 1\n"})
        first = workspace.commit()
        workspace.write({"a.py": "x = 2\n"})
        second = workspace.commit()
        workspace.git("tag", "v1", first)
        for revision, expected in (
            ("HEAD", second),
            ("HEAD~1", first),
            ("v1", first),
            (first[:10], first),
            ("main", second),
        ):
            with self.subTest(revision=revision):
                self.assertEqual(gitio.resolve(workspace.root, revision), expected)
        for revision in ("HEAD~2", "nope", "-h", "HEAD:a.py"):
            with self.subTest(revision=revision):
                self.assertIsNone(gitio.resolve(workspace.root, revision))

    def test_no_commit_yet(self):
        workspace = self.workspace({"a.py": ""})
        workspace.git("init", "-q", "-b", "main")
        self.assertIsNone(gitio.head(workspace.root))
        self.assertEqual(gitio.branch(workspace.root), "main")
        self.assertTrue(gitio.is_dirty(workspace.root))

    def test_detached_head_has_no_branch(self):
        workspace = self.workspace({"a.py": ""})
        workspace.git("init", "-q", "-b", "main")
        workspace.git("checkout", "-q", "--detach", workspace.commit())
        self.assertIsNone(gitio.branch(workspace.root))

    def test_distance_to_an_ancestor(self):
        workspace = self.workspace({"a.py": ""})
        first = workspace.commit()
        workspace.commit()
        workspace.commit()
        self.assertEqual(gitio.commits_since(workspace.root, first), 2)
        workspace.git("checkout", "-q", "--orphan", "other")
        workspace.commit("another beginning")
        self.assertIsNone(gitio.commits_since(workspace.root, first))

    def test_where_two_histories_parted(self):
        workspace = self.workspace({"a.py": ""})
        first = workspace.commit()
        workspace.git("checkout", "-q", "-b", "work")
        mine = workspace.commit("mine")
        self.assertEqual(gitio.merge_base(workspace.root, first), first)
        self.assertEqual(gitio.merge_base(workspace.root, mine), mine)
        workspace.git("checkout", "-q", "main")
        theirs = workspace.commit("theirs")
        workspace.git("checkout", "-q", "work")
        self.assertEqual(gitio.merge_base(workspace.root, theirs), first)
        workspace.git("checkout", "-q", "--orphan", "other")
        self.assertIsNone(gitio.merge_base(workspace.root, theirs))  # no commit yet
        workspace.commit("another beginning")
        self.assertIsNone(gitio.merge_base(workspace.root, theirs))

    def test_the_commit_that_added_a_file(self):
        workspace = self.workspace({"a.py": ""})
        first = workspace.commit()
        self.assertIsNone(gitio.commit_that_added(workspace.root, "b.toml", first))
        workspace.write({"b.toml": "x = 1\n", "docs/c.md": ""})
        added = workspace.commit()
        workspace.write({"b.toml": "x = 2\n"})
        workspace.commit()
        self.assertEqual(gitio.commit_that_added(workspace.root, "b.toml", first), added)
        self.assertEqual(gitio.files_of_commit(workspace.root, added), ["b.toml", "docs/c.md"])
        self.assertEqual(gitio.files_of_commit(workspace.root, first), ["a.py"])


class ChangeTest(IsolatedCase):
    def test_modified_deleted_added_and_untracked(self):
        workspace = self.workspace({"kept.py": "1\n", "edited.py": "1\n", "gone.py": "1\n", ".gitignore": "*.log\n"})
        workspace.commit()
        workspace.write({"edited.py": "2\n", "new.py": "1\n", "staged.py": "1\n", "noise.log": "x"})
        workspace.git("add", "staged.py")
        workspace.remove("gone.py")
        expected = {"edited.py": "modified", "gone.py": "deleted", "new.py": "added", "staged.py": "added"}
        self.assertEqual(changes(workspace), expected)
        self.assertTrue(gitio.is_dirty(workspace.root))

    def test_unusual_names(self):
        names = ["with space.py", "naïve/ünïcode.py", 'quote".py', "tab\there.py", "new\nline.py", "-dash.py"]
        workspace = self.workspace({"a.py": ""})
        workspace.commit()
        workspace.write(dict.fromkeys(names, "x = 1\n"))
        self.assertEqual(changes(workspace), dict.fromkeys(names, "added"))
        workspace.commit()
        self.assertEqual(changes(workspace, "HEAD~1"), dict.fromkeys(names, "added"))
        self.assertEqual(gitio.files(workspace.root), sorted(["a.py", *names]))
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(gitio.show(workspace.root, "HEAD", name), b"x = 1\n")

    def test_a_name_that_is_not_utf8(self):
        workspace = self.workspace({"a.py": ""})
        workspace.commit()
        try:
            Path(os.fsdecode(os.fsencode(workspace.root) + b"/caf\xe9.py")).write_text("x = 1\n")
        except OSError:
            self.skipTest("this file system accepts only UTF-8 names")
        self.assertEqual(changes(workspace), {os.fsdecode(b"caf\xe9.py"): "added"})

    def test_a_rename_is_a_deletion_and_an_addition(self):
        workspace = self.workspace({"old.py": "x = 1\n" * 50})
        workspace.commit()
        workspace.git("mv", "old.py", "new.py")
        self.assertEqual(changes(workspace), {"old.py": "deleted", "new.py": "added"})

    def test_removed_from_the_index_but_still_there(self):
        workspace = self.workspace({"a.py": "x = 1\n"})
        workspace.commit()
        workspace.git("rm", "-q", "--cached", "a.py")
        self.assertEqual(changes(workspace), {"a.py": "modified"})

    def test_a_file_written_again_with_the_same_content_is_no_change(self):
        names = ["a.py", "with space.py", "größe.py"]
        workspace = self.workspace(dict.fromkeys(names, "x = 1\n") | {"run.sh": "echo\n", "b.py": "y = 1\n"})
        (workspace.root / "link").symlink_to("a.py")
        workspace.commit()
        index = (workspace.root / ".git" / "index").read_bytes()
        (workspace.root / "link").unlink()
        (workspace.root / "link").symlink_to("a.py")
        for name in [*names, "run.sh", "b.py"]:
            os.utime(workspace.root / name, (1_800_000_000, 1_800_000_000))
        os.utime(workspace.root / "link", (1_800_000_000, 1_800_000_000), follow_symlinks=False)
        self.assertEqual(changes(workspace), {})
        self.assertEqual((workspace.root / ".git" / "index").read_bytes(), index)

        (workspace.root / "run.sh").chmod(0o755)
        (workspace.root / "link").unlink()
        (workspace.root / "link").symlink_to("b.py")
        workspace.write({"b.py": "y = 2\n"})
        self.assertEqual(changes(workspace), {"b.py": "modified", "link": "modified", "run.sh": "modified"})

    def test_what_is_staged_does_not_decide(self):
        workspace = self.workspace({"a.py": "x = 1\n", "b.py": "y = 1\n"})
        workspace.commit()
        workspace.write({"a.py": "x = 2\n", "b.py": "y = 2\n"})
        workspace.git("add", "-A")
        workspace.write({"b.py": "y = 1\n"})
        for name in ("a.py", "b.py"):
            os.utime(workspace.root / name, (1_800_000_000, 1_800_000_000))
        self.assertEqual(changes(workspace), {"a.py": "modified"})

    def test_line_ending_conversion_is_no_change(self):
        workspace = self.workspace({".gitattributes": "*.txt text eol=crlf\n", "a.txt": "one\r\ntwo\r\n"})
        workspace.commit()
        os.utime(workspace.root / "a.txt", (1_800_000_000, 1_800_000_000))
        self.assertEqual(workspace.git("cat-file", "-p", "HEAD:a.txt"), "one\ntwo")
        self.assertEqual(changes(workspace), {})

    def test_a_clean_tree(self):
        workspace = self.workspace({"a.py": ""})
        workspace.commit()
        self.assertEqual(changes(workspace), {})
        self.assertFalse(gitio.is_dirty(workspace.root))


class ContentTest(IsolatedCase):
    def test_hunk_headers(self):
        table = (
            (b"@@ -0,0 +1,3 @@", [(1, 3)]),
            (b"@@ -5 +5 @@ def f():", [(5, 5)]),  # an omitted count is one line
            (b"@@ -5,2 +4,0 @@", [(4, 4)]),  # a pure deletion still touches the line it happened at
            (b"@@ -1,2 +0,0 @@", [(1, 1)]),
            (b"@@ -1 +1,2 @@\n+a\n+b\n@@ -9,3 +10 @@\n", [(1, 2), (10, 10)]),
            (b"+@@ -1 +1 @@ is only text here", []),
            (b"", []),
        )
        for diff, expected in table:
            with self.subTest(diff=diff):
                self.assertEqual(gitio.parse_hunks(diff), expected)

    def test_changed_lines_of_a_file(self):
        workspace = self.workspace({"a.py": "".join(f"line {n}\n" for n in range(1, 11))})
        workspace.commit()
        lines = workspace.read("a.py").splitlines(keepends=True)
        lines[1] = "edited\n"
        del lines[5]
        workspace.write({"a.py": "".join([*lines, "one more\n"])})
        self.assertEqual(gitio.changed_lines(workspace.root, "HEAD", "a.py"), [(2, 2), (5, 5), (10, 10)])

    def test_show_returns_bytes(self):
        workspace = self.workspace({"data.bin": b"\x00\xff\r\n"})
        workspace.commit()
        workspace.write({"data.bin": b"new"})
        self.assertEqual(gitio.show(workspace.root, "HEAD", "data.bin"), b"\x00\xff\r\n")
        self.assertIsNone(gitio.show(workspace.root, "HEAD", "missing.bin"))

    def test_modes(self):
        workspace = self.workspace({"run.sh": "", "a.py": ""})
        (workspace.root / "run.sh").chmod(0o755)
        workspace.commit()
        self.assertEqual(gitio.file_mode(workspace.root, "HEAD", "run.sh"), 0o755)
        self.assertEqual(gitio.file_mode(workspace.root, "HEAD", "a.py"), 0o644)
        self.assertIsNone(gitio.file_mode(workspace.root, "HEAD", "missing"))

    def test_whether_a_mode_changed(self):
        workspace = self.workspace({"a.py": "x = 1\n", "b.py": "", "c.py": ""})
        workspace.commit()
        workspace.write({"a.py": "x = 2\n", "new.sh": "", "b.py": " mode change \n"})
        self.assertFalse(gitio.modes_changed(workspace.root, "HEAD"))
        (workspace.root / "a.py").chmod(0o755)
        self.assertTrue(gitio.modes_changed(workspace.root, "HEAD"))
        workspace.commit()
        self.assertFalse(gitio.modes_changed(workspace.root, "HEAD"))
        self.assertTrue(gitio.modes_changed(workspace.root, "HEAD~1"))
        workspace.remove("c.py")
        (workspace.root / "c.py").symlink_to("b.py")
        self.assertTrue(gitio.modes_changed(workspace.root, "HEAD"))

    def test_submodules_that_git_is_told_to_ignore(self):
        workspace = self.workspace({"a.py": "x = 1\n"})
        vendor = self.workspace({"lib.py": "x = 1\n"}, name="project/vendor")
        vendor.commit()
        workspace.commit()
        workspace.git("config", "diff.ignoreSubmodules", "all")
        workspace.write({"a.py": "x = 2\n", "vendor/new.py": ""})
        self.assertEqual(gitio.changed_submodules(workspace.root, "HEAD"), [])
        vendor.write({"lib.py": "x = 2\n"})
        self.assertEqual(gitio.changed_submodules(workspace.root, "HEAD"), ["vendor"])
        vendor.commit()
        self.assertEqual(gitio.changed_submodules(workspace.root, "HEAD"), ["vendor"])
        self.assertEqual(changes(workspace), {"a.py": "modified"})  # what is judged still follows the settings

    def test_the_users_diff_settings_do_not_matter(self):
        workspace = self.workspace({"a.py": "x = 1\n"})
        workspace.commit()
        for key, value in (
            ("color.ui", "always"),
            ("diff.external", "false"),
            ("diff.noprefix", "true"),
            ("diff.renames", "copies"),
        ):
            workspace.git("config", key, value)
        workspace.write({"a.py": "x = 2\n"})
        patch = gitio.diff_text(workspace.root, "HEAD", ["a.py"]).decode()
        self.assertIn("--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n", patch)
        self.assertEqual(changes(workspace), {"a.py": "modified"})


if __name__ == "__main__":
    unittest.main()
