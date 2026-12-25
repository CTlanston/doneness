"""Command lines and output parsing. The binaries here are fakes on a private PATH; no agent is ever called."""

import json
import os
import re
import unittest

from doneness import adapters, config, proc, util
from doneness.adapters.base import AUTHOR, REVIEWER, AgentRequest
from doneness.errors import ConfigError, UsageError
from tests.helpers import IsolatedCase, fake_agent_bin

DANGEROUS = re.compile(r"bypass|dangerously|danger-full-access|yolo|full-auto|skip-permissions", re.IGNORECASE)


class AdapterCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.root = self.workspace(name="it's a project").root  # a space and a quote, as paths may have
        self.step = self.tmp / "steps" / "01-author"
        self.step.mkdir(parents=True)

    def adapter(self, spec, **tables):
        return adapters.resolve(spec, config.build({"adapters": tables} if tables else None))

    def request(self, role=AUTHOR, prompt="Do it."):
        return AgentRequest(role, prompt, self.root, 1, self.step)

    def argv(self, spec, role=AUTHOR, **tables):
        invocation = self.adapter(spec, **tables).build(self.request(role))
        self.assertEqual((invocation.cwd, invocation.stdin), (self.root, b"Do it."))
        return invocation.argv

    def run_step(self, spec, role=AUTHOR, **tables):
        """Run a fake binary the way the loop would."""
        adapter, request = self.adapter(spec, **tables), self.request(role)
        invocation = adapter.build(request)
        result = proc.run_supervised(
            invocation.argv, cwd=invocation.cwd, env={**util.base_env(), **invocation.env_extra},
            stdin_bytes=invocation.stdin, limits=proc.Limits(20, poll_s=0.1), stdout_path=self.step / "stdout.log",
            stderr_path=self.step / "stderr.log",
        )  # fmt: skip
        out, err = result.stdout_tail.decode(), result.stderr_tail.decode()
        return adapter.parse(request, result.exit_code, out, err)


class ResolveTest(AdapterCase):
    def test_specs(self):
        table = (
            ("claude", "claude", "anthropic", ""),
            ("claude:opus", "claude:opus", "anthropic", "opus"),
            ("codex", "codex", "openai", ""),
            ("codex:some:model", "codex:some:model", "openai", "some:model"),
        )
        for spec, name, family, model in table:
            with self.subTest(spec=spec):
                adapter = self.adapter(spec)
                self.assertEqual((adapter.name, adapter.family, adapter.model), (name, family, model))

    def test_a_table_of_the_user(self):
        table = {"type": "shell", "family": "local", "cmd": "my-agent", "model": "small"}
        adapter = self.adapter("mine", mine=table)
        self.assertEqual((type(adapter).__name__, adapter.family, adapter.model), ("ShellAdapter", "local", "small"))
        self.assertEqual(self.adapter("mine:large", mine=table).model, "large")

    def test_a_second_claude_with_other_arguments(self):
        adapter = self.adapter("wide", wide={"type": "claude", "author_args": ["--allowedTools", "Bash"]})
        self.assertIn("--allowedTools", adapter.build(self.request()).argv)
        self.assertEqual(adapter.family, "anthropic")

    def test_unknown(self):
        with self.assertRaisesRegex(UsageError, r"unknown adapter: gemini \(known: claude, codex, mock:<id>\)"):
            self.adapter("gemini")
        with self.assertRaisesRegex(UsageError, "needs --scenario"):
            self.adapter("mock:a")
        with self.assertRaises(ConfigError):
            self.adapter("mine", mine={"type": "shell", "cmd": "x"})  # whose family is it?


class CommandLineTest(AdapterCase):
    def test_claude(self):
        base = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode"]
        self.assertEqual(self.argv("claude"), [*base, "acceptEdits"])
        self.assertEqual(self.argv("claude", REVIEWER), [*base, "plan"])
        self.assertEqual(self.argv("claude:opus"), [*base, "acceptEdits", "--model", "opus"])

    def test_codex(self):
        base = ["codex", "exec", "--color", "never", "--sandbox"]
        rest = ["--cd", str(self.root), "--output-last-message", str(self.step / "final.md")]
        self.assertEqual(self.argv("codex"), [*base, "workspace-write", *rest, "-"])
        self.assertEqual(self.argv("codex", REVIEWER), [*base, "read-only", *rest, "-"])
        self.assertEqual(self.argv("codex:o5"), [*base, "workspace-write", *rest, "--model", "o5", "-"])

    def test_shell(self):
        table = {"type": "shell", "family": "local", "model": "small",
                 "cmd": "agent --in {prompt_file} --dir {workspace} --out {final_file} {role} {round} {model} {other}",
                 "reviewer_cmd": "agent review {role}"}  # fmt: skip
        quoted = str(self.root).replace("'", "'\"'\"'")
        command = (
            f"agent --in {self.step}/prompt.md --dir '{quoted}' --out {self.step}/final.md author 1 small {{other}}"
        )
        self.assertEqual(self.argv("mine", mine=table), ["/bin/sh", "-c", command])
        self.assertEqual(self.argv("mine", REVIEWER, mine=table), ["/bin/sh", "-c", "agent review reviewer"])

    def test_a_shell_command_without_stdin(self):
        table = {"type": "shell", "family": "local", "cmd": "agent", "stdin": False}
        self.assertIsNone(self.adapter("mine", mine=table).build(self.request()).stdin)

    def test_no_default_removes_a_permission_check(self):
        for name, settings in config.DEFAULTS["adapters"].items():
            for role in (AUTHOR, REVIEWER):
                with self.subTest(adapter=name, role=role):
                    self.assertNotRegex(" ".join(self.adapter(name).build(self.request(role)).argv[1:]), DANGEROUS)
            self.assertNotRegex(json.dumps(settings), DANGEROUS)


class ClaudeOutputTest(AdapterCase):
    def parse(self, stdout, exit_code=0):
        result = self.adapter("claude").parse(self.request(), exit_code, stdout, "")
        return result.ok, result.final_message, result.meta

    def test_the_result_line(self):
        event = {"type": "result", "subtype": "success", "is_error": False, "result": " DONE: x \n", "session_id": "s",
                 "num_turns": 3, "total_cost_usd": 0.5, "duration_ms": 9, "usage": {}}  # fmt: skip
        stream = '{"type": "system"}\n{"type": "assistant", "text": "result"}\n' + json.dumps(event) + "\n"
        meta = {"session_id": "s", "num_turns": 3, "total_cost_usd": 0.5, "duration_ms": 9}
        self.assertEqual(self.parse(stream), (True, "DONE: x", meta))
        self.assertEqual(self.parse(stream + "a late line of a hook\n{cut off")[:2], (True, "DONE: x"))
        self.assertEqual(self.parse(stream, 1)[0], False)

    def test_an_api_error_that_calls_itself_a_success(self):
        event = {"type": "result", "subtype": "success", "is_error": True, "result": "API Error: overloaded"}
        self.assertEqual(self.parse(json.dumps(event))[:2], (False, "API Error: overloaded"))

    def test_one_object_over_several_lines(self):
        event = json.dumps({"type": "result", "is_error": False, "result": "DONE: x"}, indent=2)
        self.assertEqual(self.parse(event)[:2], (True, "DONE: x"))

    def test_plain_text(self):
        self.assertEqual(self.parse("DONE: x\n"), (True, "DONE: x", {}))
        self.assertEqual(len(self.parse("y" * 9000)[1]), 4000)
        self.assertEqual(self.parse("oops", 1)[0], False)

    def test_a_result_without_text(self):
        self.assertEqual(self.parse('{"type": "result", "is_error": false}'), (True, "", {}))


class CodexOutputTest(AdapterCase):
    def parse(self, stdout, exit_code=0):
        result = self.adapter("codex").parse(self.request(), exit_code, stdout, "")
        return result.ok, result.final_message

    def test_the_final_file(self):
        (self.step / "final.md").write_text("DONE: x\n", encoding="utf-8")
        self.assertEqual(self.parse("something else"), (True, "DONE: x"))
        self.assertEqual(self.parse("something else", 1), (False, "DONE: x"))

    def test_stdout_if_there_is_no_file(self):
        self.assertEqual(self.parse("DONE: y\n"), (True, "DONE: y"))
        (self.step / "final.md").write_text(" \n", encoding="utf-8")
        self.assertEqual(self.parse("DONE: y\n"), (True, "DONE: y"))

    def test_nothing_at_all_is_a_failure(self):
        self.assertEqual(self.parse(""), (False, ""))


class AvailableTest(AdapterCase):
    def test_a_binary_and_its_version(self):
        fake_agent_bin(self.tmp / "bin", "claude", "echo '2.1.0 (fake)'; echo more\n")
        self.assertEqual(self.adapter("claude").available(), (True, "2.1.0 (fake)"))
        fake_agent_bin(self.tmp / "bin", "codex", "exit 1\n")
        self.assertEqual(self.adapter("codex").available(), (True, "version unknown"))

    def test_a_binary_that_is_not_there(self):
        os.environ["PATH"] = str(self.tmp / "empty")
        for name in ("claude", "codex"):
            self.assertEqual(self.adapter(name).available(), (False, ""))

    def test_shell_commands(self):
        fake_agent_bin(self.tmp / "bin", "my-agent", "")
        table = (("my-agent --x", True), ("no-such-agent-here", False), ("FOO=1 my-agent", True),
                 ("{python} x.py", True), ("'unbalanced", False), ("", False))  # fmt: skip
        for command, expected in table:
            with self.subTest(command=command):
                settings = {"cmd": command, "family": "local", "model": ""}
                self.assertEqual(adapters.ShellAdapter("mine", settings).available()[0], expected)


class EndToEndTest(AdapterCase):
    """Fake binaries that read the prompt from stdin, change a file and answer in the vendor's format."""

    def test_claude(self):
        script = (
            'prompt=$(cat); echo "$prompt" > seen.txt; echo "$*" > args.txt; echo \'{"type":"system"}\'\n'
            'echo \'{"type":"result","is_error":false,"result":"DONE: wrote it","session_id":"s1"}\'\n'
        )
        fake_agent_bin(self.tmp / "bin", "claude", script)
        result = self.run_step("claude:opus")
        self.assertEqual((result.ok, result.final_message, result.meta), (True, "DONE: wrote it", {"session_id": "s1"}))
        self.assertEqual((self.root / "seen.txt").read_text(), "Do it.\n")
        self.assertIn("--model opus", (self.root / "args.txt").read_text())

    def test_codex(self):
        script = (
            'while [ $# -gt 1 ]; do case "$1" in --output-last-message) out=$2;; --cd) dir=$2;; esac; shift; done\n'
            '[ "$1" = - ] || exit 9\ncat > "$dir/seen.txt"; echo thinking >&2; echo "DONE: wrote it" > "$out"\n'
        )
        fake_agent_bin(self.tmp / "bin", "codex", script)
        result = self.run_step("codex")
        self.assertEqual((result.ok, result.final_message), (True, "DONE: wrote it"))
        self.assertEqual((self.root / "seen.txt").read_text(), "Do it.")

    def test_shell(self):
        fake_agent_bin(
            self.tmp / "bin", "my-agent", 'cat "$1" > "$2/seen.txt"; echo "DONE: wrote it" > "$3"; echo noise\n'
        )
        (self.step / "prompt.md").write_text("From the file.")
        table = {
            "type": "shell",
            "family": "local",
            "cmd": "my-agent {prompt_file} {workspace} {final_file}",
            "final": "file",
        }
        result = self.run_step("mine", mine=table)
        self.assertEqual((result.ok, result.final_message), (True, "DONE: wrote it"))
        self.assertEqual((self.root / "seen.txt").read_text(), "From the file.")

    def test_a_shell_agent_that_says_nothing(self):
        result = self.run_step("mine", mine={"type": "shell", "family": "local", "cmd": "true"})
        self.assertEqual((result.ok, result.final_message), (False, ""))


if __name__ == "__main__":
    unittest.main()
