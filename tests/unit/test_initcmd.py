"""``doneness init``: one file, two snippets, and nothing else touched."""

import json
import re
import tomllib
import unittest

from doneness import config, initcmd, util
from doneness.errors import UsageError
from tests.helpers import BILLING, IsolatedCase, run_cli


class ConfigTextTest(unittest.TestCase):
    def test_it_changes_nothing(self):
        self.assertEqual(config.build(tomllib.loads(initcmd.config_text(""))).sha256, config.build().sha256)

    def test_the_comments_are_the_defaults(self):
        """Take the leading ``# `` off every commented setting, and the file still says what the defaults say."""
        active = re.sub(r"(?m)^# (?=[a-z_0-9]+\s*=|\[|\]|\s+\")", "", initcmd.config_text(""))
        self.assertGreater(active.count(" = "), 50)
        self.assertEqual(config.build(tomllib.loads(active)).sha256, config.build().sha256)

    def test_the_test_command(self):
        for command in ("make test", 'say "hi" \\ there', "{user_python} -m pytest -q"):
            with self.subTest(command=command):
                self.assertEqual(tomllib.loads(initcmd.config_text(command))["check"]["test_cmd"], command)


class RunTest(IsolatedCase):
    def test_a_project_with_tests(self):
        project = self.workspace(dict(BILLING))
        project.commit()
        found = project.snapshot()
        code, out, _ = run_cli(["init"], project.root)
        self.assertEqual(code, 0)
        self.assertRegex(
            out, r"\AWrote doneness\.toml\. Tests run with `\S+ -m unittest discover -s tests -t \.` \(.+\)\.\n"
        )
        self.assertEqual(set(project.snapshot()) - set(found), {"doneness.toml"})
        self.assertIn("unittest discover", config.load(project.root).check.test_cmd)
        self.assertEqual(run_cli(["check"], project.root)[0], 0)  # the next step it suggests works

    def test_a_project_without_tests(self):
        project = self.workspace({"a.py": "x = 1\n"})
        text = initcmd.run(project.root, in_git=False, force=False)
        self.assertIn("No test command was found", text)
        self.assertIn('test_cmd   = ""', project.read("doneness.toml"))
        self.assertFalse((project.root / util.STATE_DIR / "hook_state.json").exists())

    def test_an_existing_file_is_kept(self):
        project = self.workspace({"doneness.toml": "[check]\nstrict = true\n"})
        with self.assertRaisesRegex(UsageError, "exists already; --force overwrites it"):
            initcmd.run(project.root, in_git=False, force=False)
        self.assertEqual(project.read("doneness.toml"), "[check]\nstrict = true\n")
        initcmd.run(project.root, in_git=False, force=True)
        self.assertNotIn("\nstrict = true", project.read("doneness.toml"))

    def test_the_snippets(self):
        text = initcmd.run(self.workspace({"a.py": "x = 1\n"}).root, in_git=False, force=False)
        hook = json.loads(next(line for line in text.splitlines() if line.strip().startswith('{"hooks"')))
        entry = hook["hooks"]["Stop"][0]["hooks"][0]
        self.assertEqual((entry["type"], entry["timeout"]), ("command", 300))
        self.assertTrue(entry["command"].endswith("doneness check --hook stop"))
        self.assertGreater(entry["timeout"], config.DEFAULTS["hook"]["timeout_s"])
        self.assertIn('doneness check --base "origin/$GITHUB_BASE_REF"', text)
        self.assertIn("fetch-depth: 0", text)  # without the history there is no base
        self.assertIn("pip install -r requirements.txt", text)
        self.assertNotIn("--trust", text)  # both flags are for a person who has looked at the change
        self.assertNotIn("${{", text)  # an expression in a shell command is an injection waiting to happen
        self.assertIn("never `pull_request_target`", text)


if __name__ == "__main__":
    unittest.main()
