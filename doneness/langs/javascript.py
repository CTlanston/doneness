"""Semantic facts for JavaScript and erasable TypeScript. All offsets below are UTF-8 bytes."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from doneness import util
from doneness.langs import node
from doneness.langs.base import (
    Analysis,
    Availability,
    Comment,
    Feature,
    FunctionInfo,
    ModuleIndex,
    SkippedFunction,
    Smell,
    scan_waivers,
)
from doneness.langs.generic import GenericSupport
from doneness.langs.node import Node

_CONSTANT_JS = re.compile(r"""expect\(\s*(true|1|"[^"]*"|'[^']*')\s*\)\.(toBe|toEqual|toBeTruthy)\(\s*(true|1)?\s*\)""")
_SKIPPED_JS = re.compile(r"\b(it|test|describe)\.(skip|todo)\(|\bx(it|describe)\(")
_FUNCTIONS = {"FunctionDeclaration", "FunctionExpression", "ArrowFunctionExpression"}
_VALUE_ASSERTIONS = {
    "ok", "equal", "notEqual", "strictEqual", "notStrictEqual", "deepEqual", "notDeepEqual",
    "deepStrictEqual", "notDeepStrictEqual", "partialDeepStrictEqual", "match", "doesNotMatch",
}  # fmt: skip
_VALUE_MATCHERS = {
    "toBe", "toEqual", "toStrictEqual", "toBeTruthy", "toBeFalsy", "toBeNull", "toBeNaN", "toBeDefined",
    "toBeUndefined", "toBeCloseTo", "toBeGreaterThan", "toBeGreaterThanOrEqual", "toBeLessThan",
    "toBeLessThanOrEqual", "toContain", "toContainEqual", "toHaveLength", "toMatch",
}  # fmt: skip


@dataclass
class _Function(FunctionInfo):
    typed: bool = False
    expression: bool = False


def _walk(tree: Node, *, nested: bool = True) -> Iterator[Node]:
    yield tree
    for _, child in tree.children:
        if nested or child.type not in _FUNCTIONS:
            yield from _walk(child, nested=nested)


def _unwrapped(expr: Node | None) -> Node | None:
    while expr and expr.type == "ParenthesizedExpression":
        expr = expr.get("expression")
    return expr


def _literal(expr: Node | None) -> bool:
    expr = _unwrapped(expr)
    return expr is not None and (
        expr.type == "Literal"
        or (expr.type == "TemplateLiteral" and not expr.many("expressions"))
        or (expr.type == "UnaryExpression" and _literal(expr.get("argument")))
    )


def _name(expr: Node | None) -> str:
    if expr is None or expr.flags & 2:
        return ""
    if expr.type == "MemberExpression":
        owner, key = _name(expr.get("object")), _name(expr.get("property"))
        return f"{owner}.{key}" if owner and key else ""
    return expr.value


def _signals(body: Node) -> Iterator[tuple[str, int]]:
    """Only literal comparisons are strong evidence. Enter callbacks, including waitFor and forEach."""
    for call in _walk(body):
        if call.type != "CallExpression":
            continue
        callee = call.get("callee")
        name = _name(callee)
        args = call.many("arguments")
        if name == "assert" or name.startswith("assert.") or name in ("strictEqual", "deepStrictEqual", "ok", "fail"):
            # A literal message in assert.fail() says nothing about the condition that led to it.
            method = name.removeprefix("assert.").removeprefix("strict.")
            compares = name in ("assert", "assert.strict") or method in _VALUE_ASSERTIONS
            yield ("constant" if compares and args and all(map(_literal, args)) else "real", call.start)
        elif callee and callee.type == "MemberExpression":
            target = callee.get("object")
            while target and target.type == "MemberExpression":
                target = target.get("object")
            if target and target.type == "CallExpression" and _name(target.get("callee")) == "expect":
                actual = target.many("arguments")
                compares = not callee.flags & 2 and _name(callee.get("property")) in _VALUE_MATCHERS
                constant = compares and actual and all(map(_literal, actual + args))
                yield ("constant" if constant else "real", target.start)


def _stub(body: Node, statements: list[Node]) -> str | None:
    if body.type != "BlockStatement":
        return None
    if not statements:
        return "empty"
    if len(statements) == 1 and statements[0].type == "ThrowStatement":
        argument = statements[0].get("argument")
        if argument:
            message = argument.get("arguments") if argument.type in ("NewExpression", "CallExpression") else argument
            if message and message.type == "Literal" and re.search(r"\bnot implemented\b", message.value, re.I):
                return "not-implemented"
    return None


class _Index:
    def __init__(self, source: bytes, parsed: node.Parsed, typed: bool):
        self.source = source
        self.newlines = [m.start() for m in re.finditer(b"\n", source)]
        self.typed = typed
        self.module = ModuleIndex(availability=parsed.availability)
        comments = []
        for start, end in parsed.comments:
            token = source[start:end]
            if not token.startswith((b"//", b"/*", b"#!")):
                raise ValueError("offsets-shifted")
            if b"doneness:" in token:
                prefix = source[source.rfind(b"\n", 0, start) + 1 : start]
                for i, line in enumerate(token.decode().split("\n")):
                    comments.append(Comment(self.line(start) + i, line, not prefix.strip() and i == 0))
        self.module.waivers, self.module.bad_waivers = scan_waivers(comments)

    def line(self, pos: int) -> int:
        return bisect_left(self.newlines, pos) + 1

    def add(
        self,
        owner: Node,
        func: Node,
        name: str,
        *,
        class_name: str = "",
        derived: bool = False,
        test: bool = False,
        skip: int | None = None,
    ) -> None:
        body = func.get("body")
        if not body or body.start >= body.end:
            raise ValueError("invalid body")
        expr = body.type != "BlockStatement"
        statements = [s for s in body.many("body") if not s.flags & 4 and s.type != "EmptyStatement"]
        form = _stub(body, statements)
        ret = (
            body
            if expr
            else statements[0].get("argument")
            if len(statements) == 1 and statements[0].type == "ReturnStatement"
            else None
        )
        value = expr or any(x.type == "ReturnStatement" and x.get("argument") for x in _walk(body, nested=False))
        if owner.kind in ("constructor", "set"):
            value = False
        kind = "generator" if func.flags & 1 else "value" if value else "procedure"
        start, end = body.start, body.end
        if not expr:
            if self.source[start : start + 1] != b"{" or self.source[end - 1 : end] != b"}":
                raise ValueError("offsets-shifted")
            start += 1
            end -= 1
            # Leave directives in place. The replacement starts with a semicolon for ASI.
            for stmt in body.many("body"):
                if not stmt.flags & 4:
                    break
                start = stmt.end
        line = self.line(owner.start)
        qualname = f"{class_name}.{name}" if class_name else name
        info = _Function(
            qualname,
            name,
            line,
            line,
            self.line(owner.end),
            test,
            kind,
            form,
            None,
            bool(func.many("params")) and _literal(ret),
            (start, end),
            self.line(end) - self.line(start) + 1,
            class_name=class_name or None,
            typed=self.typed,
            expression=expr,
        )
        if test:
            facts = list(_signals(body))
            info.signals = tuple(signal for signal, _ in facts)
            info.signal_lines = tuple(self.line(pos) for _, pos in facts)
            info.skip_marker = skip is not None
            info.skip_line = skip
        elif form:
            info.stub_words = info.stub_brief = "empty body" if form == "empty" else 'throws "not implemented"'
            if form == "empty" and name.lower().replace("_", "") in ("noop", "donothing"):
                info.exempt_reason = "intentional no-op"
            if class_name:
                info.stub_context = "method"
            elif (func.type != "FunctionDeclaration" or self.source[start:end].strip()) and form == "empty":
                info.plausible_stub = "it may be an intentional no-op"
        if derived and owner.kind == "constructor":
            info.unprobeable = "derived-constructor"
        info.crash_marker = f"doneness-placebo-{line}-{start}"
        info.mutant_words = {"A": "return void 0" if kind == "value" else "return", "C": "throw"}
        for waiver in self.module.waivers:
            if waiver.covers(line) or line < waiver.line <= self.line(body.start):
                info.waivers.update(dict.fromkeys(waiver.rules, waiver.reason))
        self.module.functions.append(info)

    def skipped(self, owner: Node, reason: str, name: str = "") -> None:
        self.module.skipped_functions.append(
            SkippedFunction(name or "<anonymous>", self.line(owner.start), self.line(owner.end), reason)
        )

    def visit(self, tree: Node, parents: tuple[str, ...] = (), skip: int | None = None) -> None:
        if tree.type == "ExportDefaultDeclaration":
            func = _unwrapped(tree.get("declaration"))
            if func and func.type in _FUNCTIONS:
                self.add(tree, func, _name(func.get("id")) or "default")
                return
        if tree.type == "CallExpression":
            name = _name(tree.get("callee"))
            base = name.split(".")[0]
            args = tree.many("arguments")
            if (
                base in ("describe", "xdescribe", "it", "xit", "test", "xtest")
                and len(args) >= 2
                and args[0].type == "Literal"
                and args[0].value
                and args[-1].type in _FUNCTIONS
            ):
                title, callback = args[0], args[-1]
                if base.startswith("x") or name.endswith((".skip", ".todo")):
                    skip = self.line(tree.start)
                if base.endswith("describe"):
                    if body := callback.get("body"):
                        self.visit(body, (*parents, title.value), skip)
                else:
                    self.add(tree, callback, " > ".join((*parents, title.value)), test=True, skip=skip)
                return
        if tree.type in _FUNCTIONS:
            if tree.type == "FunctionDeclaration" and (identifier := tree.get("id")):
                self.add(tree, tree, identifier.value)
            else:
                self.skipped(tree, "unbound-function", _name(tree.get("id")))
            return
        if tree.type in ("ClassDeclaration", "ClassExpression"):
            owner = _name(tree.get("id"))
            if superclass := tree.get("superClass"):
                self.visit(superclass, parents, skip)
            if group := tree.get("body"):
                for method in group.many("body"):
                    func = _unwrapped(method.get("value"))
                    key = _name(method.get("key"))
                    if not func or func.type not in _FUNCTIONS:
                        self.visit(method, parents, skip)
                    elif method.flags & 2 or not key:
                        self.skipped(method, "computed-key")
                    elif not owner:
                        self.skipped(method, "anonymous-class", key)
                    else:
                        self.add(method, func, key, class_name=owner, derived=superclass is not None)
            return
        if tree.type == "Property" and (func := _unwrapped(tree.get("value"))) and func.type in _FUNCTIONS:
            if tree.flags & 2:
                self.skipped(tree, "computed-key")
            else:
                self.skipped(tree, "object-method", _name(tree.get("key")))
            return
        if tree.type in ("VariableDeclarator", "AssignmentExpression"):
            name = _name(tree.get("id") or tree.get("left"))
            func = _unwrapped(tree.get("init") or tree.get("right"))
            if name and func and func.type in _FUNCTIONS:
                self.add(tree, func, name)
                return
        for _, child in tree.children:
            self.visit(child, parents, skip)


class JavaScriptSupport(GenericSupport):
    name = "javascript"
    tier = "js"
    extensions: tuple[str, ...] = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx")
    source_extensions = extensions
    features: frozenset[Feature] = frozenset({"functions", "probes", "tests", "lexical_tests"})
    strict_probes = True

    def availability(self, root: Path | None = None) -> Availability:
        return node.availability(root)

    def smells(self, path: str, source: bytes) -> list[Smell]:
        return [
            Smell(rule, i, message)
            for i, line in enumerate(source.decode("utf-8", "replace").split("\n"), 1)
            for rule, pattern, message in (
                ("T002", _CONSTANT_JS, "the assertion compares a constant"),
                ("T003", _SKIPPED_JS, "the test is skipped"),
            )
            if pattern.search(line)
        ]

    def index(self, path: str, source: bytes) -> ModuleIndex:
        return self.index_many([(path, source)])[0]

    def index_many(self, files: Sequence[tuple[str, bytes]], *, analysis: Analysis | None = None) -> list[ModuleIndex]:
        inputs = [(path.rsplit(".", 1)[-1].lower(), data.removeprefix(b"\xef\xbb\xbf")) for path, data in files]
        parsed = node.parse(inputs, analysis or Analysis(Path.cwd()))
        indexes = []
        for (path, source), (lang, text), result in zip(files, inputs, parsed, strict=True):
            declaration = path.lower().endswith((".d.ts", ".d.mts", ".d.cts"))
            if result.tree:
                try:
                    index = _Index(text, result, lang.endswith("ts"))
                    if not declaration:
                        index.visit(result.tree)
                    module = index.module
                    if source != text:
                        for fn in module.functions:
                            if fn.body_span:
                                a, b = fn.body_span
                                fn.body_span = (a + 3, b + 3)
                except (ValueError, RecursionError):
                    result = node.failure("offsets-shifted")
            if not result.tree:
                module = super().index(path, source)
                module.state = result.state
                module.availability = result.availability
                module.unprobeable = result.availability.reason
            module.digest = util.sha256_bytes(source)
            if declaration:
                module.unprobeable = "declaration-only"
            indexes.append(module)
        return indexes

    def mutants(self, fn: FunctionInfo) -> dict[str, bytes]:
        if not isinstance(fn, _Function) or fn.unprobeable or fn.stub_form:
            return {}
        cast = " as any" if fn.typed else ""
        marker = fn.crash_marker
        sentinel = "{donenessPlacebo: true}" + cast
        crash = f'throw "{marker}";'
        # Keep the expression grammar, including any erased trailing 'as', '!' or 'satisfies'.
        if fn.expression:
            texts = {"A": f"(void 0{cast})", "B": f"({sentinel})", "C": "(()=>{" + crash + "})()"}
        else:
            texts = {"A": ";return;", "C": ";" + crash}
            if fn.kind == "value":
                texts.update(A=f";return void 0{cast};", B=f";return {sentinel};")
            elif fn.kind == "generator":
                texts["B"] = f";yield {sentinel};"
        return {key: value.encode() for key, value in texts.items()}
