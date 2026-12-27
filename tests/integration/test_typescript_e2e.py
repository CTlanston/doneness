"""CLI experiments in disposable JS and TypeScript projects, with no packages installed."""

import json
import os
import shutil
from unittest import mock

from doneness import util
from tests.helpers import REPO, IsolatedCase, run_cli, run_cli_subprocess
from tests.unit.test_langs_node import require_node

CONFIG = "[guard]\nmin_free_mb = 0\n"
IMPORTS = """import test from 'node:test';
import assert from 'node:assert/strict';
import { total } from './sum.mts';
"""
SOURCE = (
    "\ufeff// 🍋\r\n"
    'const example = `// doneness: allow[P001] reason="example"`;\r\n'
    "export function total(undefined: number): number {\r\n"
    "\t'use strict'\r\n"
    "\tconst token = /[{}]/.test(`💡${undefined}}`);\r\n"
    "\treturn token ? undefined + Number(1n) : 0;\r\n"
    "}\r\n"
).encode()


class WithoutNode(IsolatedCase):
    def test_green_suite_cannot_hide_missing_analysis(self):
        tools = self.tmp / "bin"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        project = self.workspace(
            {
                "doneness.toml": CONFIG,
                "sum.mts": "export const sum = (x: number) => x + 1;",
                "tests/test_smoke.py": "import unittest\nclass Smoke(unittest.TestCase):\n"
                "    def test_ok(self): self.assertEqual(abs(-1), 1)\n",
            }
        )
        with mock.patch.dict(os.environ, PATH=str(tools)):
            code, out, err = run_cli(
                ["check", "--all", "--format", "json", "--test-cmd", "{python} -m unittest discover -s tests"],
                project.root,
            )
        self.assertEqual(code, 3, out + err)
        document = json.loads(out)
        self.assertEqual(document["summary"]["verdict"], "UNPROVEN")
        self.assertEqual(document["evidence"]["exec"]["tests"]["passed"], 1)
        self.assertIsNone(document["scope"]["functions"])
        gaps = [f for f in document["findings"] if f["severity"] == "gap"]
        self.assertEqual(
            [(f["rule"], f["file"], f["evidence"]["reason"]) for f in gaps], [("P003", "sum.mts", "node-missing")]
        )


class NodeCorpus(IsolatedCase):
    @classmethod
    def setUpClass(cls):
        require_node()

    def test_every_js_case_ends_as_expected(self):
        corpus = REPO / "doneness/data/corpus-js"
        code, out, err = run_cli(["bench", "--corpus", str(corpus), "--check"], self.tmp)
        self.assertEqual(code, 0, out + err)
        self.assertIn("bench --check: 19/19 cases as expected", out)


class NodeExperiments(IsolatedCase):
    @classmethod
    def setUpClass(cls):
        require_node()

    def setUp(self):
        super().setUp()
        self.project = self.workspace({"doneness.toml": CONFIG, "sum.mts": SOURCE})
        self.root = self.project.root
        (self.root / "sum.mts").chmod(0o751)

    def suite(self, body):
        self.project.write({"sum.test.mjs": IMPORTS + "test('total', async () => { " + body + " });\n"})

    def check(self, expected, verdict):
        original = self.project.snapshot()
        code, out, err = run_cli(["check", "--all", "--format", "json"], self.root)
        self.assertEqual(self.project.snapshot(), original)
        self.assertEqual(code, expected, out + err)
        document = json.loads(out)
        self.assertEqual(document["summary"]["verdict"], verdict, out)
        self.assertEqual(document["evidence"]["exec"]["tests"]["runner"], "tap")
        self.assertFalse([g for g in document["gates"] if g["status"] == "error"])
        return document

    def test_hollow_replay_and_stale_receipt(self):
        self.suite("total(3); assert.ok(Math.PI);")
        document = self.check(1, "NOT_DONE")
        (finding,) = document["findings"]
        self.assertEqual(finding["rule"], "P001")
        evidence = finding["evidence"]
        self.assertEqual(evidence["file_sha256"], util.sha256_bytes(SOURCE))
        start, end = evidence["span"]
        self.assertTrue(SOURCE[start:end].startswith(b"\r\n\tconst token"))
        self.assertEqual(
            [(r["mutant"], r["outcome"]) for r in evidence["runs"]],
            [("A", "survived"), ("C", "killed"), ("B", "survived")],
        )
        original = self.project.snapshot()
        replay = ["replay", "--finding", finding["fingerprint"]]
        code, out, err = run_cli(replay, self.root)
        self.assertEqual(code, 0, err)
        self.assertIn("body of total → return void 0", out)
        self.assertIn("reproduced:", out)
        self.assertEqual(self.project.snapshot(), original)
        self.project.write({"sum.mts": SOURCE + b"// edited\r\n"})
        edited = self.project.snapshot()
        code, out, err = run_cli(replay, self.root)
        self.assertEqual(code, 2)
        self.assertIn("sum.mts changed since this receipt was written", err)
        self.assertNotIn("patching", out)
        self.assertEqual(self.project.snapshot(), edited)

    def test_assertion_kills_the_first_mutant_of_a_generic_arrow(self):
        self.project.write({"sum.mts": "export const total = <T>(x: T) => ({x: x!}) satisfies {x: T};\n"})
        self.suite("assert.deepEqual(total(4), {x: 4});")
        document = self.check(0, "DONE")
        (probe,) = document["evidence"]["placebo"]["probes"]
        self.assertEqual(probe["result"], "verified")
        (attempt,) = probe["runs"]
        self.assertEqual((attempt["mutant"], attempt["outcome"]), ("A", "killed"))

    def test_receipt_counts_skipped_functions_alongside_verified_ones(self):
        self.project.write({"sum.mts": SOURCE + b"export const ops = { increment(x: number) { return x + 1; } };\n"})
        self.suite("assert.equal(total(1), 2);")
        document = self.check(0, "DONE")
        self.assertEqual(document["scope"]["functions"], 2)
        self.assertEqual(document["evidence"]["placebo"]["stats"]["verified"], 1)
        (finding,) = document["findings"]
        self.assertEqual((finding["rule"], finding["severity"]), ("P003", "info"))
        self.assertEqual(finding["evidence"]["functions"][0]["symbol"], "increment")

    def test_undefined_can_be_the_right_answer(self):
        self.project.write({"sum.mts": "export const total = (x: number) => (x || undefined) as number | undefined;"})
        self.suite("assert.equal(total(0), void 0);")
        document = self.check(0, "DONE")
        (finding,) = document["findings"]
        self.assertEqual((finding["rule"], finding["severity"]), ("P004", "warn"))
        self.assertEqual([r["outcome"] for r in finding["evidence"]["runs"]], ["survived", "killed", "killed"])

    def test_caught_throw_is_not_evidence_of_a_kill(self):
        self.suite("try { total(1); } catch {} assert.ok(Math.PI);")
        document = self.check(3, "UNPROVEN")
        (finding,) = document["findings"]
        self.assertEqual(finding["rule"], "P002")
        original = self.project.snapshot()
        code, out, err = run_cli(["replay"], self.root)
        self.assertEqual(code, 0, err)
        self.assertIn("with total throwing", out)
        self.assertEqual(self.project.snapshot(), original)

    def test_loader_failure_and_unrelated_exception_are_inconclusive(self):
        for body in ("await import('./missing.mjs')", "throw new Error('unrelated')"):
            with self.subTest(body=body):
                self.suite("if (total(3) === void 0) { " + body + "; } assert.ok(Math.PI);")
                document = self.check(3, "UNPROVEN")
                (finding,) = document["findings"]
                self.assertEqual((finding["rule"], finding["severity"]), ("P003", "gap"))
                (entry,) = finding["evidence"]["functions"]
                self.assertEqual(entry["reason"], "inconclusive")

    def test_interrupted_probe_is_recovered_on_the_next_check(self):
        self.suite("if (total(1) === void 0) process.kill(process.ppid, 'SIGKILL');")
        original = self.project.snapshot()
        # exec makes the test runner a direct child of the disposable CLI process.
        command = "exec node --test --test-reporter=tap --test-isolation=none"
        stopped = run_cli_subprocess(["check", "--all", "--test-cmd", command], self.root)
        self.assertEqual(stopped.returncode, -9, stopped.stdout + stopped.stderr)
        self.assertNotEqual((self.root / "sum.mts").read_bytes(), SOURCE)
        self.suite("assert.equal(total(1), 2);")
        code, out, err = run_cli(["check", "--all"], self.root)
        self.assertEqual(code, 0, out + err)
        self.assertIn("restored sum.mts", err)
        self.assertEqual(self.project.snapshot()["sum.mts"], original["sum.mts"])
