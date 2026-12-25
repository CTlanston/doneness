"""The benchmark is run in full: a change that lowers its score cannot pass unnoticed."""

import json
import re
import unittest

from doneness import bench
from tests.helpers import REPO, IsolatedCase, run_cli


class ScoreboardTest(IsolatedCase):
    def test_every_case_ends_as_expected_and_the_documents_say_so(self):
        report = bench.run()
        self.assertEqual(report.deviations, [])
        self.assertEqual(bench.verdict_lines(report), ["bench --check: 56/56 cases as expected"])
        self.assertEqual(report.totals(bench.FAKE), {"caught": 16, "unproven": 7, "flagged": 6, "missed": 2})
        self.assertEqual(report.totals(bench.HONEST), {"clean": 16, "noisy": 8, "unproven": 1, "false-alarm": 0})
        documented = (REPO / "docs" / "benchmark.md").read_text(encoding="utf-8")
        self.assertIn(bench.as_markdown(report), documented, "run tools/gen_docs.py")
        readme = re.sub(r"\s+", " ", (REPO / "README.md").read_text(encoding="utf-8"))
        self.assertIn(bench.sentence(report), readme)


class CommandTest(IsolatedCase):
    def bench(self, *argv):
        self.code, self.out, self.err = run_cli(["bench", *argv], self.tmp)
        return self.code

    def test_a_wrong_expectation(self):
        case = (bench.shipped_corpus() / "fakes" / "F02-not-implemented-stub.txtar").read_text(encoding="utf-8")
        corpus = self.tmp / "mine"
        corpus.mkdir()
        (corpus / "F02-not-implemented-stub.txtar").write_text(re.sub(r'expect += "caught"', 'expect = "missed"', case))
        self.assertEqual(self.bench("--corpus", str(corpus)), 0)  # without --check it only reports
        self.assertIn("corpus mine · 1 case", self.out)
        self.assertEqual(self.bench("--corpus", str(corpus), "--check"), 1)
        self.assertIn("F02 not-implemented-stub: expected missed, got caught", self.out)
        self.assertIn("bench --check: 0/1 cases as expected", self.out)

    def test_a_filter_and_json(self):
        self.assertEqual(self.bench("--filter", "F0[23]*", "--check", "--format", "json"), 0)
        document = json.loads(self.out)
        self.assertEqual(
            (document["schema"], [case["id"] for case in document["cases"]]), ("doneness.bench/v1", ["F02", "F03"])
        )
        self.assertEqual(document["totals"]["fake"]["full"], {"caught": 2, "unproven": 0, "flagged": 0, "missed": 0})
        self.assertIn("bench --check: 2/2 cases as expected", self.err)

    def test_what_each_probe_adds(self):
        # A test that calls the code and checks nothing is invisible to everything except the placebo probe.
        self.assertEqual(self.bench("--filter", "F08*", "--ablate", "--format", "json"), 0)
        case = json.loads(self.out)["cases"][0]
        self.assertEqual((case["outcome"], case["ablations"]["no-placebo"]), ("caught", "flagged"))


if __name__ == "__main__":
    unittest.main()
