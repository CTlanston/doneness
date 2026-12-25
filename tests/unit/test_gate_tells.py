"""B003 and B004: what the code says about itself."""

import unittest

from doneness.gates import tells
from tests.helpers import IsolatedCase

# Two lines per pattern that match, in the order of ``tells.PATTERNS``.
TELLS = (
    ("In a real implementation this would call the API", "in a real world setup"),
    ("in production, this would be cached", "In practice you should validate"),
    ("for now, return a constant", "For now just hard-code the rate"),
    ("placeholder implementation", "MOCK LOGIC"),
    ("not yet implemented", "Not Yet Implemented"),
    ("to be implemented by the next sprint", "To Be Implemented"),
    ("TODO: implement", "todo implement this"),
    ("hard-coded for now", "hardcoded until the table exists"),
    ("this would normally query the database", "this should actually retry"),
)
HARMLESS = (
    "a realistic implementation", "in production we use postgres", "returns for nowhere",
    "placeholder text of the field", "the stubborn logic", "implemented in C", "hard-coded by the standard",
    "this would normalise the input",
)  # fmt: skip


class TellsTest(IsolatedCase):
    def run_on(self, files):
        return tells.run(self.workspace(files).context(everything=True))

    def test_every_pattern(self):
        self.assertEqual(len(TELLS), len(tells.PATTERNS))
        for number, lines in enumerate(TELLS):
            for line in lines:
                with self.subTest(line=line):
                    result = self.run_on({"a.py": f"x = 1\n# {line}\n"})
                    self.assertEqual([(f.rule, f.line, f.key) for f in result.findings], [("B003", 2, str(number))])
                    self.assertEqual(result.findings[0].evidence, {"line_text": f"# {line}", "pattern": number})
                    self.assertEqual((result.findings[0].severity, result.status), ("warn", "pass"))

    def test_harmless_lines(self):
        for line in HARMLESS:
            with self.subTest(line=line):
                self.assertEqual(self.run_on({"a.py": f"# {line}\n"}).findings, [])

    def test_markers(self):
        source = "".join(f"# {word}: later\n" for word in ("TODO", "fixme", "XXX", "Hack"))
        result = self.run_on({"a.py": source + "# methodology of shacks\n"})
        self.assertEqual(
            [(f.rule, f.key) for f in result.findings], [("B004", k) for k in ("TODO", "FIXME", "XXX", "HACK")]
        )
        self.assertEqual({f.severity for f in result.findings}, {"info"})

    def test_a_marker_on_a_telling_line_counts_once(self):
        result = self.run_on({"a.py": "# TODO: implement\n"})
        self.assertEqual([f.rule for f in result.findings], ["B003"])

    def test_every_language_but_no_tests_and_no_prose(self):
        text = "// not yet implemented\n"
        result = self.run_on({"a.go": text, "b.rs": text, "tests/a.js": text, "README.md": text})
        self.assertEqual([f.file for f in result.findings], ["a.go", "b.rs"])
        self.assertEqual(self.run_on({"a.go": "", "b.rs": ""}).stats, {"files": 2})

    def test_nothing_to_scan(self):
        self.assertEqual(self.run_on({"README.md": "to be implemented\n"}).skipped, "no-source-files")

    def test_only_changed_lines(self):
        workspace = self.workspace({"a.py": "# placeholder logic\nx = 1\n"})
        workspace.commit()
        workspace.write({"a.py": "# placeholder logic\nx = 1\n# dummy logic\n"})
        self.assertEqual([f.line for f in tells.run(workspace.context()).findings], [3])

    def test_the_quoted_line_does_not_leak_paths(self):
        workspace = self.workspace()
        workspace.write({"a.py": f"# for now, use {workspace.root}/data\n"})
        finding = tells.run(workspace.context(everything=True)).findings[0]
        self.assertEqual(finding.evidence["line_text"], "# for now, use ./data")


if __name__ == "__main__":
    unittest.main()
