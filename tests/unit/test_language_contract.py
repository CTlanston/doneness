"""Gates select capabilities and leave syntax and presentation to each language."""

from unittest import mock

from doneness import demo, langs, scope
from doneness.gates import placebo, stubs, syntax, tautology
from doneness.langs.base import FunctionInfo, ModuleIndex
from doneness.langs.generic import GenericSupport
from tests.helpers import IsolatedCase


class Toy(GenericSupport):
    name = tier = "toy"
    extensions = source_extensions = (".toy",)
    features = frozenset({"functions", "tests"})

    def index(self, path, source):
        return ModuleIndex(
            functions=[
                FunctionInfo(
                    "total",
                    "total",
                    1,
                    1,
                    1,
                    "test" in path,
                    "procedure",
                    "blank",
                    None,
                    False,
                    None,
                    0,
                    stub_words="blank instruction",
                )
            ]
        )


class LanguageContract(IsolatedCase):
    def test_an_invented_language(self):
        with mock.patch.object(langs, "_DEEP", (*langs._DEEP, Toy())):
            ctx = self.workspace({"sum.toy": "?", "tests/run.toy": "?"}).context(everything=True)
            self.assertIn("blank instruction", stubs.run(ctx).findings[0].message)
            self.assertEqual(tautology.run(ctx).findings[0].rule, "T005")
            self.assertEqual(placebo._select(ctx).candidates, [])
            self.assertEqual(syntax.run(ctx).skipped, "no-python-files")

    def test_tiers_are_distinct_from_indexing(self):
        self.assertIsNone(scope.language("a.pyi"))
        self.assertEqual(langs.for_path("a.pyi").name, "python")
        self.assertEqual(scope.language("a.rs"), "code")
        for ext in "mjs cjs js mts cts ts tsx jsx".split():
            self.assertEqual(scope.language("a." + ext), "js")

    def test_lazy_batches_have_distinct_base_and_current_snapshots(self):
        p = self.workspace({"a.py": "def old(): pass", "b.ts": "let n=0;"})
        demo.commit_all(p.root)
        p.write({"a.py": "def new(): pass"})
        ctx = p.context(base="HEAD")
        with mock.patch("doneness.langs.node.parse", side_effect=AssertionError):
            syntax.run(ctx)
            self.assertIsNone(ctx.cached_index("b.ts"))
            self.assertIs(ctx.index("a.py"), ctx.index("a.py"))
            self.assertEqual(ctx.base_index("a.py").functions[0].name, "old")
            self.assertEqual(ctx.index("a.py").functions[0].name, "new")

    def test_override_does_not_mutate_cached_facts(self):
        ctx = self.workspace(
            {"a.py": "class A:\n    def call(self): pass\n", "b.py": "class B(A):\n    def call(self): return 2\n"}
        ).context(everything=True)
        self.assertFalse(stubs.run(ctx).findings)
        self.assertIsNone(ctx.index("a.py").functions[0].exempt_reason)
