"""The demo is a promise that the README makes, so its lines are checked like an interface."""

import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from doneness import demo, util
from tests.helpers import REPO, IsolatedCase, run_cli

LINES = {
    "fake": (
        'doneness demo · "fake" — an agent says it is done. Is it?',
        'agent says  "DONE: Implemented parse_invoice(), apply_tax() and export_csv(). All 4 tests pass."',
        "4 tests ran, 4 passed",
        "1 of 3 changed functions verified",
        "stubbed out → 4/4 tests still pass",
        "NOT DONE · 3 blocking · 2 gaps",
        "the claim was true: all 4 tests do pass",
        "reproduced: the tests pass with parse_invoice gutted.",
    ),
    "loop": ("R002 negative-amounts", "✔ approve", "DONE in 3 rounds · 0 swaps · 5 agent steps",
             'the agent said "done" three times; it was true once.'),
    "swap": ("same blocker · fix 2 of 2",
             "⇄ swap   mock:a could not fix P001 parse_invoice in 2 attempts → mock:b now writes, mock:a reviews",
             "DONE in 4 rounds · 1 swap · 5 agent steps"),
    "guard": ("> 200 MB cap (whole process group)", "(idle timeout)",
              "DONE in 1 round · 2 guardrail trips · 4 agent steps",
              "nothing left behind: both killed process groups are empty"),
}  # fmt: skip


def without_details(text):
    """What a story prints, without the times, the name of its directory and the width of the columns."""
    text = re.sub(r"\d+\.\d+ ?s\b", "0s", text)
    return re.sub(r"[ \t]+", " ", re.sub(r"\S*/doneness-demo-\w+", "WORKSPACE", text)).strip()


def quoted(story):
    """The output of a story as the README shows it."""
    blocks = re.findall(r"(?ms)^```text\n(.*?)^```", (REPO / "README.md").read_text(encoding="utf-8"))
    return without_details(next(block for block in blocks if block.startswith(f'doneness demo · "{story}"')))


class DemoCase(IsolatedCase):
    def play(self, *argv):
        home = self.tmp / "home"
        home.mkdir(exist_ok=True)
        with (
            mock.patch.dict(os.environ, {"HOME": str(home), "TMPDIR": str(self.tmp)}),
            mock.patch("tempfile.tempdir", str(self.tmp)),
        ):
            self.code, self.out, self.err = run_cli(["demo", *argv], self.tmp)
        self.assertEqual(list(home.iterdir()), [])  # nothing is left in anybody's home directory
        return self.code

    def left_over(self):
        return list(self.tmp.glob("doneness-demo-*"))


class AllStoriesTest(DemoCase):
    def test_one_after_the_other(self):
        self.assertEqual(self.play("all", "--clean"), 0, self.out + self.err)
        for lines in LINES.values():
            for line in lines:
                self.assertIn(line, self.out)
        self.assertIn(quoted("swap"), without_details(self.out))
        self.assertEqual(self.left_over(), [])
        self.assertEqual(self.out.count("next "), 1)


class DefaultStoryTest(DemoCase):
    def test_what_it_prints_and_what_it_leaves(self):
        self.assertEqual(self.play(), 0, self.out + self.err)
        for line in LINES["fake"]:
            self.assertIn(line, self.out)
        self.assertIn(quoted("fake"), without_details(self.out))
        self.assertNotIn("\x1b", self.out)
        kept = self.left_over()
        self.assertEqual(len(kept), 1)
        self.assertRegex(self.out, rf"next +cd {re.escape(str(kept[0]))} && .*doneness check +run the gate yourself")
        # What it suggests works, and finds the same.
        code, out, _ = run_cli(["check"], kept[0])
        self.assertEqual(code, 1)
        self.assertIn("NOT DONE · 3 blocking · 2 gaps", out)

    def test_as_json(self):
        self.assertEqual(self.play("--clean", "--format", "json"), 0)
        story = json.loads(self.out)["stories"][0]
        self.assertEqual((story["story"], story["as_scripted"], story["workspace"]), ("fake", True, None))
        self.assertIn("reproduced", self.err)


class CircumstanceTest(DemoCase):
    def test_a_story_that_takes_another_course(self):
        with mock.patch.dict(demo._PLAYERS, {"check": lambda stage: stage.actual.update(verdict="DONE", rules=[])}):
            self.assertEqual(self.play("--clean"), 1)
        self.assertIn("the demo did not behave as scripted — this is a bug", self.out)

    def test_pauses_are_for_people(self):
        for argv, paced in (([], False), (["--pace"], True), (["--no-pace"], False)):
            with self.subTest(argv=argv), mock.patch.object(demo, "play", return_value=[]) as play:
                self.play(*argv)
                self.assertEqual(play.call_args.kwargs["pace"], paced)

    def test_without_git(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.tmp)}):
            self.assertEqual(self.play(), 2)
        self.assertIn("git is not on PATH; install it", self.err)

    def test_the_git_configuration_of_the_user_does_not_matter(self):
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
        (hooks / "pre-commit").chmod(0o755)
        settings = self.tmp / "gitconfig"
        settings.write_text(f"[core]\n\thooksPath = {hooks}\n[commit]\n\tgpgsign = true\n[diff]\n\tnoprefix = true\n")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(settings)}):
            self.assertEqual(self.play("--clean"), 0, self.out + self.err)


class DataTest(unittest.TestCase):
    def test_what_ships_with_the_package(self):
        self.assertEqual(demo.data_dir(), Path(util.__file__).parent / "data")
        self.assertEqual(sorted(path.stem for path in (demo.data_dir() / "scenarios").iterdir()), sorted(demo.STORIES))


if __name__ == "__main__":
    unittest.main()
