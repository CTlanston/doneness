"""The function index, body spans and mutants, and what counts as an assertion."""

import ast
import textwrap
import unittest

from doneness import langs
from doneness.langs.base import STUB_CONTEXTS, scan_waivers
from doneness.langs.python import PythonSupport

PYTHON = PythonSupport()


def index(source, path="pkg/module.py"):
    data = textwrap.dedent(source) if isinstance(source, str) else source
    return PYTHON.index(path, data.encode("utf-8") if isinstance(data, str) else data)


def only(source, **where):
    """The single function of a piece of source."""
    (function,) = index(source, **where).functions
    return function


def replaced(source, name="f"):
    """Every mutant of one function, as whole files."""
    data = textwrap.dedent(source).encode("utf-8") if isinstance(source, str) else source
    function = next(fn for fn in index(data).functions if fn.qualname == name)
    start, end = function.body_span
    return {key: data[:start] + text + data[end:] for key, text in PYTHON.mutants(function).items()}


class FunctionIndexTest(unittest.TestCase):
    def test_which_functions_are_listed(self):
        found = index("""
            def top(): return 1
            async def later(): return 1
            class Ledger:
                def total(self):
                    def inner(): return 2
                    return inner()
                class Entry:
                    def amount(self): return 3
            if True:
                def conditional(): return 4
            else:
                def otherwise(): return 5
            try:
                def tried(): return 6
            except ImportError:
                def fallback(): return 7
            finally:
                def last(): return 8
            with open("x") as f:
                def in_with(): return 9
        """)
        names = [fn.qualname for fn in found.functions]
        self.assertEqual(names, [
            "top", "later", "Ledger.total", "Ledger.Entry.amount", "conditional", "otherwise", "tried", "fallback",
            "last", "in_with",
        ])  # fmt: skip
        self.assertEqual([fn.class_name for fn in found.functions[2:4]], ["Ledger", "Entry"])

    def test_kinds(self):
        table = {
            "def f():\n    return 1": "value",
            "def f(x):\n    if x:\n        return x\n    return None": "value",
            "def f():\n    print(1)": "procedure",
            "def f():\n    print(1)\n    return": "procedure",
            "def f():\n    print(1)\n    return None": "procedure",
            "def f():\n    yield 1": "generator",
            "def f():\n    x = yield\n    return x": "generator",
            "def f():\n    yield from g()": "generator",
            "async def f():\n    yield 1": "generator",
            "async def f():\n    return 1": "value",
            # what a nested function returns or yields is its own business
            "def f():\n    def g():\n        return 1\n    register(g)": "procedure",
            "def f():\n    register(lambda: (yield))": "procedure",
            "class C:\n    def __len__(self):\n        return 3": "procedure",  # a sentinel would only crash len()
        }
        for source, expected in table.items():
            with self.subTest(source=source):
                self.assertEqual(only(source).kind, expected)

    def test_lines(self):
        function = only("""\
            @outer
            @inner(
                1)
            def f(a,
                  b):
                '''Doc.'''
                x = a
                return x + b
        """)
        self.assertEqual((function.first_line, function.lineno, function.end_lineno), (1, 4, 8))
        self.assertEqual(function.body_line_count, 2)

    def test_constant_returns(self):
        table = {
            "def f(a): return 120.0": True,
            "def f(a): return {'a': [1, (2, -3)]}": True,
            "def f(*args): return ''": True,
            "def f(self, a): return 1": True,
            "def f(): return 1": False,  # there is nothing to ignore
            "def f(self): return 1": False,
            "def f(a): return a": False,
            "def f(a): return [a]": False,
            "def f(a): return None": False,  # that is a stub, and reported as one
            "def f(a):\n    log(a)\n    return 1": False,
        }
        for source, expected in table.items():
            with self.subTest(source=source):
                self.assertIs(only(source).constant_return, expected)

    def test_files_that_do_not_parse(self):
        for source, line in (("def f(:\n", 1), ("x = 1\n  y = 2\n", 2), (b"\x00", 1), (b"x = '\xff'\n", 1)):
            with self.subTest(source=source):
                found = index(source) if isinstance(source, bytes) else PYTHON.index("a.py", source.encode())
                self.assertEqual(found.functions, [])
                self.assertEqual(found.parse_error[0], line)

    def test_classes(self):
        classes = index(
            "class A(pkg.Base, Generic[T]):\n    def f(self): ...\n    if X:\n        def g(self): ...\n"
        ).classes
        self.assertEqual((classes["A"].bases, classes["A"].methods), (("Base", "Generic"), ("f", "g")))

    def test_main_guard(self):
        self.assertTrue(index('if __name__ == "__main__":\n    main()\n').has_main_guard)
        self.assertTrue(index('if "__main__" == __name__:\n    main()\n').has_main_guard)
        self.assertFalse(index('if __name__ == "module":\n    main()\n').has_main_guard)


class StubTest(unittest.TestCase):
    def test_forms(self):
        table = {
            "'''Only words.'''": "docstring-only",
            "pass": "pass",
            "'''Words.'''; pass": "pass",
            "...": "ellipsis",
            "raise NotImplementedError": "not-implemented",
            "raise NotImplementedError('later')": "not-implemented",
            "raise builtins.NotImplementedError()": "not-implemented",
            "return NotImplemented": "return-notimplemented",
            "return": "return-none",
            "return None": "return-none",
            "raise ValueError": None,
            "return 0": None,
            "return False": None,
            "x = 1": None,
            "pass; pass": None,
        }
        for body, expected in table.items():
            with self.subTest(body=body):
                self.assertEqual(only(f"def f(x): {body}").stub_form, expected)

    def exemption(self, source, **where):
        return only(source, **where).exempt_reason

    def test_1_decorators(self):
        for decorator in (
            "abstractmethod", "abc.abstractmethod", "abstractproperty", "typing.overload", "singledispatch",
            "functools.singledispatchmethod",
        ):  # fmt: skip
            for body in ("...", "raise NotImplementedError"):
                with self.subTest(decorator=decorator, body=body):
                    self.assertIn("decorated with", self.exemption(f"@{decorator}\ndef f(x): {body}"))
        self.assertIsNone(self.exemption("@cached\ndef f(x): ..."))

    def test_1_decorators_for_which_a_docstring_is_enough(self):
        for decorator in ("click.group()", "cli.group('db', cls=Sorted)", "hookspec", "hookspec(firstresult=True)"):
            with self.subTest(decorator=decorator):
                self.assertIn("decorated with", self.exemption(f"@{decorator}\ndef f(): '''Help.'''"))
                # a group runs before each of its commands, so this one would break them all
                self.assertIsNone(self.exemption(f"@{decorator}\ndef f(): raise NotImplementedError"))

    def test_2_abstract_bases(self):
        for header in (
            "class C(Protocol)",
            "class C(typing.Protocol[T])",
            "class C(ABC)",
            "class C(metaclass=abc.ABCMeta)",
        ):
            with self.subTest(header=header):
                self.assertIsNotNone(self.exemption(f"{header}:\n    def f(self): ..."))
        self.assertIsNone(self.exemption("class C(Thing):\n    def f(self): ..."))

    def test_3_names_of_abstractions(self):
        for name in (
            "BaseExporter",
            "AbstractStore",
            "ExporterBase",
            "LoggingMixin",
            "ExporterInterface",
            "StoreProtocol",
        ):
            with self.subTest(name=name):
                self.assertIsNotNone(self.exemption(f"class {name}:\n    def f(self): raise NotImplementedError"))
        for name in ("Baseline", "Based", "Exporter", "Abstraction", "Mixing"):
            with self.subTest(name=name):
                self.assertIsNone(self.exemption(f"class {name}:\n    def f(self): raise NotImplementedError"))

    def test_5_conventional_hooks(self):
        for name in ("close", "__init__", "__exit__", "setUp", "teardown_method"):
            with self.subTest(name=name):
                self.assertIsNotNone(self.exemption(f"class C:\n    def {name}(self): pass"))
                # saying "not implemented" is no convention for having nothing to do
                self.assertIsNone(self.exemption(f"class C:\n    def {name}(self): raise NotImplementedError"))
        self.assertIsNone(self.exemption("class C:\n    def open(self): pass"))
        self.assertIsNotNone(self.exemption("def _noop(*args): pass"))

    def test_6_type_checking_and_interface_files(self):
        self.assertIsNotNone(self.exemption("if TYPE_CHECKING:\n    def f(x): ..."))
        self.assertIsNotNone(self.exemption("if typing.TYPE_CHECKING:\n    def f(x): ..."))
        self.assertIsNone(self.exemption("if DEBUG:\n    def f(x): ..."))
        self.assertIsNone(self.exemption("if TYPE_CHECKING:\n    x = 1\nelse:\n    def f(x): ..."))
        self.assertIsNotNone(self.exemption("def f(x): ...", path="pkg/module.pyi"))

    CONTEXTS = (
        ("def f(x): ...", None),
        ("class C:\n    def f(self): ...", "method"),
        ("class C:\n    @deco\n    def f(self): ...", "method"),
        ("if X:\n    class C:\n        def f(self): ...", "method"),
        ("@deco\ndef f(x): ...", "decorated"),
        ("@deco(1)\nasync def f(x): ...", "decorated"),
        ("try:\n    import x\nexcept ImportError:\n    def f(x): ...", "conditional"),
        ("if X:\n    pass\nelse:\n    def f(x): ...", "conditional"),
        ("if TYPE_CHECKING:\n    x = 1\nelse:\n    def f(x): ...", "conditional"),
        ("down_revision = None\ndef f(): ...", "migration"),
        ("class C:\n    def f(self): return 1", None),  # this one has a body
    )

    def test_what_may_make_one_legitimate(self):
        for source, expected in self.CONTEXTS:
            with self.subTest(source=source):
                self.assertEqual(only(source).stub_context, expected)
        self.assertEqual({context for _, context in self.CONTEXTS if context}, set(STUB_CONTEXTS))

    def test_the_directory_of_a_migration(self):
        self.assertEqual(only("def f(): ...", path="shop/migrations/0002_x.py").stub_context, "migration")
        self.assertIsNone(only("def f(): ...", path="shop/migrations.py").stub_context)


class SameCodeTest(unittest.TestCase):
    """Whether anything but comments, docstrings and layout differs between two versions of a file."""

    BEFORE = (
        '"""Sums."""\nimport os\n\n'
        'class A:\n    """A."""\n    def f(self, x):\n        """F."""\n        return x + 1\n'
    )

    def same(self, after, *, before=BEFORE, path="a.py"):
        return langs.for_path(path).same_code(before.encode(), after.encode())

    def test_what_does_not_count(self):
        edits = {
            "nothing": ("", ""),
            "a comment": ("x + 1", "x + 1  # one more"),
            "the docstring of a module": ('"""Sums."""\n', ""),
            "the docstring of a class": ('"""A."""', '"""Another text."""'),
            "the docstring of a function": ('        """F."""\n', ""),
            "blank lines": ("\nclass", "\n\n\nclass"),
            "parentheses": ("x + 1", "(x + 1)"),
        }
        for name, (old, new) in edits.items():
            with self.subTest(name):
                self.assertTrue(self.same(self.BEFORE.replace(old, new) if old else self.BEFORE))

    def test_what_does(self):
        edits = {
            "an expression": ("x + 1", "x + 2"),
            "a name": ("def f", "def g"),
            "a default": ("x)", "x=0)"),
            "a decorator": ("    def f", "    @cached\n    def f"),
            "an import": ("import os\n", ""),
            "a string that is not a docstring": ("return x + 1", 'return "F."'),
            "only the docstring left": ("        return x + 1\n", ""),
            "a syntax error": ("x + 1", "x +"),
        }
        for name, (old, new) in edits.items():
            with self.subTest(name):
                self.assertFalse(self.same(self.BEFORE.replace(old, new)))

    def test_when_in_doubt(self):
        self.assertFalse(self.same("x = (\n", before="x = (\n"))  # nothing is known about a file that does not parse
        deep = "x = " + "-" * 100_000 + "1\n"
        self.assertFalse(self.same(deep, before=deep))
        self.assertTrue(self.same("echo hello\n", before="echo hello\n", path="a.sh"))
        self.assertFalse(self.same("echo hello # you\n", before="echo hello\n", path="a.sh"))


class SpanTest(unittest.TestCase):
    """The body is cut out by byte offsets, so every shape of a file has to line up."""

    SHAPES = {
        "one line": ("def f(x): return x\n", "return x"),
        "several statements on one line": ("def f(x): y = x; return y\n", "y = x; return y"),
        "text before it on the line is not ASCII": ('class C: s = "äöü✔"\ndef f(x, y="äöü✔"): return x\n', "return x"),
        "the docstring stays": ("def f(x):\n    '''Döc.'''\n    return x\n", "return x"),
        "decorated": ("@cache\ndef f(x):\n    return x\n", "return x"),
        "async": ("async def f(x):\n    await x\n    return x\n", "await x\n    return x"),
        "tabs": ("def f(x):\n\ty = x\n\treturn y\n", "y = x\n\treturn y"),
        "CRLF": (b"def f(x):\r\n    y = x\r\n    return y\r\n", "y = x\r\n    return y"),
        "a comment above the body stays": ("def f(x):\n    # why\n    return x  # because\n", "return x"),
        "it begins with a decorated function": (
            "def f(x):\n    @ cache\n    def g(): return x\n    return g\n",
            "@ cache\n    def g(): return x\n    return g",
        ),
        "a string over several lines": ('def f(x):\n    return """\n  é\n"""\n', 'return """\n  é\n"""'),
        "form feeds do not end lines": ("x = 'a\x0cb'\ndef f(x): return x\n", "return x"),
        "no newline at the end": ("def f(x):\n    return x", "return x"),
    }  # fmt: skip

    def test_body_text(self):
        for name, (source, expected) in self.SHAPES.items():
            data = source if isinstance(source, bytes) else source.encode("utf-8")
            with self.subTest(name):
                function = next(fn for fn in index(data).functions if fn.name == "f")
                start, end = function.body_span
                self.assertEqual(data[start:end].decode("utf-8"), expected)

    def test_every_mutant_of_every_shape_parses(self):
        for name, (source, _) in self.SHAPES.items():
            for mutant, content in replaced(source).items():
                with self.subTest(name, mutant=mutant):
                    tree = ast.parse(content)
                    function = next(n for n in ast.walk(tree) if getattr(n, "name", None) == "f")
                    self.assertLessEqual(len(function.body), 3)

    def test_nothing_to_replace(self):
        self.assertIsNone(only("def f(x): '''Only words.'''").body_span)

    def test_files_whose_offsets_cannot_be_trusted(self):
        table = (
            (b"\xef\xbb\xbfdef f(x): return x\n", "byte-order-mark"),
            (b"# -*- coding: latin-1 -*-\ndef f(x): return '\xe9'\n", "encoding-iso-8859-1"),
            (b"# coding: utf-8\ndef f(x): return x\n", None),
        )
        for source, expected in table:
            with self.subTest(expected=expected):
                self.assertEqual(only(source).unprobeable, expected)


class MutantTest(unittest.TestCase):
    """Mutants are run here, not only parsed: a stub that fails for the wrong reason proves nothing."""

    def run_mutant(self, source, mutant, call):
        namespace = {}
        exec(compile(replaced(source)[mutant], "mutant", "exec"), namespace)
        return eval(call, namespace)

    def test_a_function_with_a_value(self):
        source = "def f(x):\n    return x + 1\n"
        self.assertEqual(sorted(replaced(source)), ["A", "B", "C"])
        self.assertIsNone(self.run_mutant(source, "A", "f(1)"))
        self.assertEqual(type(self.run_mutant(source, "B", "f(1)")).__name__, "DonenessPlacebo")
        with self.assertRaises(BaseException) as caught:
            self.run_mutant(source, "C", "f(1)")
        self.assertNotIsInstance(caught.exception, Exception)  # `except Exception` must not hide it
        self.assertEqual(str(caught.exception), "doneness placebo: f")

    def test_a_procedure_has_no_other_value_to_return(self):
        self.assertEqual(sorted(replaced("def f(x):\n    x.append(1)\n")), ["A", "C"])

    def test_a_generator_stays_a_generator(self):
        source = "def f(x):\n    yield x\n"
        self.assertEqual(self.run_mutant(source, "A", "list(f(1))"), [])
        self.assertEqual(len(self.run_mutant(source, "B", "list(f(1))")), 1)
        self.assertEqual(self.run_mutant(source, "C", "f(1).__class__.__name__"), "generator")
        with self.assertRaisesRegex(BaseException, "doneness placebo: f"):
            self.run_mutant(source, "C", "list(f(1))")

    def test_an_async_generator_stays_one(self):
        source = "async def f(x):\n    yield x\n"
        for mutant in "ABC":
            with self.subTest(mutant=mutant):
                self.assertEqual(self.run_mutant(source, mutant, "f(1).__class__.__name__"), "async_generator")

    def test_when_the_name_type_means_something_else(self):
        for source in ("def f(type):\n    return type\n", "type = 3\ndef f(x):\n    return x\n"):
            with self.subTest(source=source):
                self.assertEqual(type(self.run_mutant(source, "B", "f(1)")).__name__, "DonenessPlacebo")

    def test_names_are_quoted_safely(self):
        function = only("class Größe:\n    def f(self): return 1\n")
        self.assertIn("Größe.f".encode(), PYTHON.mutants(function)["C"])


class WaiverTest(unittest.TestCase):
    def test_on_the_definition(self):
        found = index("""
            def f(x):  # doneness: allow[P001] reason="logging only"
                return x
        """)
        self.assertEqual(found.functions[0].waivers, {"P001": "logging only"})
        self.assertEqual((found.waivers[0].line, found.waivers[0].rules, found.bad_waivers), (2, ("P001",), []))

    def test_where_a_waiver_counts(self):
        waiver = '# doneness: allow[P001,P005] reason="why"'
        both = {"P001": "why", "P005": "why"}
        table = {
            "the line above": (f"{waiver}\ndef f(x):\n    return x\n", both),
            "above the decorator": (f"{waiver}\n@cache\ndef f(x):\n    return x\n", both),
            "the end of a long header": (f"def f(\n    x,\n):  {waiver}\n    return x\n", both),
            "two lines above": (f"{waiver}\n\ndef f(x):\n    return x\n", {}),
            "at the end of the line above": (f"y = 1  {waiver}\ndef f(x):\n    return x\n", {}),
            "inside the body": (f"def f(x):\n    return x  {waiver}\n", {}),
            "in a string": (f"def f(x='''{waiver}'''):\n    return x\n", {}),
        }
        for name, (source, expected) in table.items():
            with self.subTest(name):
                self.assertEqual(index(source).functions[0].waivers, expected)

    def test_a_waiver_needs_a_reason(self):
        for comment in (
            "# doneness: allow[P001]",
            '# doneness: allow[P001] reason=""',
            "# doneness: allow[P001] because",
        ):
            with self.subTest(comment=comment):
                found = index(f"x = 1  {comment}\n")
                self.assertEqual((found.waivers, found.bad_waivers), ([], [1]))

    def test_text_that_waives_nothing(self):
        for comment in ("# doneness: allow[] reason='x'", '# doneness: allow[RULE] reason="…"', "# doneness is fine"):
            with self.subTest(comment=comment):
                found = index(f"x = 1  {comment}\n")
                self.assertEqual((found.waivers, found.bad_waivers), ([], []))

    def test_other_languages(self):
        source = (
            '// doneness: allow[B003] reason="vendor wording"\nx = 1; /* doneness: allow[B004] */\nurl = "http://x"\n'
        )
        found = langs.for_path("a.js").index("a.js", source.encode())
        self.assertEqual([(w.line, w.rules, w.own_line) for w in found.waivers], [(1, ("B003",), True)])
        self.assertEqual(found.bad_waivers, [2])
        self.assertEqual(scan_waivers([]), ([], []))


class ImportTest(unittest.TestCase):
    def test_forms(self):
        table = {
            "import a": ["a"],
            "import a.b.c as d": ["a", "a.b", "a.b.c"],
            "from a.b import c, d": ["a", "a.b", "a.b.c", "a.b.d"],
            "from a import *": ["a"],
            "from . import x": ["pkg", "pkg.x"],
            "from .x import y": ["pkg", "pkg.x", "pkg.x.y"],
            "from .. import top": ["top"],
            "from ... import beyond": [],
            "importlib.import_module('a.b')": ["a", "a.b"],
            "import_module('.x', __package__)": ["pkg", "pkg.x"],
            "__import__('a')": ["a"],
            "import_module(name)": [],
            "def f():\n    import late": ["late"],
        }
        for source, expected in table.items():
            with self.subTest(source=source):
                self.assertEqual(index(source).imports, expected)


class SignalTest(unittest.TestCase):
    """What can fail in a test, and what only looks as if it could."""

    def signals(self, body, extra=""):
        source = f"def test_it(self):\n{textwrap.indent(textwrap.dedent(body).strip(), '    ')}\n{extra}"
        return next(fn for fn in index(source, path="tests/test_a.py").functions if fn.name == "test_it")

    def test_table(self):
        table = {
            # plain assertions
            "assert total() == 3": "real",
            "assert x": "real",
            "assert True": "constant",
            "assert 'text'": "constant",
            "assert not False": "constant",
            "assert not None": "constant",
            "assert False": "real",
            "assert 1 == 1": "constant",
            "assert 1 < 2 < 3": "constant",
            "assert x == x": "constant",
            "assert x.a is x.a": "constant",
            "assert f() is f()": "real",  # a cache, for example
            "assert x != x": "real",  # how one tests for NaN
            "assert len(x) >= 0": "constant",
            "assert len(x) > 0": "real",
            "assert x or True": "constant",
            "assert x and True": "real",
            "assert isinstance(x, object)": "constant",
            "assert isinstance(x, int)": "real",
            "assert (x, 'message')": "constant",
            "assert [*x]": "real",
            "assert {}": "real",
            # unittest
            "self.assertTrue(True)": "constant",
            "self.assertTrue(x)": "real",
            "self.assertEqual(1, 1)": "constant",
            "self.assertEqual(x, x)": "constant",
            "self.assertEqual(f(), f())": "real",
            "self.assertEqual(x, 1)": "real",
            "self.assertEqual(1, 1, msg)": "constant",
            "self.assertEqual(*pair)": "real",
            "self.assertRaises(ValueError, f)": "real",
            "with self.assertLogs('x'): f()": "real",
            "with self.assertRaisesRegex(ValueError, 'x'): f()": "real",
            "self.fail('no')": "real",
            "raise AssertionError('no')": "real",
            "raise ValueError": None,
            "self.assertOutput('ok')": "real",  # a helper that may look at state of its own
            # pytest and friends
            "with pytest.raises(ValueError): f()": "real",
            "with pytest.warns(UserWarning): f()": "real",
            "pytest.fail('no')": "real",
            "np.testing.assert_allclose(a, b)": "real",
            "np.testing.assert_allclose(a, a)": "constant",
            "expect(page).to_have_title('x')": "real",
            "check_total(x)": "real",
            "self.verify_total(x)": "real",
            "billing.verify_total(x)": None,  # the code under test
            # mocks
            "client.post.assert_called_once_with(1)": "mock",
            "client.post.assert_not_called()": "mock",
            "client.post.assert_awaited_once()": "mock",
            "client.post.assert_has_calls([])": "mock",
            # nothing
            "f()": None,
            "x = f()": None,
            "print('assert True')": None,
        }  # fmt: skip
        for body, expected in table.items():
            with self.subTest(body=body):
                self.assertEqual(self.signals(body).signals, (expected,) if expected else ())

    def test_nested_blocks_count_and_nested_functions_do_not(self):
        body = """
            for x in y:
                if x:
                    assert x == 1
            def helper():
                assert x == 2
            lambda: check_total(x)
        """
        self.assertEqual(self.signals(body).signals, ("real",))

    def test_helpers_of_the_same_file(self):
        extra = """
def outer(x):
    inner(x)

def inner(x):
    assert x == 1

def harmless(x):
    assert True
"""
        self.assertEqual(self.signals("outer(1)", extra).signals, ("real",))
        self.assertEqual(self.signals("harmless(1)", extra).signals, ())

    def test_in_source_order(self):
        body = "m.assert_called()\nassert True\nassert x"
        self.assertEqual(self.signals(body).signals, ("mock", "constant", "real"))

    def test_skips(self):
        for decorator, expected in (
            ("unittest.skip('x')", True), ("pytest.mark.skip", True), ("pytest.mark.skip(reason='x')", True),
            ("pytest.mark.xfail", True), ("pytest.mark.xfail(strict=False)", True),
            ("pytest.mark.xfail(strict=True)", False), ("unittest.skipIf(X, 'x')", False),
            ("unittest.skipUnless(X, 'x')", False), ("pytest.mark.skipif(X)", False),
        ):  # fmt: skip
            with self.subTest(decorator=decorator):
                source = f"@{decorator}\ndef test_it():\n    assert f() == 1\n"
                self.assertIs(only(source).skip_marker, expected)
                source = f"@{decorator}\nclass TestIt:\n    def test_it(self):\n        assert f() == 1\n"
                self.assertIs(only(source).skip_marker, expected)

    def test_skips_as_the_first_statement(self):
        for statement in ("pytest.skip('x')", "self.skipTest('x')", "raise unittest.SkipTest('x')", "raise SkipTest"):
            with self.subTest(statement=statement):
                self.assertTrue(self.signals(f"{statement}\nassert f()").skip_marker)
                self.assertFalse(self.signals(f"if not X:\n    {statement}\nassert f()").skip_marker)

    def test_swallowed_assertions(self):
        swallowing = {
            "except Exception": "try:\n    assert f() == 1\nexcept Exception:\n    pass",
            "a bare except": "try:\n    assert f() == 1\nexcept:\n    print('oh')",
            "a tuple": "try:\n    assert f() == 1\nexcept (ValueError, AssertionError) as e:\n    log(e)",
            "a loop without another chance to fail": (
                "for x in y:\n    try:\n        assert x\n    except Exception:\n        pass"
            ),
        }
        for name, body in swallowing.items():
            with self.subTest(name):
                self.assertTrue(self.signals(body).swallows_assertion)
        fine = {
            "another exception": "try:\n    assert f() == 1\nexcept ValueError:\n    pass",
            "raised again": "try:\n    assert f() == 1\nexcept Exception:\n    raise",
            "turned into a failure": "try:\n    assert f() == 1\nexcept Exception:\n    self.fail('no')",
            "no assertion inside": "try:\n    f()\nexcept Exception:\n    pass\nassert g()",
            "only finally": "try:\n    assert f() == 1\nfinally:\n    close()",
            "an earlier handler fits": (
                "try:\n    assert f() == 1\nexcept AssertionError:\n    raise\nexcept Exception:\n    pass"
            ),
            "a retry": (
                "for x in y:\n    try:\n        assert x\n        break\n"
                "    except AssertionError:\n        wait()\nelse:\n    self.fail('never')"
            ),
        }
        for name, body in fine.items():
            with self.subTest(name):
                self.assertFalse(self.signals(body).swallows_assertion)


if __name__ == "__main__":
    unittest.main()
