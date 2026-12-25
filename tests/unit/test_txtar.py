"""The fixture format."""

import unittest

from doneness import txtar
from tests.helpers import IsolatedCase

ARCHIVE = """\
What this fixture is about.
-- case.toml --
id = "F05"
-- base/empty.txt --
-- change/pkg/mödule.py --
x = "ü"
-- not a marker
 -- also/not --
"""


class ParseTest(unittest.TestCase):
    def test_members_in_order(self):
        archive = txtar.parse(ARCHIVE)
        self.assertEqual(list(archive.members), ["case.toml", "base/empty.txt", "change/pkg/mödule.py"])
        self.assertEqual(archive.first(), ("case.toml", 'id = "F05"\n'))

    def test_comment_before_the_first_member(self):
        self.assertEqual(txtar.parse(ARCHIVE).comment, "What this fixture is about.\n")

    def test_empty_member(self):
        self.assertEqual(txtar.parse(ARCHIVE).members["base/empty.txt"], "")

    def test_lines_that_merely_resemble_a_marker(self):
        text = txtar.parse(ARCHIVE).members["change/pkg/mödule.py"]
        self.assertEqual(text, 'x = "ü"\n-- not a marker\n -- also/not --\n')

    def test_last_member_without_a_newline(self):
        self.assertEqual(txtar.parse("-- a --\nno newline").members, {"a": "no newline"})

    def test_only_newlines_end_a_line(self):
        content = "a\x0cb\u2028c\n"
        self.assertEqual(txtar.parse(f"-- a --\n{content}").members, {"a": content})

    def test_no_members(self):
        archive = txtar.parse("just text\n")
        self.assertIsNone(archive.first())
        self.assertEqual(archive.members, {})

    def test_duplicate_member(self):
        with self.assertRaisesRegex(txtar.TxtarError, "duplicate member: 'a'"):
            txtar.parse("-- a --\n-- a --\n")

    def test_unsafe_paths(self):
        for path in ("/etc/passwd", "../up", "a/../../b", "a//b", "./a", "a\\b", "a/"):
            with self.subTest(path=path), self.assertRaises(txtar.TxtarError):
                txtar.parse(f"-- {path} --\n")

    def test_trees(self):
        archive = txtar.parse(ARCHIVE)
        self.assertEqual(archive.tree("change"), {"pkg/mödule.py": archive.members["change/pkg/mödule.py"]})
        self.assertEqual(archive.tree("chan"), {})
        self.assertEqual(archive.directories(), ["base", "change"])


class DiskTest(IsolatedCase):
    def test_materialise(self):
        written = txtar.materialise({"a/b/c.txt": "ü\r\n", "d": ""}, self.tmp / "out")
        self.assertEqual(written, ["a/b/c.txt", "d"])
        self.assertEqual((self.tmp / "out/a/b/c.txt").read_bytes(), "ü\r\n".encode())
        self.assertEqual((self.tmp / "out/d").read_bytes(), b"")

    def test_materialise_refuses_to_leave_the_directory(self):
        with self.assertRaises(txtar.TxtarError):
            txtar.materialise({"../escaped": "x"}, self.tmp / "out")
        self.assertFalse((self.tmp / "escaped").exists())

    def test_load_keeps_carriage_returns(self):
        (self.tmp / "case.txtar").write_bytes(b"-- a --\r\none\r\n")
        self.assertEqual(txtar.load(self.tmp / "case.txtar").members, {"a": "one\r\n"})


if __name__ == "__main__":
    unittest.main()
