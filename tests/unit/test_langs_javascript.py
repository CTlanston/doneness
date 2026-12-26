"""Language facts and adversarial source boundaries."""

import unittest
from unittest import mock

from doneness.langs import node
from doneness.langs.base import Availability
from doneness.langs.javascript import JavaScriptSupport
from tests.unit.test_langs_node import require_node

JS = JavaScriptSupport()


class WithoutNode(unittest.TestCase):
    def test_canned_arrow(self):
        text = b"f=x=>x"
        rows = [
            [-1, "", "Program", 0, 6, "", 0, ""],
            [0, "body", "AssignmentExpression", 0, 6, "", 0, ""],
            [1, "left", "Identifier", 0, 1, "f", 0, ""],
            [1, "right", "ArrowFunctionExpression", 2, 6, "", 0, ""],
            [3, "body", "Identifier", 5, 6, "x", 0, ""],
        ]
        parsed = node._decode({"rows": rows, "comments": []}, text.decode(), Availability())
        with mock.patch.object(node, "parse", return_value=[parsed]):
            fn = JS.index("a.js", text).functions[0]
        self.assertEqual((fn.name, fn.body_span, fn.kind), ("f", (5, 6), "value"))
        self.assertEqual(JS.mutants(fn)["A"], b"(void 0)")
        rows[-1][4] = 7
        with self.assertRaises(ValueError):
            node._decode({"rows": rows, "comments": []}, text.decode(), Availability())

    def test_fallback_is_explicit(self):
        with mock.patch.object(node, "executable", return_value=None):
            self.assertEqual(JS.index("a.ts", b"").state, "unavailable")
            self.assertEqual(JS.smells("a.ts", b"expect(true).toBe(true)")[0].rule, "T002")
            self.assertEqual(JS.index("a.tsx", b"<b/>").state, "unsupported")


class LanguageFacts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        require_node()

    def test_default_exports_keep_their_bodies_and_any_declared_name(self):
        cases = [
            ("a.mjs", b"export default function (x) { return x; }", "default", b" return x; "),
            ("b.ts", b"export default (x: number) => x + 1;", "default", b"x + 1"),
            ("c.js", b"export default (x => x);", "default", b"x"),
            ("d.js", b"export default function sum(x) { return x; }", "sum", b" return x; "),
        ]
        indexes = JS.index_many([(path, data) for path, data, _, _ in cases])
        for index, (path, data, name, body) in zip(indexes, cases, strict=True):
            with self.subTest(path=path):
                (fn,) = index.functions
                self.assertEqual(index.skipped_functions, [])
                self.assertEqual((fn.qualname, fn.kind), (name, "value"))
                start, end = fn.body_span
                self.assertEqual(data[start:end], body)
                self.assertEqual(set(JS.mutants(fn)), {"A", "B", "C"})

    def test_all_mutants_parse_at_original_byte_offsets(self):
        data = (
            "\ufeff// 🍋\r\nconst re=/[{}]/; const big=4n;\r\n"
            "export const a=<T>(x:T)=>x as T;\r\n"
            "const b=(x: number)=>({x}) satisfies {x:number};\r\n"
            "const c=(x?: number)=>x!;\r\n"
            "async function read(undefined: string) {\r\n\t'use strict'\r\n return `💡${undefined}}`; }\r\n"
            "const d = function*() {yield 1;};\r\n"
            "class Box { set size(x:number) {this.n=x;} get size(){return this.n;} }"
        ).encode()
        module = JS.index("a.mts", data)
        self.assertEqual(module.state, "ok")
        self.assertEqual([fn.kind for fn in module.functions], ["value"] * 4 + ["generator", "procedure", "value"])
        mutants = []
        for fn in module.functions:
            start, end = fn.body_span
            self.assertNotIn(b"use strict", data[start:end])
            for replacement in JS.mutants(fn).values():
                self.assertNotIn(b"undefined", replacement)
                mutants.append(("a.mts", data[:start] + replacement + data[end:]))
        for index in JS.index_many(mutants):
            self.assertEqual(index.state, "ok", index.availability)
            self.assertEqual(len(index.functions), 7)

    def test_dialects_and_nested_functions(self):
        files = [
            ("a." + ext, b"function outer(){function inner(){return 1} return inner()}")
            for ext in "mjs cjs js mts cts ts".split()
        ]
        for index in JS.index_many(files):
            self.assertEqual([fn.name for fn in index.functions], ["outer"])
        for ext in ("ts", "mts", "cts"):
            self.assertFalse(JS.index("a.d." + ext, b"declare function f():void;").functions)
        ctor = JS.index("a.js", b"class A extends B {constructor(){super()}}").functions[0]
        self.assertFalse(JS.mutants(ctor))

    def test_unsupported_and_empty_are_distinct(self):
        cases = [
            ("x.ts", b"enum Mode {ON}"),
            ("a.ts", b"namespace A { export const n=1 }"),
            ("x.ts", b"@dec class Box {}"),
            ("x.jsx", b"<b/>"),
            ("x.tsx", b"<b/>"),
        ]
        for result in JS.index_many(cases):
            self.assertEqual(result.state, "unsupported")
        self.assertTrue(JS.index("a.js", b"const n=1;").availability.ok)
        self.assertEqual(JS.index("a.js", b"function {").state, "invalid")
