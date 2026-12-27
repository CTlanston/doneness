"""The command line: exit codes, options, and output that a script can rely on."""

import builtins
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

import doneness
from doneness import cli, errors, receipt, rules, slots, util
from doneness.adapters.mock import SCHEMA
from tests.helpers import IsolatedCase, run_cli, run_cli_subprocess, tool_env

CONFIG = (
    '[check]\ntest_cmd = "sh tests/run.sh"\n\n[guard]\nmin_free_mb = 0\npoll_interval_s = 0.05\nkill_grace_s = 0.2\n'
)
SUMMARY = "echo 'Ran 1 test in 0.1s'; echo; echo OK\n"
BASE = {"doneness.toml": CONFIG, "greet.sh": "echo hello\n", "tests/run.sh": SUMMARY}
DONE = {"greet.sh": "echo hi\n", "tests/run.sh": '[ "$(sh greet.sh)" = hi ] || exit 1\n' + SUMMARY}
STUB = {"later.py": "def later(x):\n    raise NotImplementedError\n"}


class CliCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.project = self.workspace(BASE)
        self.project.commit()

    def cli(self, *argv, stdin="", cwd=None):
        self.code, self.out, self.err = run_cli(list(argv), cwd or self.project.root, stdin)
        return self.code

    def scenario(self, author, **settings):
        data = {
            "schema": SCHEMA, "name": "small", "task": "Say hi.", "test_cmd": "sh tests/run.sh",
            "agents": {"a": {"family": "x", "author": author}, "b": {"family": "y"}},
            "defaults": {"author": "mock:a", "reviewer": "mock:b"}, "config": settings,
        }  # fmt: skip
        files = "".join(f"-- one/{path} --\n{text}" for path, text in DONE.items())
        path = self.tmp / "small.txtar"
        path.write_text(f"-- scenario.json --\n{json.dumps(data)}\n{files}")
        return str(path)


class ExitCodeTest(CliCase):
    """Every row of the table in the documentation, reached the way a user would reach it."""

    def test_0_done(self):
        self.project.write(DONE)
        self.assertEqual(self.cli("check"), 0, self.out + self.err)
        self.assertIn("\nDONE · receipt ", self.out)

    def test_1_not_done(self):
        self.project.write(DONE | STUB)
        self.assertEqual(self.cli("check"), 1)
        self.assertIn("NOT DONE · 1 blocking", self.out)

    def test_2_usage(self):
        table = (
            (["check", "--nonsense"], "unrecognized arguments: --nonsense"),
            (["check", "--only", "lint"], "unknown gate: lint"),
            (["check", "missing"], "no such directory"),
            (["check", "greet.sh"], "is a file; to check listed files use --changed greet.sh"),
            (["check", "--claim-file", "missing"], "--claim-file: cannot read missing"),
            (["check", "--base", "no-such-revision"], "no-such-revision"),
            (["check", "--timeout", "-3"], "check.timeout_s"),
            (["--config", "missing.toml", "check"], "missing.toml"),
            (["receipt", "show", "rcpt_20270101T000000Z_00000000"], "no such receipt"),
            (["replay"], "no receipt here yet"),
            (["status"], "there is no run here yet"),
            (["log", "run_x"], "no such run: run_x"),
            (["guard"], "put the command after `--`"),
            (["run"], "no task"),
            (["bench", "--corpus", "missing"], "no such directory: missing"),
            (["bench", "--filter", "Z*"], "no case matches 'Z*'"),
            (["nonsense"], "invalid choice"),
        )
        for argv, message in table:
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv), 2)
                self.assertIn(message, self.err)
                self.assertEqual(self.out, "")

    def test_2_without_a_command(self):
        self.assertEqual(self.cli(), 2)
        self.assertIn("exit codes: 0 done", self.out)

    def test_2_invalid_config(self):
        self.project.write({"doneness.toml": "[check]\nnonsense = 1\n"})
        self.project.commit()
        self.project.write(DONE)
        self.assertEqual(self.cli("check"), 2)
        self.assertRegex(self.err, r"\Adoneness: .*check\.nonsense")

    def test_2_run_outside_git(self):
        self.assertEqual(self.cli("-C", str(self.workspace({}, name="plain").root), "run", "--task", "x"), 2)
        self.assertIn("run needs a git work tree", self.err)

    def test_2_on_a_system_without_fcntl(self):
        original = builtins.__import__

        def without_fcntl(name, *args, **kwargs):
            if name == "fcntl":
                raise ImportError(name)
            return original(name, *args, **kwargs)

        with mock.patch.object(builtins, "__import__", without_fcntl):
            self.assertEqual(self.cli("check"), 2)
            self.assertIn("needs a POSIX system", self.err)
            self.assertEqual(self.cli("rules"), 0)

    def test_3_unproven(self):
        self.assertEqual(self.cli("check", "--no-exec"), 3)
        self.assertEqual(self.cli("check", "--base", "HEAD"), 3)
        self.assertIn("UNPROVEN · no changes in scope", self.out)

    def test_4_escalated(self):
        path = self.scenario([{"say": "DONE: nothing"}], run={"max_rounds": 1})
        self.assertEqual(self.cli("run", "--scenario", path), 4)
        self.assertIn("ESCALATED after 1 round: max-rounds", self.out)

    def test_5_aborted(self):
        path = self.scenario([{"exit": 1}], run={"adapter_retries": 0})
        self.assertEqual(self.cli("run", "--scenario", path), 5)
        self.assertIn("ABORTED after 1 round: adapter-failed", self.out)

    def test_70_internal_error(self):
        with mock.patch.object(receipt, "issue", side_effect=ZeroDivisionError("oh")):
            self.assertEqual(self.cli("check"), 70)
        self.assertIn("Traceback", self.err)
        self.assertIn("This is a bug in doneness, not a verdict on your change.", self.err)

    def test_75_busy(self):
        with slots.workspace_lock(self.project.root):
            self.assertEqual(self.cli("check"), 75)
        self.assertEqual(self.cli("check", "--base", "HEAD"), 3)  # free again

    def test_124_stopped_by_a_guardrail(self):
        self.assertEqual(self.cli("guard", "--timeout", "0.2", "--", "sleep", "20"), 124)
        self.assertRegex(self.err, r"guard · .* · killed: still running after 0\.2 s \(wall timeout\)")

    def test_130_and_143_interrupted(self):
        for error, code in ((KeyboardInterrupt, 130), (errors.Terminated, 143)):
            with self.subTest(code=code), mock.patch.object(receipt, "issue", side_effect=error):
                self.assertEqual(self.cli("check"), code)

    def test_a_hook_never_exits_with_2(self):
        self.assertEqual(self.cli("check", "--hook", "nonsense"), 1)
        self.assertEqual(self.cli("check", "--hook=stop", "--nonsense"), 1)


class OptionTest(CliCase):
    def test_version_and_help(self):
        self.assertEqual((self.cli("--version"), self.out), (0, f"doneness {doneness.__version__}\n"))
        self.assertEqual(self.cli("--help"), 0)
        for command in (
            "demo",
            "check",
            "run",
            "guard",
            "replay",
            "status",
            "log",
            "receipt",
            "rules",
            "init",
            "doctor",
            "bench",
        ):
            with self.subTest(command=command):
                self.assertIn(f"    {command} ", self.out)
                code, text, _ = run_cli([command, "--help"], self.tmp)
                self.assertEqual((code, text.startswith("usage: doneness")), (0, True))

    def test_colours_wanted_by_whoever_runs_the_tests(self):
        """Since Python 3.14 argparse colours its help too, and FORCE_COLOR asks for that even without a terminal."""
        wishes = {"FORCE_COLOR": "1", "PYTHON_COLORS": "1"}
        with mock.patch.dict(os.environ, wishes):
            case = IsolatedCase()
            case.setUp()
            left = wishes.keys() & os.environ.keys()
            code, text, _ = run_cli(["--help"], case.tmp)
            case.doCleanups()
        self.assertEqual((left, code, "\x1b" in text), (set(), 0, False))

    def test_global_options_go_before_or_after_the_command(self):
        root = str(self.project.root)
        for argv in (["-C", root, "check", "--base", "HEAD"], ["check", "--base", "HEAD", "-C", root]):
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv, cwd=self.tmp), 3)
        self.assertEqual(self.cli("-q", "check", "--base", "HEAD"), 3)
        self.assertEqual(self.out.count("\n"), 1)
        self.assertEqual(self.cli("-q", "-v", "check"), 2)

    def test_a_subdirectory_means_its_workspace(self):
        self.project.write(DONE | STUB)
        self.assertEqual(self.cli("check", "tests"), 1)
        self.assertEqual(self.cli("check", cwd=self.project.root / "tests"), 1)
        self.assertIn(f"receipt {self.project.root}/.doneness/receipts/", self.out)

    def test_another_config_file(self):
        (self.tmp / "strict.toml").write_text(CONFIG.replace("[check]", "[check]\nstrict = true"))
        self.project.write(DONE | {"notes.py": "# in a real implementation this would work\nx = 1\n"})
        self.assertEqual(self.cli("check"), 0)
        self.assertEqual(self.cli("check", "--config", str(self.tmp / "strict.toml")), 1)

    def test_flags_beat_the_config(self):
        self.project.write(DONE)
        self.assertEqual(self.cli("check", "--test-cmd", "exit 1"), 1)
        self.cli("check", "--max-probes", "3", "--probe-budget", "7", "--kind", "refactor", "--format", "json")
        self.assertEqual(json.loads(self.out)["change_kind"], {"value": "refactor", "source": "explicit"})

    def test_the_claim(self):
        self.project.write(DONE)
        (self.tmp / "claim.txt").write_text("All 3 tests pass.")
        for argv, stdin, source in (
            (["--claim", "All 3 tests pass."], "", "arg"),
            (["--claim-file", str(self.tmp / "claim.txt")], "", "file"),
            (["--claim-file", "-"], "All 3 tests pass.", "stdin"),
        ):
            with self.subTest(source=source):
                self.assertEqual(self.cli("check", "--format", "json", *argv, stdin=stdin), 0)
                document = json.loads(self.out)
                last = document["findings"][-1]
                self.assertEqual((last["rule"], last["severity"]), ("C002", "warn"))
                self.assertEqual(document["claim"]["source"], source)

    def test_what_a_person_vouches_for(self):
        """Both flags are off unless somebody types them, and neither implies the other."""
        self.project.write(DONE | {"greet.sh": '# doneness: allow[S001] reason="mine"\necho hi\n'})
        self.assertEqual(self.cli("check"), 1)
        self.assertIn("G001", self.out)
        self.assertEqual(self.cli("check", "--trust-config"), 1)
        self.assertEqual(self.cli("check", "--trust-waivers"), 0)
        self.project.write({"doneness.toml": CONFIG + "\n[check.severity]\nG001 = 'off'\n"})
        self.assertEqual(self.cli("check"), 1)
        self.assertEqual(self.cli("check", "--trust-waivers"), 1)
        self.assertIn("G003", self.out)
        self.assertEqual(self.cli("check", "--trust-config"), 0)

    def test_verbose_says_what_goes_on(self):
        self.project.write(DONE)
        self.cli("check", "-v")
        self.assertIn("… running the tests", self.err)

    def test_formats_of_check(self):
        self.project.write(DONE)
        self.cli("check", "--format", "md")
        self.assertTrue(self.out.startswith("# doneness receipt — DONE\n"))
        self.cli("check", "--format", "json")
        self.assertEqual(json.loads(self.out)["summary"]["verdict"], "DONE")


class GuardTest(CliCase):
    def test_the_command_is_taken_literally(self):
        self.assertEqual(self.cli("guard", "--", "sh", "-c", 'echo "$@"; exit 7', "x", "-q", "--", "--help"), 7)
        self.assertEqual(self.out, "-q -- --help\n")
        self.assertRegex(self.err, r"\Adoneness: guard · 0\.\d\ds · peak .* · exit 7\n\Z")

    def test_the_word_guard_elsewhere(self):
        self.assertEqual(self.cli("check", "--claim", "guard", "--no-exec", "--", "."), 3)

    def test_quiet_and_json(self):
        self.cli("guard", "-q", "--", "echo", "hi")
        self.assertEqual((self.out, self.err), ("hi\n", ""))
        self.cli("guard", "--format", "json", "--", "echo", "hi")
        document = json.loads(self.out)
        self.assertEqual(
            (document["schema"], document["exit_code"], document["killed"]), ("doneness.guard/v1", 0, None)
        )
        self.assertEqual(self.err, "hi\n")  # stdout is for the document

    def test_a_command_ended_by_a_signal(self):
        self.assertEqual(self.cli("guard", "--", "sh", "-c", "kill -9 $$"), 137)

    def test_a_command_that_is_not_there(self):
        self.assertEqual(self.cli("guard", "--", "no-such-command-here"), 127)
        self.assertIn("No such file", self.err)

    def test_the_directory(self):
        self.cli("-C", str(self.project.root / "tests"), "guard", "-q", "--", "pwd", cwd=self.tmp)
        self.assertEqual(self.out.strip(), str(self.project.root / "tests"))


class ReceiptCommandTest(CliCase):
    def setUp(self):
        super().setUp()
        self.project.write(DONE | {"tests/run.sh": SUMMARY + "# changed\n"})
        self.assertEqual(self.cli("check", "--format", "json"), 1)
        self.document = json.loads(self.out)
        self.path = self.project.root / util.STATE_DIR / "receipts" / f"{self.document['id']}.json"

    def test_show(self):
        self.assertEqual(self.cli("receipt", "show"), 0)
        self.assertEqual(self.out, self.path.with_suffix(".md").read_text())
        self.cli("receipt", "show", self.document["id"], "--format", "json")
        self.assertEqual(json.loads(self.out), self.document)

    def test_verify(self):
        self.assertEqual(self.cli("receipt", "verify"), 0)
        self.assertEqual(self.out, f"valid: {self.document['id']} · sha256 {self.document['integrity']['digest']}\n")
        self.path.write_text(self.path.read_text().replace('"NOT_DONE"', '"DONE"'))
        self.assertEqual(self.cli("receipt", "verify"), 1)
        self.assertIn(f"{self.document['id']}.json: content does not match its digest", self.out)
        self.path.write_text("{}")
        self.assertEqual(self.cli("receipt", "verify", str(self.path)), 1)
        self.assertEqual(self.cli("receipt", "show", str(self.path)), 2)

    def test_replay(self):
        self.assertEqual(self.cli("replay"), 0)
        self.assertIn("V001", self.out)
        self.assertIn("reproduced: the tests pass without the change.", self.out)
        self.project.write({"greet.sh": "echo again\n"})
        self.assertEqual(self.cli("replay", self.document["id"], "--finding", "1"), 2)
        self.assertIn("greet.sh changed since this receipt was written", self.err)
        self.assertEqual(self.cli("replay", "--finding", "99"), 2)


class OtherCommandTest(CliCase):
    def test_rules(self):
        self.assertEqual(self.cli("rules"), 0)
        self.assertIn("P001", self.out)
        self.cli("rules", "--format", "json")
        self.assertEqual({entry["id"] for entry in json.loads(self.out)}, set(rules.RULES))

    def test_status_of_a_finished_run(self):
        self.assertEqual(
            self.cli("run", "--scenario", self.scenario([{"apply": "one", "say": "DONE: x"}]), "--no-review"), 0
        )
        self.assertRegex(
            self.out,
            r"DONE in 1 round · 0 swaps · 1 agent step · .*\n  run record  \.doneness/runs/run_\w+/RUN\.md\n\Z",
        )
        self.assertEqual(self.cli("status"), 0)
        self.assertIn("state       DONE (gate-only)", self.out)
        self.cli("status", "--format", "json")
        self.assertEqual(json.loads(self.out)["state"], "DONE")
        self.assertEqual(self.cli("receipt", "verify"), 0)
        self.assertIn("valid: run_", self.out)
        self.assertEqual(self.cli("receipt", "show"), 0)
        self.assertTrue(self.out.startswith("# doneness run — DONE\n"))

    def test_the_latest_is_the_run_record_even_if_the_times_are_equal(self):
        self.cli("run", "--scenario", self.scenario([{"apply": "one", "say": "DONE: x"}]), "--no-review")
        state = self.project.root / util.STATE_DIR
        written = [*state.glob("runs/*/receipts/rcpt_*.json"), *state.glob("runs/*/RUN.json")]
        self.assertEqual(len(written), 2)
        for path in written:
            os.utime(path, (1_800_000_000, 1_800_000_000))
        self.assertEqual(self.cli("receipt", "verify"), 0)
        self.assertIn("valid: run_", self.out)

    def test_run_as_json_and_quiet(self):
        path = self.scenario([{"apply": "one", "say": "DONE: x"}])
        self.assertEqual(self.cli("run", "--scenario", path, "--no-review", "--format", "json"), 0)
        self.assertEqual(json.loads(self.out)["schema"], "doneness.run/v1")
        self.assertIn("round 1", self.err)
        self.project.commit()
        self.cli("run", "--scenario", path, "--no-review", "-q")
        self.assertRegex(self.out, r"\AESCALATED after \d rounds?: .*\n\Z")

    def test_the_task_from_a_file(self):
        (self.tmp / "task.md").write_text("Say hi, from a file.")
        path = self.scenario([{"apply": "one", "say": "DONE: x"}])
        self.cli("run", "--scenario", path, "--no-review", "--task-file", str(self.tmp / "task.md"), "--format", "json")
        self.assertEqual(json.loads(self.out)["task"]["excerpt"], "Say hi, from a file.")


class ProcessTest(CliCase):
    """What only shows in a process of its own."""

    def test_a_reader_that_leaves_early(self):
        with subprocess.Popen(
            [sys.executable, "-m", "doneness", "rules", "--format", "md"], cwd=self.tmp, env=tool_env(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as process:  # fmt: skip
            process.stdout.readline()
            process.stdout.close()
            self.assertEqual((process.wait(20), process.stderr.read()), (0, b""))

    def test_a_terminal_without_unicode(self):
        self.project.write(DONE)
        done = run_cli_subprocess(["check"], self.project.root, LC_ALL="C", PYTHONIOENCODING="ascii", PYTHONUTF8="0")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("DONE ? receipt", done.stdout)

    def test_colour_needs_a_terminal(self):
        self.project.write(DONE)
        self.assertNotIn("\x1b", run_cli_subprocess(["check"], self.project.root).stdout)

    def test_colour_on_a_terminal(self):
        self.project.write(DONE)
        for extra, coloured in (({}, True), ({"NO_COLOR": "1"}, False)):
            with self.subTest(extra=extra):
                ours, theirs = os.openpty()
                done = subprocess.run(
                    [sys.executable, "-m", "doneness", "check"],
                    cwd=self.project.root,
                    env=tool_env(**extra),
                    stdin=subprocess.DEVNULL,
                    stdout=theirs,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                # Read while the slave is still open. macOS discards the master buffer if the slave is closed first.
                text = b""
                verdict = re.compile(rb"DONE(?:\x1b\[0m)? [^\r\n]* receipt [^\r\n]+\.md\r?\n")
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    ready, _, _ = select.select([ours], [], [], 0.1)
                    if not ready:
                        if verdict.search(text):
                            break
                        continue
                    try:
                        chunk = os.read(ours, 65536)
                    except OSError:  # how Linux reports that the other end was closed
                        break
                    if not chunk:
                        break
                    text += chunk
                os.close(theirs)
                os.close(ours)
                self.assertRegex(text, verdict)  # no colour means nothing unless the output arrived
                self.assertEqual((done.returncode, b"\x1b[" in text), (0, coloured))

    def test_an_interrupt_from_the_keyboard(self):
        self.project.write(DONE | {"tests/run.sh": "touch started; sleep 30\n"})
        found = self.project.snapshot()
        process = subprocess.Popen(
            [sys.executable, "-m", "doneness", "check"], cwd=self.project.root, env=tool_env(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )  # fmt: skip
        deadline = time.monotonic() + 20
        while not (self.project.root / "started").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        process.send_signal(signal.SIGINT)
        _, err = process.communicate(timeout=20)
        self.assertEqual((process.returncode, err), (130, b"doneness: interrupted\n"))
        self.project.remove("started")
        self.assertEqual(self.project.snapshot(), found)


class EntryPointTest(unittest.TestCase):
    def test_main_returns_and_the_script_exits(self):
        with mock.patch.object(cli, "main", return_value=3), self.assertRaises(SystemExit) as caught:
            cli.entrypoint()
        self.assertEqual(caught.exception.code, 3)


if __name__ == "__main__":
    unittest.main()
