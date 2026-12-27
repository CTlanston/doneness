"""Parser protocol, capability failures and isolation from the inspected workspace."""

import os
import unittest
from unittest import mock

from doneness import proc
from doneness.langs import node
from doneness.langs.base import Analysis
from tests.helpers import IsolatedCase


def require_node():
    runtime = node.availability()
    if not runtime.ok:
        if os.environ.get("DONENESS_REQUIRE_NODE") == "1":
            raise AssertionError(runtime.reason)
        raise unittest.SkipTest(runtime.reason)


class RuntimeFailure(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.root = self.workspace().root
        self.binary = self.tmp / "bin" / "node"
        self.binary.parent.mkdir()
        env = mock.patch.dict(os.environ, PATH=str(self.binary.parent))
        env.start()
        self.addCleanup(env.stop)

    def fake(self, script):
        self.binary.write_text("#!/bin/sh\n" + script + "\n")
        self.binary.chmod(0o755)

    def submit(self):
        return node.parse([("js", b"42")], Analysis(self.root))[0]

    def test_missing_old_crashed_or_invalid_helper(self):
        self.assertEqual(self.submit().state, "unavailable")
        for script in (
            "exit 9",
            "exit 1",
            "echo broken",
            "echo '{}'",
            "echo '{\"v\":2}'",
            """echo '{"v":1,"node":"18.1.0","files":[]}'""",
            """echo '{"v":1,"node":"24.1.0","files":[{"id":2}]}'""",
            """echo '{"v":1,"node":"24.1.0","files":[{"id":0,"rows":[]}]}'""",
        ):
            with self.subTest(script=script):
                self.fake(script)
                self.assertFalse(self.submit().availability.ok)

    def test_time_and_output_limits(self):
        self.fake("while true; do :; done")
        with mock.patch.object(node, "WALL_SECONDS", 0.08):
            self.assertEqual(self.submit().state, "failed")
        self.fake("echo 1234567890")
        with mock.patch.object(node, "RESPONSE_LIMIT", 5):
            self.assertEqual(self.submit().availability.reason, "response-limit")
        with mock.patch.object(node, "REQUEST_LIMIT", 5):
            self.assertEqual(self.submit().availability.reason, "request-limit")
        self.assertEqual(node.parse([("ts", b"a" * (node.FILE_LIMIT + 1))], Analysis(self.root))[0].state, "failed")

    def test_workspace_shim_and_symlink_refused(self):
        shim = self.root / "node"
        shim.write_text("#!/bin/sh\nexit 0")
        shim.chmod(0o755)
        self.binary.symlink_to(shim)
        with mock.patch.dict(os.environ, PATH=f".::{self.root}:{self.binary.parent}"):
            self.assertIsNone(node.executable(self.root))


class HostNode(IsolatedCase):
    @classmethod
    def setUpClass(cls):
        require_node()

    def test_only_builtins_and_no_user_code(self):
        p = self.workspace()
        sentinel = self.tmp / "ran"
        script = f"process.getBuiltinModule('fs').writeFileSync('{sentinel.as_posix()}', 'bad');"
        p.write(
            {"node_modules/acorn/index.js": script, "node_modules/typescript/index.js": script, "preload.cjs": script}
        )
        text = script + "import 'missing-module'; throw 42; const n: bigint=3n; const r=/x/;"
        with (
            mock.patch.dict(
                os.environ, NODE_PATH=str(p.root / "node_modules"), NODE_OPTIONS=f"--require={p.root / 'preload.cjs'}"
            ),
            mock.patch.object(proc, "run_supervised", wraps=proc.run_supervised) as run,
        ):
            result = node.parse([("ts", text.encode())], Analysis(p.root))[0]
        self.assertEqual(result.state, "ok")
        args, kwargs = run.call_args
        for flag in (
            "--permission",
            "--no-addons",
            "--expose-internals",
            "--no-global-search-paths",
            "--disallow-code-generation-from-strings",
        ):
            self.assertIn(flag, args[0])
        self.assertEqual(kwargs["env"], {})
        self.assertFalse(kwargs["cwd"].is_relative_to(p.root))
        self.assertFalse(sentinel.exists())

    def test_compact_and_depth_bounded(self):
        files = [("js", b"x++;" * 2500), ("js", b"(" * 250 + b"1" + b")" * 250), ("ts", b"\xff")]
        with mock.patch.object(proc, "run_supervised", wraps=proc.run_supervised) as run:
            results = node.parse(files, Analysis(self.tmp))
        self.assertEqual([r.state for r in results], ["ok", "failed", "failed"])
        self.assertEqual(run.call_count, 1)
