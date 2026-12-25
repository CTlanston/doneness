"""B001 and B002, and the gate ``syntax`` that decides what the other gates can read."""

import unittest

from doneness.gates import stubs, syntax
from doneness.langs.base import STUB_CONTEXTS
from tests.helpers import IsolatedCase


def reported(result):
    return [(finding.rule, finding.symbol, finding.key) for finding in result.findings]


class StubBodyTest(IsolatedCase):
    def run_on(self, files, **options):
        workspace = self.workspace(files)
        return stubs.run(workspace.context(everything=True, **options))

    def test_reported_with_its_form(self):
        result = self.run_on({"a.py": "def f(x):\n    '''Doc.'''\n\n\ndef g(x): raise NotImplementedError\n"})
        self.assertEqual(reported(result), [("B001", "f", "docstring-only"), ("B001", "g", "not-implemented")])
        self.assertEqual(result.status, "fail")
        finding = result.findings[1]
        self.assertEqual((finding.file, finding.line, finding.severity), ("a.py", 5, "block"))
        self.assertEqual(finding.message, "g has no implementation: raises NotImplementedError")
        self.assertEqual(finding.evidence, {"form": "not-implemented", "qualname": "g", "context": None})

    def test_a_real_body(self):
        result = self.run_on({"a.py": "def f(x):\n    return x\n\n\ndef g(x):\n    raise ValueError(x)\n"})
        self.assertEqual((reported(result), result.status, result.stats), ([], "pass", {"functions": 2}))

    def test_an_abstraction_is_no_stub(self):
        source = (
            "from abc import ABC, abstractmethod\n\n\nclass Store(ABC):\n"
            "    @abstractmethod\n    def get(self, key): ...\n"
        )
        self.assertEqual(reported(self.run_on({"a.py": source})), [])

    def test_4_an_override_elsewhere(self):
        base = "class Exporter:\n    def export(self, rows):\n        raise NotImplementedError\n"
        child = "from a import Exporter\n\n\nclass Csv(Exporter):\n    def export(self, rows):\n        return rows\n"
        self.assertEqual(reported(self.run_on({"a.py": base})), [("B001", "Exporter.export", "not-implemented")])
        self.assertEqual(reported(self.run_on({"a.py": base, "sub/b.py": child})), [])

    def test_4_a_child_without_the_method_is_no_override(self):
        base = "class Exporter:\n    def export(self, rows):\n        raise NotImplementedError\n"
        child = "class Csv(Exporter):\n    def write(self, rows):\n        return rows\n"
        self.assertEqual(len(reported(self.run_on({"a.py": base, "b.py": child}))), 1)

    def test_only_what_the_change_touches(self):
        workspace = self.workspace({"a.py": "def old(x): ...\n\n\ndef f(x):\n    return x\n"})
        workspace.commit()
        workspace.write({"a.py": "def old(x): ...\n\n\ndef f(x):\n    return\n"})
        self.assertEqual(reported(stubs.run(workspace.context())), [("B001", "f", "return-none")])

    def test_tests_are_another_gates_business(self):
        result = self.run_on({"tests/test_a.py": "def test_f(): ...\n"})
        self.assertEqual((reported(result), result.skipped), ([], "no-python-functions"))

    def test_the_fingerprint_survives_a_move_within_the_file(self):
        first = self.run_on({"a.py": "def f(x): ...\n"}).findings[0]
        second = self.run_on({"a.py": "x = 1\n\n\ndef f(x): ...\n"}).findings[0]
        self.assertNotEqual(first.line, second.line)
        self.assertEqual(first.fingerprint, second.fingerprint)
        self.assertNotEqual(first.fingerprint, self.run_on({"a.py": "def f(x): pass\n"}).findings[0].fingerprint)


class InnocentReadingTest(IsolatedCase):
    """Only a new plain function blocks. Where finished code can look the same, the text alone convicts nobody."""

    def judge(self, before, after):
        """What the gate says about a change, as ``{symbol: (severity, context)}``."""
        self.tmp = self.tmp / "next"
        workspace = self.workspace({"README.md": "x\n"} | before)
        workspace.commit()
        workspace.remove(*(before.keys() - after.keys()))
        workspace.write(after)
        self.result = stubs.run(workspace.context(base="HEAD"))
        self.assertEqual({finding.rule for finding in self.result.findings} - {"B001"}, set())
        return {finding.symbol: (finding.severity, finding.evidence["context"]) for finding in self.result.findings}

    def new(self, source, path="billing/module.py"):
        return self.judge({}, {path: source})

    # Each of these is finished code, and an empty dict means that the gate has nothing to say about it.
    FINISHED = {
        "a group of Click commands": (
            '@click.group(cls=DefaultGroup)\n@click.version_option()\ndef cli():\n    """Adds up amounts."""\n',
            {},
        ),
        "the specification of a pluggy hook": (
            '@hookspec\ndef register_commands(cli):\n    """Register additional commands."""\n',
            {},
        ),
        "the fallback of a generic function": (
            "@functools.singledispatch\ndef render(value): raise NotImplementedError(type(value))\n",
            {},
        ),
        "a function whose name says it all": ("def noop(*args): pass\n", {}),
        "a Typer callback": (
            '@app.callback()\ndef main():\n    """Adds up amounts."""\n',
            {"main": ("warn", "decorated")},
        ),
        "a handler that its decorator registers": (
            "@on('refund')\ndef ignore(event): pass\n",
            {"ignore": ("warn", "decorated")},
        ),
        "a body that the decorator supplies": (
            "@prompt('Translate {text}')\ndef translate(text: str) -> str: ...\n",
            {"translate": ("warn", "decorated")},
        ),
        "an override that switches something off": (
            "class Handler(BaseHTTPRequestHandler):\n    def log_message(self, format, *args): pass\n",
            {"Handler.log_message": ("warn", "method")},
        ),
        "a null object": (
            "class NullJournal:\n    def record(self, entry): pass\n    def last(self): return None\n",
            {"NullJournal.record": ("warn", "method"), "NullJournal.last": ("warn", "method")},
        ),
        "a hook for subclasses": (
            'class Job:\n    async def prepare(self):\n        """Override this to set things up."""\n',
            {"Job.prepare": ("warn", "method")},
        ),
        "an operator that is left to the other side": (
            "class Money:\n    def __add__(self, other): return NotImplemented\n",
            {"Money.__add__": ("warn", "method")},
        ),
        "a fallback for another platform": (
            "if os.name == 'nt':\n    def lock(file): pass\nelse:\n    def lock(file): fcntl.flock(file, 2)\n",
            {"lock": ("warn", "conditional")},
        ),
        "a fallback for a missing package": (
            "try:\n    from yaml import load\nexcept ImportError:\n"
            "    def load(text): raise NotImplementedError('needs PyYAML')\n",
            {"load": ("warn", "conditional")},
        ),
    }

    def test_finished_code_does_not_block(self):
        for name, (source, expected) in self.FINISHED.items():
            with self.subTest(name):
                self.assertEqual(self.new(source), expected)
                self.assertEqual(self.result.status, "pass")

    def test_the_message_says_why_it_is_only_a_warning(self):
        self.new("class NullJournal:\n    def record(self, entry): pass\n")
        self.assertEqual(
            self.result.findings[0].message,
            "NullJournal.record has no implementation: the body is only `pass`; a method may be meant that way",
        )

    def test_a_new_plain_function_blocks(self):
        for body in (
            "pass", "...", "'''Return the rows as CSV.'''", "return", "return None", "return NotImplemented",
            "raise NotImplementedError", "raise NotImplementedError('later')",
        ):  # fmt: skip
            for head in ("def export(rows)", "async def export(rows)"):
                with self.subTest(head=head, body=body):
                    self.assertEqual(self.new(f"{head}: {body}\n"), {"export": ("block", None)})
                    self.assertEqual(self.result.status, "fail")

    def test_what_calls_itself_not_implemented_is_not_certified(self):
        """That is what the exception is for: a subclass provides the method, or somebody has yet to write it."""
        table = (
            ("class Exporter:\n    def export(self, rows): raise NotImplementedError\n", "Exporter.export", "method"),
            ("class C:\n    @property\n    def size(self): raise NotImplementedError('soon')\n", "C.size", "method"),
            ("@app.get('/export')\ndef export(): raise NotImplementedError\n", "export", "decorated"),
            ("@click.group()\ndef cli(): raise NotImplementedError\n", "cli", "decorated"),
        )
        for source, symbol, context in table:
            with self.subTest(source=source):
                self.assertEqual(self.new(source), {symbol: ("gap", context)})
                self.assertEqual(self.result.status, "gap")

    def test_the_way_back_of_a_migration(self):
        """It may have nothing to do, or be impossible. Outside a migration, a function of that name is a stub."""
        step = "revision = '2'\ndown_revision{} = '1'\n\n\ndef upgrade():\n    op.go()\n\n\ndef downgrade():\n    {}\n"
        expected = {"downgrade": ("warn", "migration")}
        for annotation in ("", ": str | None"):
            for body in ("pass", "raise NotImplementedError('cannot be undone')"):
                with self.subTest(annotation=annotation, body=body):
                    self.assertEqual(self.new(step.format(annotation, body), "alembic/versions/a1.py"), expected)
        plain = "def downgrade(customer):\n    '''Move the customer to a cheaper plan.'''\n"
        self.assertEqual(self.new(plain, "billing/migrations/0002_plans.py"), expected)
        self.assertEqual(self.new(plain, "billing/plans.py"), {"downgrade": ("block", None)})

    def test_what_was_empty_before_only_warns(self):
        table = {
            "a parameter": ("def after(amount): '''Hook.'''\n", "def after(amount, total): '''Hook.'''\n"),
            "a comment": ("def after(amount): pass\n", "def after(amount): pass  # nothing yet\n"),
            "another form": ("def after(amount): pass\n", "def after(amount): raise NotImplementedError\n"),
            "a decorator": ("@deco\ndef after(): pass\n", "@deco(help=1)\ndef after(): pass\n"),
        }
        for name, (before, after) in table.items():
            with self.subTest(name):
                self.assertEqual(self.judge({"a.py": before}, {"a.py": after}), {"after": ("warn", "unchanged")})
                self.assertIn("; it had none before the change either", self.result.findings[0].message)

    def test_a_body_that_was_taken_out_blocks(self):
        real, stub = "def after(amount): return amount\n", "def after(amount): return None\n"
        self.assertEqual(self.judge({"a.py": real}, {"a.py": stub}), {"after": ("block", None)})
        signatures = "@overload\ndef after(amount: int) -> int: ...\n@overload\ndef after(amount: str) -> str: ...\n"
        for name, left in {"kept": signatures + stub, "gone": stub}.items():
            with self.subTest(signatures=name):  # these were empty before as well, but the function was not
                self.assertEqual(self.judge({"a.py": signatures + real}, {"a.py": left}), {"after": ("block", None)})

    def test_a_body_that_was_taken_out_is_never_certified(self):
        """A crash is gone when the method that crashed does nothing, and a test can be glad about that."""
        method = "class Till:\n    def close_day(self, sums): {}\n"
        handler = "@app.get('/till')\ndef till(): {}\n"
        plain = "def till(): {}\n"
        step = "def downgrade(): {}\n"
        setter = "class Till:\n    @property\n    def day(self): {}\n    @day.setter\n    def day(self, new): pass\n"
        table = {
            "a method": ({"a.py": method.format("return sum(sums)")}, {"a.py": method.format("pass")}),
            "a handler": ({"a.py": handler.format("return page()")}, {"a.py": handler.format("'''The till.'''")}),
            "below a new decorator": ({"a.py": plain.format("return 1")}, {"a.py": "@cache\n" + plain.format("pass")}),
            "below a new if": ({"a.py": plain.format("return 1")}, {"a.py": "if x:\n    " + plain.format("pass")}),
            "a migration": ({"migrations/1.py": step.format("op.go()")}, {"migrations/1.py": step.format("pass")}),
            "with its file": ({"a.py": method.format("return 1")}, {"b.py": method.format("pass")}),
            "beside an empty setter": ({"a.py": setter.format("return 1")}, {"a.py": setter.format("pass")}),
        }
        for name, (before, after) in table.items():
            with self.subTest(name):
                self.assertEqual(set(self.judge(before, after).values()), {("gap", "emptied")})
                self.assertIn("; it had one before the change", self.result.findings[0].message)
                self.assertEqual(self.result.status, "gap")

    def test_a_body_that_is_still_there_was_not_taken_out(self):
        lock = "def lock(file): fcntl.flock(file, 2)\n"
        branches = f"if os.name == 'nt':\n    def lock(file): pass\nelse:\n    {lock}"
        self.assertEqual(self.judge({"a.py": lock}, {"a.py": branches}), {"lock": ("warn", "conditional")})
        getter = "class Till:\n    @property\n    def day(self): return self._day\n"
        setter = "    @day.setter\n    def day(self, new): pass\n"
        self.assertEqual(self.judge({"a.py": getter}, {"a.py": getter + setter}), {"Till.day": ("warn", "method")})
        real = "class Till:\n    def day(self): return 1\n"
        pulled_down = "class Till:\n    def day(self): raise NotImplementedError\n" + real.replace("Till", "Shop(Till)")
        self.assertEqual(self.judge({"a.py": real}, {"a.py": pulled_down}), {})

    def test_an_empty_function_may_move(self):
        stub, other, warned = "def after(amount): pass\n", "x = 1\n", {"after": ("warn", "unchanged")}
        self.assertEqual(self.judge({"a.py": stub}, {"b.py": stub}), warned)  # with its file
        self.assertEqual(
            self.judge({"a.py": other + stub, "b.py": other}, {"a.py": other, "b.py": other + stub}), warned
        )
        copied = self.judge({"a.py": stub}, {"a.py": other + stub, "b.py": stub})
        self.assertEqual(copied, {"after": ("block", None)})

    def test_without_a_base_nothing_is_known_to_be_older(self):
        workspace = self.workspace({"a.py": "def after(amount): pass\n"})
        workspace.commit()
        self.assertEqual([f.severity for f in stubs.run(workspace.context(everything=True)).findings], ["block"])

    def test_calling_the_change_a_refactoring_does_not_help(self):
        workspace = self.workspace({"README.md": "x\n"})
        workspace.commit()
        workspace.write({"a.py": "def after(amount): pass\n"})
        self.assertEqual([f.severity for f in stubs.run(workspace.context(kind="refactor")).findings], ["block"])

    def test_every_context_has_a_reading(self):
        self.assertEqual(set(stubs._READINGS), {*STUB_CONTEXTS, "unchanged", "emptied"})


class ConstantReturnTest(IsolatedCase):
    def run_on(self, source):
        return stubs.run(self.workspace({"a.py": source}).context(everything=True))

    def test_a_literal_that_ignores_the_parameters(self):
        for body in ("return 120.0", "return ''", "return []", "return {'ok': True}"):
            with self.subTest(body=body):
                result = self.run_on(f"def f(amount, rate): {body}\n")
                self.assertEqual(reported(result), [("B002", "f", "constant-return")])
                self.assertEqual((result.findings[0].severity, result.status), ("warn", "pass"))

    def test_constants_that_are_fine(self):
        for source in (
            "def version(): return '1.0'\n",
            "class C:\n    def name(self): return 'c'\n",
            "def f(x): return x or 1\n",
        ):
            with self.subTest(source=source):
                self.assertEqual(reported(self.run_on(source)), [])


class SyntaxTest(IsolatedCase):
    def test_a_file_that_does_not_parse(self):
        ctx = self.workspace({"a.py": "def f(:\n", "b.py": "x = 1\n"}).context(everything=True)
        result = syntax.run(ctx)
        self.assertEqual([(f.rule, f.file, f.line, f.severity) for f in result.findings], [("S001", "a.py", 1, "warn")])
        self.assertEqual((result.status, result.stats), ("pass", {"files": 2, "unparsed": 1}))
        self.assertEqual(stubs.run(ctx).skipped, "no-python-functions")

    def test_no_python_in_scope(self):
        self.assertEqual(syntax.run(self.workspace({"a.js": "}{"}).context(everything=True)).skipped, "no-python-files")


if __name__ == "__main__":
    unittest.main()
