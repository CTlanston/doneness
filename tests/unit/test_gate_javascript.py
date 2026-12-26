"""Policy on parsed JavaScript and TypeScript, including mixed-language changes."""

from unittest import mock

from doneness import verify
from doneness.gates import GateResult, governance, placebo, stubs, tautology
from doneness.langs import node
from tests.helpers import IsolatedCase
from tests.unit.test_langs_node import require_node
from tests.unit.test_runners import FAIL, PASS, report


class Fallback(IsolatedCase):
    def test_lexical_warnings_remain_but_an_unconfirmed_waiver_cannot_suppress_them(self):
        project = self.workspace(
            {
                "a.test.ts": """// doneness: allow[T002] reason="example"
expect(true).toBe(true)
test.skip("later", todo)
"""
            }
        )
        with mock.patch.object(node, "executable", return_value=None):
            check = verify.verify(
                project.context(everything=True), verify.Options(only=frozenset({"tautology", "governance"}))
            )
        warnings = check.gate("tautology").findings
        self.assertEqual([(f.rule, f.line, f.severity) for f in warnings], [("T002", 2, "warn"), ("T003", 3, "warn")])
        self.assertTrue(all(f.evidence["tier"] == "lexical" and not f.waived for f in warnings))
        self.assertEqual([f.rule for f in check.gate("governance").findings], ["G001"])
        self.assertEqual(
            [(f.rule, f.severity, f.evidence["reason"]) for f in check.extra], [("P003", "gap", "node-missing")]
        )

    def test_unsupported_syntax_is_a_note_unless_full_probing_is_required(self):
        project = self.workspace({"view.tsx": "export const View = () => <div/>"})
        for required, severity in ((False, "info"), (True, "gap")):
            ctx = project.context(everything=True, placebo={"require_full": required})
            ctx.baseline = report(PASS)
            ctx.results["exec"] = GateResult("exec")
            result = placebo.run(ctx)
            (finding,) = result.findings
            self.assertEqual((finding.rule, finding.severity, finding.evidence["reason"]), ("P003", severity, "tsx"))
            self.assertEqual(result.test_runs, 0)


class ParsedGates(IsolatedCase):
    @classmethod
    def setUpClass(cls):
        require_node()

    def test_unimplemented_methods_are_gaps_without_indexing_other_files(self):
        project = self.workspace({"consumer.js": "const db = new Repo();"})
        project.commit()
        project.write(
            {
                "lib.js": 'class Repo { save() { throw new Error("not implemented"); } }',
                "lib.ts": 'class Sink { noop(): void { throw "Not Implemented"; } }',
            }
        )
        ctx = project.context(base="HEAD")
        result = stubs.run(ctx)
        self.assertEqual(
            [(f.rule, f.symbol, f.severity, f.evidence["form"]) for f in result.findings],
            [("B001", "Repo.save", "gap", "not-implemented"), ("B001", "Sink.noop", "gap", "not-implemented")],
        )
        self.assertIsNone(ctx.cached_index("consumer.js"))

    def test_only_literal_value_checks_count_as_constant_assertions(self):
        project = self.workspace(
            {
                "a.test.ts": """test('guard', () => { if (bad) assert.fail("unexpected result"); });
test('custom', () => assert.valid("example"));
test('snapshot', () => expect("example").toMatchSnapshot());
test('constant', () => assert.strict.equal(1, 1));
"""
            }
        )
        result = tautology.run(project.context(everything=True))
        self.assertEqual(result.stats["tests"], 4)
        self.assertEqual([(f.rule, f.symbol) for f in result.findings], [("T002", "constant")])

    def test_skipped_functions_are_reported_only_when_touched(self):
        before = """const existing = debounce(() => old());
module.exports = { add(x) {
  return x;
} };
"""
        project = self.workspace({"lib.js": before})
        project.commit()
        project.write(
            {
                "lib.js": before.replace("return x;", "return x + 1;")
                + """const Box = class { open() {} };
class Repo { [key]() { save(); } }
const delayed = debounce(() => run());
"""
            }
        )
        for required, severity in ((False, "info"), (True, "gap")):
            with self.subTest(required=required):
                ctx = project.context(base="HEAD", placebo={"require_full": required})
                ctx.baseline = report(PASS)
                ctx.results["exec"] = GateResult("exec")
                result = placebo.run(ctx)
                (finding,) = result.findings
                self.assertEqual((finding.rule, finding.severity, result.test_runs), ("P003", severity, 0))
                self.assertEqual((result.stats["candidates"], result.stats["unprobed"]), (4, 4))
                self.assertEqual(
                    [(e["line"], e["reason"]) for e in finding.evidence["functions"]],
                    [(2, "object-method"), (5, "anonymous-class"), (6, "computed-key"), (7, "unbound-function")],
                )

    def test_stubs_and_constant_returns(self):
        project = self.workspace(
            {
                "lib.ts": """
export function empty() {}
function missing() { throw new Error("Not implemented"); }
const callback = () => {};
class Sink { write(data: string) {} }
function noop() {}
const fixed = (x: number) => null;
function label(x: string) { return 'label'; }
function echo(x: string) { return x; }
function factory() { return 3; }
"""
            }
        )
        result = stubs.run(project.context(everything=True))
        self.assertEqual(
            [(f.symbol, f.rule, f.severity) for f in result.findings],
            [
                ("empty", "B001", "block"),
                ("missing", "B001", "block"),
                ("callback", "B001", "warn"),
                ("Sink.write", "B001", "warn"),
                ("fixed", "B002", "warn"),
                ("label", "B002", "warn"),
            ],
        )

    def test_parsed_findings_replace_only_matching_lexical_warnings(self):
        project = self.workspace(
            {
                "a.test.ts": """describe('math', () => {
  test('calls', () => { run(); });
  it('empty', () => {});
  test.skip('constant', () => {
    expect(true).toBe(true);
  });
  it('nested', () => values.forEach(x => assert.ok(x)));
  test('callback', importedTest);
});
expect(true).toBe(true);
test.skip('pending', external);
"""
            }
        )
        result = tautology.run(project.context(everything=True))
        self.assertEqual(result.stats["tests"], 4)
        self.assertEqual(
            [(f.rule, f.line, f.symbol, f.severity) for f in result.findings],
            [
                ("T001", 2, "math > calls", "warn"),
                ("T005", 3, "math > empty", "block"),
                ("T002", 4, "math > constant", "block"),
                ("T003", 4, "math > constant", "warn"),
                ("T002", 10, "", "warn"),
                ("T003", 11, "", "warn"),
            ],
        )
        self.assertEqual(result.findings[2].evidence["signals"]["constant"], 1)

    def test_removed_test_accounts_for_duplicates_and_moves(self):
        test = "test('same', () => assert.ok(value));\n"
        project = self.workspace({"old.test.js": test * 2})
        project.commit()
        project.remove("old.test.js")
        project.write({"new.test.ts": test})
        result = tautology.run(project.context(base="HEAD"))
        self.assertEqual([(f.rule, f.file, f.symbol) for f in result.findings], [("T007", "old.test.js", "same")])
        project.write({"new.test.ts": "test("})
        self.assertFalse(tautology.run(project.context(base="HEAD")).findings)

    def test_waivers_must_be_comments_and_belong_to_the_function(self):
        project = self.workspace(
            {
                "lib.ts": """const text = '// doneness: allow[P001] reason="example"';
export function first(x: number) { return x; }
const template = `
  // doneness: allow[B001] reason="example"
`;
function empty() {}
// doneness: allow[P001] reason="logging only"
function log(x: string) { console.log(x); }
function next(x: string) { return x; }
/* doneness: allow[B001] reason="optional" */
function hook() {}
// doneness: allow[B001]
function unfinished() {}
"""
            }
        )
        ctx = project.context(everything=True)
        result = verify.verify(ctx, verify.Options(only=frozenset({"stubs", "governance"})))
        self.assertEqual(
            [(f.symbol, f.waived) for f in result.gate("stubs").findings],
            [("empty", False), ("hook", True), ("unfinished", False)],
        )
        self.assertEqual(
            [(f.rule, f.symbol, f.line) for f in result.gate("governance").findings],
            [("G001", "log", 7), ("G001", "hook", 10), ("G002", "", 12)],
        )
        chosen = placebo._select(ctx)
        self.assertEqual([c.fn.name for c in chosen.candidates], ["first", "next"])
        self.assertEqual([f["symbol"] for f in chosen.waived], ["log"])

    def test_unchanged_comment_cannot_move_to_another_owner(self):
        comment = '// doneness: allow[P001] reason="logging only"\n'
        project = self.workspace({"a.js": comment + "function log() { write(); }"})
        project.commit()
        project.write({"a.js": comment + "function save() { write(); }"})
        result = governance.run(project.context(base="HEAD"))
        self.assertEqual([(f.rule, f.symbol) for f in result.findings], [("G001", "save")])

    def test_cross_language_names_do_not_transfer_waivers_stub_history_or_tests(self):
        waiver = 'doneness: allow[B001] reason="optional"\n'
        project = self.workspace(
            {
                "lib.py": "# " + waiver + "def hook(): pass\n",
                "old.test.ts": "test('test_hook', () => assert.ok(hook()));",
            }
        )
        project.commit()
        project.remove("lib.py", "old.test.ts")
        project.write(
            {"lib.ts": "// " + waiver + "function hook() {}", "tests/test_hook.py": "def test_hook(): assert hook()\n"}
        )
        ctx = project.context(base="HEAD")
        self.assertEqual([(f.rule, f.symbol) for f in governance.run(ctx).findings], [("G001", "hook")])
        self.assertEqual([(f.rule, f.severity) for f in stubs.run(ctx).findings], [("B001", "block")])
        self.assertEqual([(f.rule, f.symbol) for f in tautology.run(ctx).findings], [("T007", "test_hook")])
        self.assertEqual(placebo._named_in_tests(ctx, "hook", "lib.ts"), [])

    def test_override_in_python_does_not_exempt_a_js_method(self):
        project = self.workspace(
            {"lib.ts": "class Base { write() {} }", "lib.py": "class File(Base):\n    def write(self): return 1"}
        )
        result = stubs.run(project.context(everything=True))
        self.assertEqual([(f.rule, f.symbol) for f in result.findings], [("B001", "Base.write")])

    def test_inconclusive_runs_are_gaps_and_never_verified(self):
        project = self.workspace({"lib.ts": "export const sum = (x: number) => x+1;"})
        original = project.snapshot()
        for run in (
            report("unknown"),
            report("# tests 0"),
            report(FAIL + "error TS2322", 1),
            report(FAIL + "Cannot find module", 1),
        ):
            with self.subTest(output=run.text):
                ctx = project.context(everything=True)
                ctx.results["exec"] = GateResult("exec")
                ctx.baseline = report(PASS)
                with mock.patch.object(placebo, "run_command", return_value=run):
                    result = placebo.run(ctx)
                (finding,) = result.findings
                self.assertEqual((finding.rule, finding.severity, result.stats["verified"]), ("P003", "gap", 0))
                (entry,) = finding.evidence["functions"]
                self.assertEqual((entry["symbol"], entry["reason"]), ("sum", "inconclusive"))
                (attempt,) = entry["runs"]
                self.assertEqual(attempt["outcome"], "inconclusive")
                self.assertNotIn("killed_by", attempt)
                self.assertEqual(project.snapshot(), original)

    def test_a_concurrent_edit_invalidates_the_cached_span(self):
        project = self.workspace({"lib.ts": "export const sum = (x: number) => x+1;"})
        ctx = project.context(everything=True)
        ctx.results["exec"] = GateResult("exec")
        ctx.baseline = report(PASS)
        ctx.index("lib.ts")
        project.write({"lib.ts": "export const sum = (x: number) => x+2;"})
        edited = project.snapshot()
        result = placebo.run(ctx)
        (finding,) = result.findings
        self.assertEqual((finding.rule, finding.severity, result.test_runs), ("P003", "gap", 0))
        self.assertEqual(finding.evidence["functions"][0]["reason"], "source-changed")
        self.assertEqual(project.snapshot(), edited)
