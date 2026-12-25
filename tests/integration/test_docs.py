"""Examples in the documentation are tried out, because somebody will copy them."""

import json
import re
import shlex
import unittest

from tests.helpers import REPO, IsolatedCase, run_cli


def example(page, start):
    """The code block of a page that begins with ``start``."""
    blocks = re.findall(r"(?ms)^```\w*\n(.*?)^```", (REPO / "docs" / page).read_text(encoding="utf-8"))
    return next(block for block in blocks if block.startswith(start))


class ExampleTest(IsolatedCase):
    def test_the_benchmark_case(self):
        corpus = self.tmp / "cases"
        corpus.mkdir()
        (corpus / "F02-not-implemented-stub.txtar").write_text(
            example("benchmark.md", "-- case.toml --"), encoding="utf-8"
        )
        code, out, err = run_cli(["bench", "--corpus", str(corpus), "--check"], self.tmp)
        self.assertEqual((code, out.splitlines()[-1]), (0, "bench --check: 1/1 cases as expected"), out + err)

    def test_the_scenario(self):
        project = self.workspace({"greet.sh": "echo hello\n", "tests/run.sh": '[ "$(sh greet.sh)" = hi ]\n'})
        project.commit()
        path = self.tmp / "small.txtar"
        path.write_text(example("adapters.md", "-- scenario.json --"), encoding="utf-8")
        code, out, err = run_cli(["run", "--scenario", str(path), "--format", "json"], project.root)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["outcome"]["reason"], "approved")
        self.assertEqual(project.read("greet.sh"), "echo hi\n")

    def test_the_commands_that_the_documents_name_exist(self):
        for page in [REPO / "README.md", REPO / "CONTRIBUTING.md", *(REPO / "docs").glob("*.md")]:
            for block in re.findall(r"(?ms)^```bash\n(.*?)^```", page.read_text(encoding="utf-8")):
                for line in block.replace("\\\n", " ").splitlines():
                    words = shlex.split(line, comments=True)
                    if "doneness" not in words[:3] or words[0] in ("git", "cd"):
                        continue
                    flags = [word for word in words[words.index("doneness") + 1 :] if word.startswith("--")]
                    command = words[words.index("doneness") + 1]
                    with self.subTest(page=page.name, line=line):
                        code, text, _ = run_cli([command, "--help"], self.tmp)
                        self.assertEqual(code, 0)
                        for flag in flags[: flags.index("--") if "--" in flags else None]:
                            self.assertRegex(text, rf"{flag}\b")


if __name__ == "__main__":
    unittest.main()
