"""Python support, built on the standard library's own parser.

This is the only module in the project that imports ``ast``. It reports facts (this body is ``pass``, this
assertion compares a name with itself) and leaves the judgement to the gates.
"""

from __future__ import annotations

import ast
import functools
import io
import re
import threading
import tokenize
import warnings
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from doneness.langs.base import (
    BaseSupport,
    ClassInfo,
    Comment,
    Feature,
    FunctionInfo,
    ModuleIndex,
    Waiver,
    scan_waivers,
)

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCTIONS, ast.ClassDef, ast.Lambda)

# --- stub exemptions -------------------------------------------------------------------------------------------

# These declare a function that others implement, or make it the fallback of a generic function.
_DECLARING_DECORATORS = {"abstractmethod", "abstractproperty", "overload", "singledispatch", "singledispatchmethod"}
# With these the docstring is all there is to write: a group of Click commands, the specification of a pluggy hook.
_NOOP_DECORATORS = {"group", "hookspec"}
_ABSTRACT_BASES = {"Protocol", "ABC"}
_ABSTRACT_NAME = re.compile(r"^(Abstract|Base)[A-Z]|(Base|Mixin|Interface|Protocol|ABC)$")
_NOOP_HOOKS = {
    "__init__", "__post_init__", "__enter__", "__exit__", "__aenter__", "__aexit__", "__del__",
    "__init_subclass__", "close", "setUp", "tearDown", "setup", "teardown", "setup_method", "teardown_method",
    "noop", "_noop", "no_op", "_no_op", "do_nothing", "_do_nothing",
}  # fmt: skip

# --- assertion signals -----------------------------------------------------------------------------------------

_MOCK_ASSERTIONS = re.compile(
    r"assert_(called|called_once|called_with|called_once_with|any_call|has_calls|not_called"
    r"|awaited\w*|not_awaited|any_await|has_awaits)"
)
# Assertions that expect an exception, a warning or a log record. They check behaviour even though their own
# arguments are often literals.
_EXPECTING = re.compile(r"assert(Raises|Warns|Logs|NoLogs)\w*")
# Assertions whose arguments are the whole check. Only for these does "every argument is a literal" prove that
# nothing is being tested; an unknown helper such as `self.assertOutput("ok")` may look at state of its own.
_VALUE_ASSERTIONS: dict[str, int] = {
    **dict.fromkeys(("assertTrue", "assertFalse", "assert_", "assertIsNone", "assertIsNotNone"), 1),
    **dict.fromkeys(
        (
            "assertEqual", "assertEquals", "assertNotEqual", "assertIs", "assertIsNot", "assertIn", "assertNotIn",
            "assertIsInstance", "assertNotIsInstance", "assertAlmostEqual", "assertNotAlmostEqual",
            "assertGreater", "assertGreaterEqual", "assertLess", "assertLessEqual", "assertRegex",
            "assertNotRegex", "assertCountEqual", "assertMultiLineEqual", "assertSequenceEqual",
            "assertListEqual", "assertTupleEqual", "assertSetEqual", "assertDictEqual", "assertStartsWith",
            "assertEndsWith", "assertHasAttr", "assert_equal", "assert_array_equal", "assert_allclose",
            "assert_almost_equal", "assert_array_almost_equal", "assert_frame_equal", "assert_series_equal",
            "assert_index_equal",
        ),
        2,
    ),
}  # fmt: skip
_CHECKING_HELPER = re.compile(r"(expect|check_|verify_|validate_|should_)")

# --- mutants ---------------------------------------------------------------------------------------------------

_TYPE = "type"
_TYPE_UNSHADOWED = "().__class__.__class__"  # reaches the builtin when a parameter is called "type"

_PARSE_LOCK = threading.Lock()  # warnings.catch_warnings changes process-wide state


def _parse(source: bytes, path: str) -> ast.Module:
    with _PARSE_LOCK, warnings.catch_warnings():
        warnings.simplefilter("ignore")  # invalid escapes in the project under test are not our news
        return ast.parse(source, filename=path)


def _code(source: bytes) -> str:
    """The syntax tree as text, without docstrings. Comments, layout and line numbers are not in it anyway."""
    tree = _parse(source, "<code>")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, *_FUNCTIONS)):
            node.body = _after_docstring(node.body)
    return ast.dump(tree)


def _last_name(node: ast.expr) -> str:
    """Last component of a dotted name, looking through calls and subscripts: ``a.b.c(…)`` -> ``c``."""
    while isinstance(node, (ast.Call, ast.Subscript)):
        node = node.func if isinstance(node, ast.Call) else node.value
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _after_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if body and isinstance(body[0], ast.Expr):
        value = body[0].value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return body[1:]
    return body


def _own_nodes(body: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Walk statements without entering nested functions, lambdas or classes."""
    stack = [node for node in body if not isinstance(node, _SCOPES)]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(child for child in ast.iter_child_nodes(node) if not isinstance(child, _SCOPES))


def _blocks(node: ast.stmt) -> Iterator[list[ast.stmt]]:
    """Statement lists directly inside a compound statement that does not open a new scope, in source order."""
    inner = [*getattr(node, "handlers", ()), *getattr(node, "cases", ())]
    blocks = [getattr(node, "body", []), *(part.body for part in inner)]
    blocks += [getattr(node, "orelse", []), getattr(node, "finalbody", [])]
    yield from filter(None, blocks)


# --------------------------------------------------------------------------------------------------------------
# Literals and constant truth


def _is_literal(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_literal(item) for item in node.elts)
    if isinstance(node, ast.Dict):
        return all(key is not None and _is_literal(key) for key in node.keys) and all(
            _is_literal(value) for value in node.values
        )
    return isinstance(node, ast.UnaryOp) and _is_literal(node.operand)


def _literal_truth(node: ast.expr) -> bool | None:
    """Truth value of an expression that can be told from its text alone, else None."""
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        if any(isinstance(item, ast.Starred) for item in node.elts):
            return None
        return bool(node.elts)  # a non-empty display is true whatever it holds: `assert (x, "message")`
    if isinstance(node, ast.Dict):
        return bool(node.keys) if None not in node.keys else None
    if _is_literal(node):
        try:
            return bool(ast.literal_eval(node))
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return None
    return None


def _same_value(left: ast.expr, right: ast.expr) -> bool:
    """True when both sides are the same expression and evaluating it twice cannot differ.

    A call may answer differently the second time, so `f() is f()` is a real check (a cache, a singleton).
    """
    if ast.dump(left) != ast.dump(right):
        return False
    volatile = (ast.Call, ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr)
    return not any(isinstance(node, volatile) for node in ast.walk(left))


def _always_true(node: ast.expr) -> bool:
    """True when the expression cannot be false, whatever the program does."""
    truth = _literal_truth(node)
    if truth is not None:
        return truth
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _literal_truth(node.operand) is False
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return any(_always_true(value) for value in node.values)
    if isinstance(node, ast.Compare):
        operands = [node.left, *node.comparators]
        if all(_is_literal(operand) for operand in operands):
            return True
        if len(node.ops) == 1:
            left, right = operands
            if isinstance(node.ops[0], (ast.Eq, ast.Is, ast.LtE, ast.GtE)) and _same_value(left, right):
                return True
            is_len = isinstance(left, ast.Call) and isinstance(left.func, ast.Name) and left.func.id == "len"
            zero = isinstance(right, ast.Constant) and right.value == 0 and right.value is not False
            return is_len and zero and isinstance(node.ops[0], ast.GtE)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "isinstance":
        return len(node.args) == 2 and isinstance(node.args[1], ast.Name) and node.args[1].id == "object"
    return False


# --------------------------------------------------------------------------------------------------------------
# Assertion signals


def _classify_call(call: ast.Call) -> str | None:
    name = _last_name(call.func)
    is_method = isinstance(call.func, ast.Attribute)
    if is_method and _MOCK_ASSERTIONS.fullmatch(name):
        return "mock"
    if name in ("raises", "warns") or _EXPECTING.fullmatch(name):
        return "real"
    if name.startswith("assert"):
        checked = call.args[: _VALUE_ASSERTIONS.get(name, 0)]
        if any(isinstance(argument, ast.Starred) for argument in checked):
            return "real"
        if checked and all(_is_literal(argument) for argument in checked):
            return "constant"
        if len(checked) == 2 and _same_value(*checked):
            return "constant"
        return "real"
    if name == "fail":
        return "real"
    # `verify_total(x)` and `self.verify_total(x)` are helpers; `billing.verify_total(x)` is the code
    # under test, and calling it proves nothing by itself.
    receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
    own = receiver is None or (isinstance(receiver, ast.Name) and receiver.id in ("self", "cls"))
    return "real" if own and _CHECKING_HELPER.match(name) else None


class _Signals:
    """Classifies what in a test can fail."""

    def __init__(self, tree: ast.Module):
        self._tree = tree

    @functools.cached_property
    def _real_helpers(self) -> set[str]:
        """Names of functions in this file that contain a real assertion, directly or through each other."""
        calls: dict[str, set[str]] = {}
        real: set[str] = set()
        for function in ast.walk(self._tree):
            if not isinstance(function, _FUNCTIONS):
                continue
            nodes = list(_own_nodes(function.body))
            if any(self._classify(node, helpers=False) == "real" for node in nodes):
                real.add(function.name)
            called = {_last_name(node.func) for node in nodes if isinstance(node, ast.Call)}
            calls.setdefault(function.name, set()).update(called)
        while True:
            reached = {name for name, called in calls.items() if name not in real and called & real}
            if not reached:
                return real
            real |= reached

    def _classify(self, node: ast.AST, *, helpers: bool = True) -> str | None:
        if isinstance(node, ast.Assert):
            return "constant" if _always_true(node.test) else "real"
        if isinstance(node, ast.Raise):
            return "real" if node.exc is not None and _last_name(node.exc) == "AssertionError" else None
        if isinstance(node, ast.Call):
            kind = _classify_call(node)
            if kind is None and helpers and _last_name(node.func) in self._real_helpers:
                return "real"
            return kind
        return None

    def of(self, body: Iterable[ast.AST]) -> tuple[str, ...]:
        found = [(node, self._classify(node)) for node in _own_nodes(body)]
        located = [(node.lineno, node.col_offset, kind) for node, kind in found if kind]  # type: ignore[attr-defined]
        return tuple(kind for _, _, kind in sorted(located))

    def swallowed(self, body: list[ast.stmt]) -> bool:
        """True when a `try` holds an assertion and the handler that catches its failure lets it pass.

        A `try` inside a loop is a retry when something after or around it can still fail, and is left alone.
        """
        return any(
            self._lets_pass(node) and not (in_loop and self._fails_elsewhere(body, node))
            for node, in_loop in _tries(body)
        )

    def _lets_pass(self, node: ast.Try | ast.TryStar) -> bool:
        catching = next((handler for handler in node.handlers if _catches_assertion(handler)), None)
        if catching is None or not self.of(node.body) or self.of(catching.body):
            return False
        return not any(isinstance(inner, ast.Raise) for inner in _own_nodes(catching.body))

    def _fails_elsewhere(self, body: list[ast.stmt], node: ast.Try | ast.TryStar) -> bool:
        inside = {id(inner) for inner in _own_nodes([node])}
        return any(
            id(other) not in inside and (isinstance(other, ast.Raise) or self._classify(other) == "real")
            for other in _own_nodes(body)
        )


def _tries(body: list[ast.stmt], in_loop: bool = False) -> Iterator[tuple[ast.Try | ast.TryStar, bool]]:
    """Every `try` in this scope, with whether a loop encloses it."""
    for node in body:
        if isinstance(node, (ast.Try, ast.TryStar)):
            yield node, in_loop
        if not isinstance(node, _SCOPES):
            looping = in_loop or isinstance(node, (ast.For, ast.AsyncFor, ast.While))
            for block in _blocks(node):
                yield from _tries(block, looping)


def _catches_assertion(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(_last_name(item) in ("AssertionError", "Exception", "BaseException") for item in types)


def _is_skip(node: ast.expr) -> bool:
    """An unconditional skip decorator, or an xfail that also accepts success."""
    name = _last_name(node)
    if name == "skip":
        return True
    if name != "xfail":
        return False
    keywords = node.keywords if isinstance(node, ast.Call) else []
    return not any(
        keyword.arg == "strict" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
        for keyword in keywords
    )


def _starts_by_skipping(body: list[ast.stmt]) -> bool:
    if not body:
        return False
    first = body[0]
    if isinstance(first, ast.Raise):
        return first.exc is not None and _last_name(first.exc) == "SkipTest"
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Call):
        return ast.unparse(first.value.func) in ("pytest.skip", "skip", "self.skipTest")
    return False


# --------------------------------------------------------------------------------------------------------------
# Functions


def _stub_form(body: list[ast.stmt]) -> str | None:
    """Name the way in which ``body`` (docstring already removed) does nothing, or None if it does something."""
    if not body:
        return "docstring-only"
    if len(body) != 1:
        return None
    only = body[0]
    if isinstance(only, ast.Pass):
        return "pass"
    if isinstance(only, ast.Expr) and isinstance(only.value, ast.Constant) and only.value.value is Ellipsis:
        return "ellipsis"
    if isinstance(only, ast.Raise) and only.exc is not None and _last_name(only.exc) == "NotImplementedError":
        return "not-implemented"
    if isinstance(only, ast.Return):
        if only.value is None or (isinstance(only.value, ast.Constant) and only.value.value is None):
            return "return-none"
        if isinstance(only.value, ast.Name) and only.value.id == "NotImplemented":
            return "return-notimplemented"
    return None


def _kind(name: str, body: list[ast.stmt]) -> str:
    returns_value = False
    for node in _own_nodes(body):
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return "generator"
        if isinstance(node, ast.Return) and node.value is not None:
            returns_value |= not (isinstance(node.value, ast.Constant) and node.value.value is None)
    is_dunder = name.startswith("__") and name.endswith("__")
    return "value" if returns_value and not is_dunder else "procedure"


def _parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    args = node.args
    listed = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
    return [arg.arg for arg in listed if arg is not None]


def _returns_constant(node: ast.FunctionDef | ast.AsyncFunctionDef, body: list[ast.stmt]) -> bool:
    if len(body) != 1 or not isinstance(body[0], ast.Return) or body[0].value is None:
        return False
    has_input = any(name not in ("self", "cls") for name in _parameters(node))
    return has_input and _is_literal(body[0].value) and _stub_form(body) is None


@dataclass
class _Definition:
    node: ast.FunctionDef | ast.AsyncFunctionDef
    classes: tuple[ast.ClassDef, ...]
    type_checking: bool
    conditional: bool  # inside an `if`, a `try` or another compound statement


def _definitions(
    body: list[ast.stmt],
    classes: tuple[ast.ClassDef, ...] = (),
    type_checking: bool = False,
    conditional: bool = False,
) -> Iterator[_Definition]:
    """Functions and methods in source order. Functions nested in functions belong to the outer one."""
    for node in body:
        if isinstance(node, _FUNCTIONS):
            yield _Definition(node, classes, type_checking, conditional)
        elif isinstance(node, ast.ClassDef):
            yield from _definitions(node.body, (*classes, node), type_checking, conditional)
        elif isinstance(node, ast.If) and _last_name(node.test) == "TYPE_CHECKING":
            yield from _definitions(node.body, classes, True, True)
            yield from _definitions(node.orelse, classes, type_checking, True)
        else:
            for block in _blocks(node):
                yield from _definitions(block, classes, type_checking, True)


def _exemption(definition: _Definition, form: str, is_interface_file: bool) -> str | None:
    """Why a stub is the right body here, when that can be told from this file alone."""
    node = definition.node
    for name in map(_last_name, node.decorator_list):
        if name in _DECLARING_DECORATORS or (name in _NOOP_DECORATORS and form != "not-implemented"):
            return f"decorated with {name}"
    if definition.classes:
        owner = definition.classes[-1]
        for base in owner.bases:
            if _last_name(base) in _ABSTRACT_BASES:
                return f"{owner.name} is a {_last_name(base)}"
        if any(kw.arg == "metaclass" and _last_name(kw.value) == "ABCMeta" for kw in owner.keywords):
            return f"{owner.name} is an abstract base class"
        if _ABSTRACT_NAME.search(owner.name):
            return f"{owner.name} is named as an abstraction"
    if form != "not-implemented" and node.name in _NOOP_HOOKS:
        return f"{node.name} is a conventional no-op"
    if definition.type_checking:
        return "inside `if TYPE_CHECKING:`"
    return "interface file" if is_interface_file else None


def _stub_context(definition: _Definition, is_migration: bool) -> str | None:
    """Which of ``STUB_CONTEXTS`` applies, or None for a plain function that somebody has to have written."""
    if definition.classes:
        return "method"
    if definition.node.decorator_list:
        return "decorated"
    if definition.conditional:
        return "conditional"
    return "migration" if is_migration else None


def _is_migration(tree: ast.Module, path: str) -> bool:
    """True for a step of a database migration: by its directory, or by the name that Alembic looks for in it."""
    return "migrations" in path.split("/")[:-1] or "down_revision" in _assigned(tree)


class _Lines:
    """Converts the parser's (line, UTF-8 byte column) positions to byte offsets in the file."""

    def __init__(self, source: bytes):
        self._source = source
        self._starts = [0]
        for line in source.splitlines(keepends=True):  # for bytes: "\n", "\r" and "\r\n", as the tokenizer does
            self._starts.append(self._starts[-1] + len(line))

    def offset(self, line: int, column: int) -> int:
        return self._starts[line - 1] + column

    def span(self, body: list[ast.stmt]) -> tuple[int, int]:
        first, last = body[0], body[-1]
        start = self.offset(first.lineno, first.col_offset)
        decorators = getattr(first, "decorator_list", None)
        if decorators:
            # A decorated inner function is positioned at its "def". The body starts at the first "@".
            before = self.offset(decorators[0].lineno, decorators[0].col_offset)
            start = self._source.rindex(b"@", 0, before)
        assert last.end_lineno is not None and last.end_col_offset is not None
        return start, self.offset(last.end_lineno, last.end_col_offset)


def _byte_offsets_unusable(source: bytes) -> str | None:
    """Why offsets reported by ``ast`` would not line up with the bytes of this file, or None if they do."""
    if source.startswith(b"\xef\xbb\xbf"):
        return "byte-order-mark"
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(source).readline)
    except SyntaxError:
        return "unknown-encoding"
    return None if encoding == "utf-8" else f"encoding-{encoding}"


# --------------------------------------------------------------------------------------------------------------
# Comments


def _comments(source: bytes) -> tuple[list[Comment], dict[int, int]]:
    """Comment tokens, and for each ``def`` line the line of the colon that ends its header."""
    comments: list[Comment] = []
    headers: dict[int, int] = {}
    pending: int | None = None
    depth = 0
    try:
        for token in tokenize.tokenize(io.BytesIO(source).readline):
            if token.type == tokenize.COMMENT:
                before = token.line[: token.start[1]]
                comments.append(Comment(token.start[0], token.string, not before.strip()))
            elif token.type == tokenize.NAME and token.string == "def":
                pending, depth = token.start[0], 0
            elif token.type == tokenize.OP and pending is not None:
                if token.string in "([{":
                    depth += 1
                elif token.string in ")]}":
                    depth -= 1
                elif token.string == ":" and depth == 0:
                    headers[pending] = token.start[0]
                    pending = None
    except (tokenize.TokenError, SyntaxError, UnicodeDecodeError):
        pass  # the parser accepted the file, so at worst a few comments at the end are missed
    return comments, headers


def _function_waivers(waivers: list[Waiver], first_line: int, header_end: int) -> dict[str, str]:
    """Waivers on the definition line(s) or on the line directly above them."""
    found: dict[str, str] = {}
    for waiver in waivers:
        if waiver.covers(first_line) or first_line < waiver.line <= header_end:
            found.update(dict.fromkeys(waiver.rules, waiver.reason))
    return found


# --------------------------------------------------------------------------------------------------------------
# Imports


def _prefixes(dotted: str) -> list[str]:
    parts = dotted.split(".")
    return [".".join(parts[: i + 1]) for i in range(len(parts))]


def _absolute(level: int, module: str | None, package: list[str]) -> str | None:
    """Dotted name of ``from <level dots><module> import …`` seen from ``package``."""
    if level == 0:
        return module
    if level - 1 > len(package):
        return None
    base = package[: len(package) - (level - 1)]
    return ".".join(base + ([module] if module else []))


def _imports(tree: ast.Module, path: str) -> list[str]:
    package = path.split("/")[:-1]
    found: dict[str, None] = {}

    def add(names: Iterable[str]) -> None:
        found.update(dict.fromkeys(name for name in names if name))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(_prefixes(alias.name))
        elif isinstance(node, ast.ImportFrom):
            module = _absolute(node.level, node.module, package)
            if module is not None:
                add(_prefixes(module))
                add(".".join(filter(None, (module, alias.name))) for alias in node.names if alias.name != "*")
        elif isinstance(node, ast.Call) and _last_name(node.func) in ("import_module", "__import__"):
            target = node.args[0] if node.args else None
            if isinstance(target, ast.Constant) and isinstance(target.value, str):
                bare = target.value.lstrip(".")
                name = _absolute(len(target.value) - len(bare), bare or None, package)
                add(_prefixes(name) if name else ())
    return list(found)


def _is_main_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
        return False
    sides = [node.test.left, *node.test.comparators]
    names = {side.id for side in sides if isinstance(side, ast.Name)}
    values = {side.value for side in sides if isinstance(side, ast.Constant)}
    return "__name__" in names and "__main__" in values


def _assigned(tree: ast.Module) -> set[str]:
    """Names that the module assigns to at its top level."""
    found: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            found.update(target.id for target in targets if isinstance(target, ast.Name))
    return found


def _binds_type(tree: ast.Module) -> bool:
    """True when the module gives the name ``type`` a meaning of its own."""
    for node in tree.body:
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef)) and node.name == _TYPE:
            return True
        imported = node.names if isinstance(node, (ast.Import, ast.ImportFrom)) else ()
        if any((alias.asname or alias.name) == _TYPE for alias in imported):
            return True
    return _TYPE in _assigned(tree)


_SHOWN = {
    "docstring-only": "the body is only a docstring",
    "pass": "the body is only `pass`",
    "ellipsis": "the body is only `...`",
    "not-implemented": "raises NotImplementedError",
    "return-notimplemented": "only returns NotImplemented",
    "return-none": "only returns None",
}


class PythonSupport(BaseSupport):
    """Deep support: function index, stub and assertion analysis, imports and mutants."""

    name = tier = "python"
    features: frozenset[Feature] = frozenset({"functions", "tests", "syntax", "modules", "probes"})
    source_extensions: tuple[str, ...] = (".py",)
    extensions: tuple[str, ...] = (".py", ".pyi")

    def index(self, path: str, source: bytes) -> ModuleIndex:
        try:
            tree = _parse(source, path)
        except SyntaxError as exc:
            return ModuleIndex(parse_error=(exc.lineno or 1, exc.msg or "invalid syntax"))
        except (ValueError, RecursionError, MemoryError) as exc:
            return ModuleIndex(parse_error=(1, str(exc) or type(exc).__name__))

        module = ModuleIndex(
            imports=_imports(tree, path),
            has_main_guard=any(_is_main_guard(node) for node in tree.body),
            unprobeable=_byte_offsets_unusable(source),
        )
        if tree.body:
            module.header_end = max(1, tree.body[0].lineno)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                methods = tuple(d.node.name for d in _definitions(node.body) if not d.classes)
                bases = tuple(filter(None, (_last_name(base) for base in node.bases)))
                module.classes[node.name] = ClassInfo(bases, methods)

        headers: dict[int, int] = {}
        if b"doneness:" in source:  # tokenising is slow and waivers are rare
            comments, headers = _comments(source)
            module.waivers, module.bad_waivers = scan_waivers(comments)

        lines = _Lines(source)
        signals = _Signals(tree)
        module_binds_type = _binds_type(tree)
        is_migration = _is_migration(tree, path)
        for definition in _definitions(tree.body):
            info = self._describe(definition, lines, signals, path.endswith(".pyi"))
            if info.stub_form is not None:
                info.stub_context = _stub_context(definition, is_migration)
            info.unprobeable = info.unprobeable or module.unprobeable
            info.shadows_type = module_binds_type or _TYPE in _parameters(definition.node)
            if module.waivers:
                end = max(headers.get(info.lineno, info.lineno), info.lineno)
                info.waivers = _function_waivers(module.waivers, info.first_line, end)
            module.functions.append(info)
        return module

    def _describe(self, definition: _Definition, lines: _Lines, signals: _Signals, interface: bool) -> FunctionInfo:
        node, classes = definition.node, definition.classes
        body = _after_docstring(node.body)
        form = _stub_form(body)
        decorators = [_last_name(decorator) for decorator in node.decorator_list]
        is_test = node.name.startswith("test")
        info = FunctionInfo(
            qualname=".".join([*(owner.name for owner in classes), node.name]),
            name=node.name,
            lineno=node.lineno,
            first_line=min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)]),
            end_lineno=node.end_lineno or node.lineno,
            is_test=is_test,
            kind=_kind(node.name, body),
            stub_form=form,
            exempt_reason=_exemption(definition, form, interface) if form else None,
            constant_return=_returns_constant(node, body),
            body_span=lines.span(body) if body else None,
            body_line_count=(body[-1].end_lineno or body[-1].lineno) - body[0].lineno + 1 if body else 0,
            class_name=classes[-1].name if classes else None,
        )
        if definition.type_checking:
            info.unprobeable = "type-checking-only"
        elif {"abstractmethod", "overload"} & set(decorators):
            info.unprobeable = "abstract"
        info.omit_probe = info.unprobeable in ("abstract", "type-checking-only")
        info.stub_words = _SHOWN.get(form or "", "")
        if is_test:
            info.signals = signals.of(body)
            info.swallows_assertion = signals.swallowed(body)
            inherited = [decorator for owner in classes for decorator in owner.decorator_list]
            info.skip_marker = any(_is_skip(d) for d in [*node.decorator_list, *inherited]) or (
                _starts_by_skipping(body)
            )
        return info

    def same_code(self, before: bytes, after: bytes) -> bool:
        try:
            return _code(before) == _code(after)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return False

    def mutants(self, fn: FunctionInfo) -> dict[str, bytes]:
        make = _TYPE_UNSHADOWED if fn.shadows_type else _TYPE
        sentinel = f'{make}("DonenessPlacebo", (), {{}})()'
        # BaseException, so that an `except Exception` between the function and the test cannot hide the fact
        # that the function ran.
        crash = f'raise {make}("DonenessPlacebo", (BaseException,), {{}})("doneness placebo: {fn.qualname}")'
        if fn.kind == "generator":
            texts = {"A": "return; yield", "C": f"{crash}; yield", "B": f"yield {sentinel}"}
        elif fn.kind == "value":
            texts = {"A": "return None", "C": crash, "B": f"return {sentinel}"}
        else:
            texts = {"A": "return None", "C": crash}
        return {name: text.encode("utf-8") for name, text in texts.items()}
