"""Counting tests from what a runner prints.

Each file in ``fixtures/runner_output`` is the output of one runner in one situation. Its first line says what has
to be found in the rest: ``<runner> <total> passed=… failed=… errors=… skipped=…``, or ``none``.
"""

import unittest

from doneness.testparse import Counts, parse_junit, parse_output
from tests.helpers import FIXTURES


def expectation(line):
    if line == "none":
        return None
    runner, total, *rest = line.split()

    def number(text):
        return None if text == "None" else int(text)

    return Counts(runner, number(total), **{key: number(value) for key, value in (item.split("=") for item in rest)})


class RunnerOutputTest(unittest.TestCase):
    def test_every_shape(self):
        files = sorted((FIXTURES / "runner_output").glob("*.txt"))
        self.assertGreaterEqual(len(files), 30)
        for file in files:
            with file.open(encoding="utf-8", newline="") as handle:
                expected, output = handle.read().split("\n", 1)
            with self.subTest(file=file.name):
                self.assertEqual(parse_output(output), expectation(expected))

    def test_windows_line_ends(self):
        self.assertEqual(parse_output("...\r\nRan 3 tests in 0.1s\r\n\r\nOK\r\n"), Counts("unittest", 3, 3, 0, 0, 0))

    def test_progress_that_rewrites_its_line(self):
        self.assertEqual(parse_output("1/3\r2/3\r3 passed in 0.10s\n"), Counts("pytest", 3, 3, 0, 0, 0))

    def test_the_last_summary_counts(self):
        text = "1 failed in 0.1s\nrunning again\n5 passed in 0.1s\n"
        self.assertEqual(parse_output(text), Counts("pytest", 5, 5, 0, 0, 0))

    def test_text_that_only_mentions_tests(self):
        for text in ("We ran 5 tests yesterday", "Tests: see README", "all 3 passed", "# tests are below"):
            with self.subTest(text=text):
                self.assertIsNone(parse_output(text))


class JunitTest(unittest.TestCase):
    def test_nested_suites_are_not_counted_twice(self):
        report = b"""<?xml version="1.0"?>
        <testsuites tests="5"><testsuite name="all" tests="5" failures="1">
          <testsuite name="a" tests="3" failures="1" errors="0" skipped="1"/>
          <testsuite name="b" tests="2" failures="0" errors="1"/>
        </testsuite></testsuites>"""
        self.assertEqual(parse_junit(report), Counts("junit", 5, 2, 1, 1, 1))

    def test_a_single_suite(self):
        self.assertEqual(parse_junit(b'<testsuite tests="2"/>'), Counts("junit", 2, 2, 0, 0, 0))

    def test_damaged_numbers_count_as_zero(self):
        self.assertEqual(parse_junit(b'<testsuite tests="x" failures=""/>'), Counts("junit", 0, 0, 0, 0, 0))

    def test_not_a_report(self):
        self.assertIsNone(parse_junit(b"<html></html>"))
        self.assertIsNone(parse_junit(b"not xml"))


if __name__ == "__main__":
    unittest.main()
