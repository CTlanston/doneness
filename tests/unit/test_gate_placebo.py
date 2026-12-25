"""P001 to P005: stubs in place of functions, and what the tests make of them."""

import itertools
import textwrap
import unittest
from unittest import mock

from doneness.gates import execgate, placebo
from tests.helpers import UNITTEST, IsolatedCase

# A test script instead of a framework keeps each experiment at a few hundredths of a second.
RUN = "{python} tests/run.py"
PREAMBLE = "import sys\nsys.path.insert(0, '.')\nimport mod\n"


class PlaceboCase(IsolatedCase):
    def probe(self, source, test, *, test_cmd=RUN, exec_result=True, more=None, **settings):
        """Run the gate on ``mod.py`` with a test script. Returns the result of each probed function."""
        self.tmp = self.tmp / "next"
        self.project = self.workspace(
            {"mod.py": textwrap.dedent(source).lstrip(), "tests/run.py": PREAMBLE + textwrap.dedent(test).lstrip()}
            | (more or {})
        )
        found = self.project.snapshot()
        ctx = self.project.context(everything=True, test_cmd=test_cmd, **settings)
        if exec_result:
            ctx.results["exec"] = execgate.run(ctx)
            self.assertTrue(ctx.baseline.passed, ctx.baseline.text)
        self.result = placebo.run(ctx)
        self.assertEqual(self.project.snapshot(), found)  # byte for byte, modes included
        self.probes = {probe["symbol"]: probe for probe in (self.result.evidence or {}).get("probes", [])}
        return {symbol: probe["result"] for symbol, probe in self.probes.items()}

    def rules(self):
        return [finding.rule for finding in self.result.findings]

    def mutants(self, symbol):
        return "".join(run["mutant"] for run in self.probes[symbol]["runs"])


class ResultTest(PlaceboCase):
    ADD = "def add(a, b):\n    return a + b\n"

    def test_verified_after_one_run(self):
        self.assertEqual(self.probe(self.ADD, "assert mod.add(1, 2) == 3"), {"add": "verified"})
        self.assertEqual((self.rules(), self.mutants("add"), self.result.test_runs), ([], "A", 1))

    def test_p001_hollow(self):
        for test in ("mod.add(1, 2)", "r = mod.add(1, 2)\nassert r == r", "assert isinstance(mod.add(1, 2), object)"):
            with self.subTest(test=test):
                self.assertEqual(self.probe(self.ADD, test), {"add": "hollow"})
                self.assertEqual((self.rules(), self.mutants("add")), (["P001"], "ACB"))
                finding = self.result.findings[0]
                self.assertEqual(
                    (finding.severity, finding.file, finding.line, finding.symbol), ("block", "mod.py", 1, "add")
                )
                self.assertEqual(self.probes["add"]["named_in_tests"], ["tests/run.py"])

    def test_p001_also_when_the_test_swallows_what_the_code_raises(self):
        test = "try:\n    assert mod.add(1, 2) == 3\nexcept Exception:\n    pass"
        self.assertEqual(self.probe(self.ADD, test), {"add": "hollow"})

    def test_p002_untested(self):
        self.assertEqual(self.probe(self.ADD, "assert mod.add"), {"add": "untested"})
        self.assertEqual((self.rules(), self.mutants("add"), self.result.findings[0].severity), (["P002"], "AC", "gap"))

    def test_p004_one_sided(self):
        # A test whose correct answer happens to be None survives stub A honestly.
        source = "def find(items, key):\n    return next((i for i in items if i == key), None)\n"
        self.assertEqual(self.probe(source, "assert mod.find([1], 2) is None"), {"find": "one-sided"})
        self.assertEqual(
            (self.rules(), self.mutants("find"), self.result.findings[0].severity), (["P004"], "ACB", "warn")
        )

    def test_p005_unobserved(self):
        source = "LOG = []\n\n\ndef _note(x):\n    LOG.append(x)\n\n\ndef add(a, b):\n    _note(a)\n    return a + b\n"
        self.assertEqual(self.probe(source, "assert mod.add(1, 2) == 3"), {"_note": "unobserved", "add": "verified"})
        self.assertEqual((self.rules(), self.result.findings[0].severity), (["P005"], "gap"))

    def test_in_a_refactoring_the_severities_drop(self):
        self.probe(self.ADD, "mod.add(1, 2)", kind="refactor")
        self.assertEqual([(f.rule, f.severity) for f in self.result.findings], [("P001", "warn")])

    def test_a_stub_that_never_returns_counts_as_noticed(self):
        source = "def step(n):\n    return n + 1\n"
        test = "n = 0\nwhile (n or 0) < 3:\n    n = mod.step(n or 0)\n"
        self.tmp = self.tmp / "slow"
        original = placebo.probe_timeout
        placebo.probe_timeout = lambda cfg, ms: 0.5
        self.addCleanup(setattr, placebo, "probe_timeout", original)
        self.assertEqual(self.probe(source, test), {"step": "verified"})
        self.assertEqual(self.probes["step"]["runs"][0]["killed_by"], "timeout")


class KindTest(PlaceboCase):
    def test_every_kind_of_function(self):
        source = '''
            class Box:
                def __init__(self, items):
                    self.items = list(items)

                def clear(self):
                    self.items.clear()

                @property
                def size(self):
                    return len(self.items)

                @classmethod
                def of(cls, *items):
                    return cls(items)

                @staticmethod
                def double(x):
                    return 2 * x

                def __len__(self):
                    return len(self.items)

                def walk(self):
                    """Yield the items."""
                    yield from self.items


            async def later(x):
                return x + 1


            async def ticks(n):
                for i in range(n):
                    yield i
        '''
        test = """
            import asyncio
            box = mod.Box.of(1, 2)
            assert (box.size, len(box), list(box.walk()), box.double(4)) == (2, 2, [1, 2], 8)
            box.clear()
            assert box.items == []
            assert asyncio.run(mod.later(1)) == 2
            async def collect():
                return [i async for i in mod.ticks(2)]
            assert asyncio.run(collect()) == [0, 1]
        """
        outcomes = self.probe(source, test)
        expected = [
            "Box.__init__",
            "Box.clear",
            "Box.size",
            "Box.of",
            "Box.double",
            "Box.__len__",
            "Box.walk",
            "later",
            "ticks",
        ]
        self.assertEqual(outcomes, dict.fromkeys(expected, "verified") | outcomes)
        self.assertEqual(set(outcomes.values()), {"verified"})
        self.assertEqual(sorted(outcomes), sorted(expected))


class SelectionTest(PlaceboCase):
    def test_functions_that_are_never_probed(self):
        source = '''
            from abc import ABC, abstractmethod
            from typing import TYPE_CHECKING


            class Store(ABC):
                @abstractmethod
                def get(self, key):
                    return self.fallback(key)

                def __repr__(self):
                    return "a store"


            def stub(x):
                """Not written yet."""


            if TYPE_CHECKING:
                def typed(x):
                    return x
        '''
        self.assertEqual(self.probe(source, "assert True"), {})
        self.assertEqual((self.result.skipped, self.rules()), ("no-candidates", []))

    def test_excluded_files_and_names(self):
        source = "def add(a, b):\n    return a + b\n"
        self.assertEqual(self.probe(source, "x = 1", placebo={"exclude": ["mod.py"]}), {})
        self.assertEqual(self.probe(source, "x = 1", placebo={"exclude_names": ["add"]}), {})
        self.assertEqual(self.result.skipped, "no-candidates")

    def test_a_waived_function_is_not_probed_and_is_listed(self):
        source = 'def add(a, b):  # doneness: allow[P001] reason="measured elsewhere"\n    return a + b\n'
        self.assertEqual(self.probe(source, "x = 1"), {})
        self.assertEqual(self.result.skipped, "no-candidates")

    def test_a_waived_function_next_to_another(self):
        source = (
            'def add(a, b):  # doneness: allow[P001] reason="why"\n    return a + b\n\n\ndef two():\n    return 2\n'
        )
        self.assertEqual(self.probe(source, "assert mod.two() == 2"), {"two": "verified"})
        self.assertEqual([entry["symbol"] for entry in self.result.evidence["waived"]], ["add"])

    def test_files_that_cannot_be_patched_by_offset(self):
        self.probe("\ufeffdef add(a, b):\n    return a + b\n", "assert mod.add(1, 2) == 3")
        self.assertEqual(self.rules(), ["P003"])
        self.assertEqual(self.result.findings[0].message, "1 function not probed (byte-order-mark)")

    def test_the_largest_function_comes_first(self):
        source = "def a():\n    return 1\n\n\ndef b():\n    x = 1\n    return x\n\n\ndef c():\n    return 1\n"
        self.probe(source, "assert (mod.a(), mod.b(), mod.c()) == (1, 1, 1)")
        self.assertEqual(list(self.probes), ["b", "a", "c"])


class LimitTest(PlaceboCase):
    THREE = "def a():\n    return 1\n\n\ndef b():\n    return 1\n\n\ndef c():\n    return 1\n"
    TEST = "assert (mod.a(), mod.b(), mod.c()) == (1, 1, 1)"

    def test_the_cap_on_functions(self):
        self.assertEqual(list(self.probe(self.THREE, self.TEST, placebo={"max_functions": 1})), ["a"])
        finding = self.result.findings[0]
        self.assertEqual((finding.rule, finding.severity, self.result.status), ("P003", "info", "pass"))
        self.assertEqual(
            [(f["symbol"], f["reason"]) for f in finding.evidence["functions"]], [("b", "cap"), ("c", "cap")]
        )
        self.assertEqual((self.result.stats["probed"], self.result.stats["unprobed"]), (1, 2))

    def test_a_slow_machine_does_not_certify_what_it_had_no_time_for(self):
        """The cap is the same everywhere, but not how far the time goes. So this one is never just a note."""
        clock = mock.Mock(monotonic=itertools.count(step=100).__next__)  # each look at it finds 100 s gone
        with mock.patch.object(placebo, "time", clock):
            self.assertEqual(self.probe(self.THREE, self.TEST, placebo={"budget_s": 150}), {"a": "verified"})
        finding = self.result.findings[0]
        self.assertEqual((finding.rule, finding.severity, self.result.status), ("P003", "gap", "gap"))
        self.assertEqual(finding.message, "2 functions not probed within the budget of 150 s")
        self.assertEqual(
            [(f["symbol"], f["reason"]) for f in finding.evidence["functions"]], [("b", "budget"), ("c", "budget")]
        )

    def test_no_probe_when_one_run_exceeds_the_budget(self):
        self.assertEqual(self.probe(self.THREE, self.TEST, placebo={"budget_s": 0}), {})
        self.assertEqual((self.result.skipped, self.rules(), self.result.status), ("budget", ["P003"], "gap"))
        self.assertEqual(self.result.findings[0].message, "3 functions not probed within the budget of 0 s")

    def test_no_time_and_no_way_are_reported_apart(self):
        odd = {"odd.py": "\ufeffdef d():\n    return 1\n"}  # a byte order mark, so it cannot be patched
        self.probe(self.THREE, self.TEST, placebo={"budget_s": 0}, more=odd)
        self.assertEqual([(f.key, f.severity) for f in self.result.findings], [("budget", "gap"), ("unprobed", "info")])
        self.assertNotEqual(*(f.fingerprint for f in self.result.findings))

    def test_require_full(self):
        self.probe(self.THREE, self.TEST, placebo={"max_functions": 1, "require_full": True})
        self.assertEqual((self.result.findings[0].severity, self.result.status), ("gap", "gap"))

    def test_reasons_to_skip(self):
        self.assertEqual(self.probe(self.THREE, self.TEST, placebo={"enabled": False}), {})
        self.assertEqual(self.result.skipped, "disabled")
        self.tmp = self.tmp / "red"
        ctx = self.workspace({"mod.py": self.THREE}).context(everything=True, test_cmd="exit 1")
        ctx.results["exec"] = execgate.run(ctx)
        self.assertEqual(placebo.run(ctx).skipped, "exec-not-passed")


class CommandTest(PlaceboCase):
    def test_the_flag_that_stops_at_the_first_failure(self):
        table = {
            "python -m pytest -q": " -x", "pytest": " -x", "python -m unittest discover -s tests": " -f",
            "sh run.sh": "", "pytest -q | tee log": "", "make lint && pytest": "", "pytest; true": "", "npm test": "",
        }  # fmt: skip
        for command, flag in table.items():
            with self.subTest(command=command):
                self.assertEqual(placebo.fail_fast_flag(command), flag)

    def test_a_probe_command_of_its_own(self):
        source = "def add(a, b):\n    return a + b\n"
        settings = {"placebo": {"test_cmd": "{python} -c 'import mod; assert mod.add(1, 2) == 3'"}}
        self.assertEqual(self.probe(source, "x = 1", **settings), {"add": "verified"})
        self.assertEqual(self.result.test_runs, 2)  # its own baseline, then the stub

    def test_a_probe_command_that_does_not_pass_by_itself(self):
        self.assertEqual(self.probe("def f(x):\n    return x\n", "x = 1", placebo={"test_cmd": "exit 1"}), {})
        self.assertEqual(self.result.status, "error")
        self.assertIn("check.placebo.test_cmd does not pass", self.result.error)

    def test_a_runner_that_rejects_the_added_flag(self):
        # It fails with -f, and not because a test noticed anything. The probe has to try again without it.
        picky = (
            "import sys, unittest\n"
            "sys.path.insert(0, '.')\n"
            "if '-f' in sys.argv: sys.exit('unknown option -f')\n"
            "import mod\nmod.add(1, 2)\nprint('Ran 1 test in 0.1s\\n\\nOK')\n"
        )
        project = self.workspace({"mod.py": "def add(a, b):\n    return a + b\n", "tests/picky.py": picky})
        ctx = project.context(everything=True, test_cmd="{python} tests/picky.py -m unittest")
        ctx.results["exec"] = execgate.run(ctx)
        result = placebo.run(ctx)
        self.assertEqual([finding.rule for finding in result.findings], ["P001"])
        self.assertEqual(result.evidence["fail_fast"], "")

    def test_with_a_real_framework(self):
        test = (
            "import unittest\nimport mod\n\n\nclass T(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(mod.add(1, 2), 3)\n"
        )
        project = self.workspace(
            {"mod.py": "def add(a, b):\n    return a + b\n", "tests/__init__.py": "", "tests/test_a.py": test}
        )
        ctx = project.context(everything=True, test_cmd=UNITTEST)
        ctx.results["exec"] = execgate.run(ctx)
        result = placebo.run(ctx)
        self.assertEqual((result.status, result.evidence["fail_fast"], result.stats["verified"]), ("pass", "-f", 1))


class EvidenceTest(PlaceboCase):
    def test_everything_needed_to_repeat_the_experiment(self):
        self.probe("def add(a, b):\n    return a + b\n", "mod.add(1, 2)")
        probe = self.probes["add"]
        self.assertEqual((probe["file"], probe["line"], probe["kind"], probe["span"]), ("mod.py", 1, "value", [19, 31]))
        self.assertRegex(probe["file_sha256"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual([(run["mutant"], run["outcome"]) for run in probe["runs"]],
                         [("A", "survived"), ("C", "killed"), ("B", "survived")])  # fmt: skip
        self.assertEqual(probe["runs"][0]["replacement"], "return None")
        self.assertEqual(self.result.evidence["cmd"], RUN)
        stats = self.result.stats
        self.assertEqual((stats["candidates"], stats["probed"], stats["hollow"], stats["runs"]), (1, 1, 1, 3))


if __name__ == "__main__":
    unittest.main()
