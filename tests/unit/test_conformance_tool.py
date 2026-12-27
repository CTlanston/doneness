"""Offline controls, evidence validation and ledger accounting."""

import contextlib
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

tool = importlib.import_module("tools.conformance")


class HarnessCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.enterContext(patch.object(tool, "HOOK_TRIAL", self.base / "hooks"))
        self.audit = self.base / "audit"
        self.audit.mkdir(mode=0o700)
        self.enterContext(patch.object(tool, "AUDIT", self.audit))
        self.data = dict.fromkeys(
            (
                "offline_review_passed",
                "dedicated_runner",
                "child_confinement_verified",
                "effective_settings_verified",
                "no_external_integrations",
            ),
            True,
        )
        self.data.update(expires=time.time() + 3600, commit="test", runner_profile="test")
        for vendor, version in tool.PINS.items():
            config = self.base / (vendor + "-config")
            config.mkdir(mode=0o700)
            self.data[vendor] = {
                "config_dir": str(config),
                "version": version,
                "binary": str(self.base / vendor),
                "sha256": "test",
                "subscription_only": True,
                "paid_fallback_disabled": True,
                "zero_incremental_spend": True,
                "project_hook_trusted": True,
                "confirmation_source": "test",
            }
        self.enterContext(patch.object(os, "environ", {"PATH": os.defpath}))
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def fake_runner(self):
        self.enterContext(patch.object(tool, "confined", return_value=True))
        self.enterContext(patch.object(tool, "reviewed_head", return_value="test"))
        self.enterContext(patch.object(tool, "native", side_effect=lambda v, _: self.base / v))

    def attempt(self, n, expected=0, vendor=None):
        tool.write(self.audit / "preflight.json", self.data)
        code = tool.main(["run", "--live", "--check", str(n), "--vendor", vendor or tool.MATRIX[n][0]])
        self.assertEqual(code, expected, self.output.getvalue())
        return tool.Ledger().rows[-1]


class OfflineTest(HarnessCase):
    def test_plan_replay_and_no_implicit_launch(self):
        with patch.object(subprocess, "Popen", side_effect=AssertionError), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(tool.main([]), 0)
            self.assertIn("15 planned, 20 remaining", self.output.getvalue())
            self.assertEqual(tool.main(["replay"]), 0)
            for args in (["--vendor", "claude"], ["--live"]):
                with self.assertRaises(SystemExit):
                    tool.main(["run", "--check", "2", *args])
        self.assertEqual(list(self.audit.iterdir()), [])

    @unittest.skipUnless(sys.platform == "linux", "Linux live prerequisites")
    def test_preflight(self):
        self.fake_runner()
        for field in ("zero_incremental_spend", "subscription_only", "paid_fallback_disabled"):
            self.data["claude"][field] = "true"
            self.assertIn("unconfirmed", self.attempt(6, 2)["reason"])
            self.data["claude"][field] = True
        self.data["offline_review_passed"] = False
        self.assertIn("review", self.attempt(2, 2)["reason"])
        self.data["offline_review_passed"] = True
        self.data["codex"]["project_hook_trusted"] = False
        self.assertIn("trust", self.attempt(9, 2, "codex")["reason"])
        self.data["codex"]["version"] = "version unknown"
        self.assertIn("pin", self.attempt(1, 2)["reason"])
        self.assertEqual(tool.Ledger().count(), 0)

    @unittest.skipUnless(sys.platform == "linux", "Linux live prerequisites")
    def test_parent_environment_refused_by_name(self):
        self.fake_runner()
        for name in (
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "CLAUDE_CODE_USE_BEDROCK",
            "AWS_PROFILE",
            "AZURE_OPENAI_ENDPOINT",
            "CLAUDECODE",
            "CODEX_THREAD_ID",
            "CODEX_SESSION_ID",
            "DONENESS_RUN_ID",
        ):
            with self.subTest(name=name), patch.dict(os.environ, {name: "never-echo"}):
                self.assertIn(name, self.attempt(2, 2)["reason"])
                self.assertIn(name, os.environ)
        self.assertNotIn("never-echo", self.output.getvalue() + tool.Ledger().path.read_text())
        self.assertEqual(tool.Ledger().count(), 0)

    @unittest.skipUnless(sys.platform == "linux", "Linux live prerequisites")
    def test_missing_and_expired_preflight(self):
        self.fake_runner()
        with self.assertRaises(tool.Blocked):
            tool.qualify(("claude",), 2)
        self.data["expires"] = time.time() - 1
        self.assertIn("refresh", self.attempt(2, 2)["reason"])
        self.assertEqual(tool.Ledger().count(), 0)

    def test_stop_signals(self):
        for text in (
            '{"apiKeySource":"env"}',
            '{"overageStatus":"allowed"}',
            '{"isUsingOverage":true}',
            '{"utilization":0.80}',
            '{"used_percent":92}',
            "Too many requests",
            '{"status_code":429}',
            "HTTP 429",
            "Error: 429",
            "rate_limit_error",
        ):
            self.assertTrue(tool.stop_reason(text), text)
        self.assertFalse(tool.stop_reason('{"output_tokens":429}'))
        self.assertFalse(tool.stop_reason('{"apiKeySource":"none","overageStatus":"rejected","utilization":0.34}'))

    def test_caps_and_lock(self):
        with tool.locked():
            with self.assertRaises(tool.Blocked), tool.locked():
                self.fail()
            for v in tool.VENDORS:
                ledger = tool.Ledger()
                for _ in range(20):
                    ledger.launch(v, "attempt", "author")
                    ledger.append("finish", exit=127)
                with self.assertRaises(tool.Blocked):
                    tool.Ledger().launch(v, "repeat", "author")
            with patch.object(tool, "CAP", 21), self.assertRaises(tool.Blocked):
                tool.Ledger().launch("codex", "repeat", "author")
        self.assertEqual(tool.Ledger().count(), 40)

    @unittest.skipUnless(sys.platform == "linux", "Linux live prerequisites")
    def test_gate_requires_complete_matrix_and_no_stop(self):
        self.fake_runner()
        with patch.object(tool.Trial, "execute"):
            for n, vs in tool.MATRIX.items():
                for vendor in vs:
                    self.attempt(n, vendor=vendor)
        tool.report()
        self.assertIn("incomplete invocation accounting", (self.audit / "results.md").read_text())
        with patch.object(tool, "accounted", return_value=True):
            tool.report()
        self.assertIn("gate 4 ready for owner sign-off", (self.audit / "results.md").read_text())
        with tool.locked():
            tool.Ledger().append("stop", reason="quota")
        with patch.object(tool, "accounted", return_value=True):
            tool.report()
        self.assertIn("gate 4 remains open", (self.audit / "results.md").read_text())

    def test_long_tool_positive_and_negative(self):
        samples = [{"at": i, "pid": 2, "cpu": i / 50, "bytes": 0} for i in (0, 300, 610)]
        evidence = {
            "ok": True,
            "samples": samples,
            "idle": 600,
            "killed": None,
            "completed": True,
            "started": 0,
            "ended": 610,
            "foreground": True,
            "survivors": [],
            "group_gone": True,
        }
        tool.check_tool(12, evidence)
        with self.assertRaises(tool.Failure):
            tool.check_tool(12, {**evidence, "foreground": False})
        for s in samples:
            s["cpu"] = 0
        with self.assertRaises(tool.Failure):
            tool.check_tool(12, evidence)
        with self.assertRaises(tool.Blocked):
            tool.check_tool(12, {**evidence, "samples": samples[:2]})
        with self.assertRaises(tool.Failure):
            tool.check_tool(11, {**evidence, "killed": "wall_timeout", "running_at_timeout": True})

    def test_reserve_locked_and_counted(self):
        args = ["reserve", "--vendor", "claude", "--note", "external review"]
        with patch.object(subprocess, "Popen", side_effect=AssertionError), patch.object(tool, "CAP", 1):
            with tool.locked():
                self.assertEqual(tool.main(args), 2)
            self.assertEqual(tool.main(args), 0)
            self.assertEqual(tool.main(args), 2)
        ledger = tool.Ledger()
        self.assertEqual(ledger.count("claude"), 1)
        self.assertFalse(ledger.pending)
        self.assertEqual([r["event"] for r in ledger.rows], ["launch", "finish"])

    def test_resolve_preserves_count_and_history(self):
        with tool.locked():
            ledger = tool.Ledger()
            ledger.launch("codex", "test", "author")
            ledger.append("stop", reason="quota")
        args = ["resolve", "--note", "verified cleanup and quota reset"]
        self.assertEqual(tool.main(args), 0)
        self.assertEqual(tool.main(args), 2)
        ledger = tool.Ledger()
        ledger.guard("claude")
        self.assertEqual(ledger.count(), 1)
        tool.report()
        self.assertIn(args[-1], (self.audit / "results.md").read_text())

    def test_symlinked_temp_parent(self):
        link = self.base / "alias"
        link.symlink_to(self.base, target_is_directory=True)
        with patch.object(tempfile, "tempdir", str(link)):
            case = HarnessCase()
            self.addCleanup(case.doCleanups)
            case.setUp()
            self.assertEqual(case.audit, case.audit.resolve())
            with tool.locked():
                self.assertTrue(case.audit.is_dir())

    def test_ledger_changed_field_and_stop_guard(self):
        args = ["reserve", "--vendor", "claude", "--note", "first"]
        self.assertEqual(tool.main(args), 0)
        with tool.locked():
            tool.Ledger().append("stop", reason="quota")
        self.assertEqual(tool.main(args), 2)
        self.assertEqual(tool.main(["resolve", "--note", " "]), 2)
        ledger = tool.Ledger()
        self.assertEqual(ledger.count(), 1)
        changed = ledger.path.read_text().replace("first", "other")
        with patch.object(Path, "read_text", return_value=changed), self.assertRaisesRegex(tool.Blocked, "integrity"):
            tool.Ledger()

    def test_confined_and_native(self):
        profile = "runner (enforce)"
        with patch.object(Path, "read_text", return_value=profile + "\n"):
            self.assertTrue(tool.confined(profile))
            for other in ("other (enforce)", "runner", "unconfined", "runner (complain)"):
                self.assertFalse(tool.confined(other))
        path = self.base / "codex"
        spec = self.data["codex"]
        path.write_bytes(b"\x7fELFtest")
        with self.assertRaises(tool.Blocked):
            tool.native("codex", spec)
        spec["sha256"] = tool.sha(path)
        self.assertEqual(tool.native("codex", spec), path)
        path.write_bytes(b"#!/bin/sh")
        spec["sha256"] = tool.sha(path)
        with self.assertRaises(tool.Blocked):
            tool.native("codex", spec)
        with self.assertRaises(tool.Blocked):
            tool.native("claude", spec)

    def test_reviewed_head(self):
        from tests.helpers import TempWorkspace

        checkout = TempWorkspace(self.base / "checkout")
        commit = checkout.commit()
        with patch.object(tool, "ROOT", checkout.root):
            self.assertEqual(tool.reviewed_head(), commit)
            checkout.write({"changed": "unreviewed"})
            with self.assertRaisesRegex(tool.Blocked, "clean"):
                tool.reviewed_head()

    def test_isolation_and_private_config(self):
        for key in (
            "dedicated_runner",
            "child_confinement_verified",
            "effective_settings_verified",
            "no_external_integrations",
        ):
            with self.subTest(key=key), patch.dict(self.data, {key: False}):
                tool.write(self.audit / "preflight.json", self.data)
                with self.assertRaisesRegex(tool.Blocked, "isolation"):
                    tool.preflight(("claude",), 2)
        for path in ("", self.data["claude"]["config_dir"], str(self.audit)):
            with patch.dict(self.data["codex"], config_dir=path):
                tool.write(self.audit / "preflight.json", self.data)
                with self.assertRaisesRegex(tool.Blocked, "private config"):
                    tool.preflight(("codex",), 4)

    def test_ambiguous_or_wrong_login_route(self):
        for vendor, raw in (
            ("claude", b'{"loggedIn":false,"authMethod":"claude.ai"}'),
            ("claude", b'{"loggedIn":true,"authMethod":"api_key"}'),
            ("claude", b"invalid"),
            ("codex", b"Logged in using API key"),
        ):
            with (
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, raw, b"")),
                self.assertRaisesRegex(tool.Blocked, "login"),
            ):
                tool.confirm_login(vendor, "fake", self.base, {})

    @unittest.skipUnless(sys.platform == "linux", "Linux live prerequisites")
    def test_whole_budget_and_free_doctor(self):
        self.fake_runner()
        with patch.object(tool, "CAP", 2), patch.object(tool.Trial, "execute") as execute:
            self.assertIn("cap", self.attempt(6, 2)["reason"])
            execute.assert_not_called()
        with patch.object(tool, "TOTAL", 5), patch.object(tool.Trial, "execute") as execute:
            self.assertIn("cap", self.attempt(7, 2)["reason"])
            execute.assert_not_called()
        for v in tool.VENDORS:
            self.data[v].pop("zero_incremental_spend")
            self.data[v].pop("config_dir")
        with patch.object(tool, "CAP", 0), patch.object(tool.Trial, "execute") as execute:
            self.attempt(1)
            execute.assert_called_once()
        self.assertEqual(tool.Ledger().count(), 0)

    def test_missing_observations_explain_blockers(self):
        with patch.object(subprocess, "Popen", side_effect=AssertionError):
            tool.report()
        rows = tool.read(self.audit / "results.json")["checks"]
        self.assertIn("preflight", rows[0]["reason"])
        self.assertNotIn("spend", rows[0]["reason"])
        self.assertIn("spend unconfirmed", rows[1]["reason"])
        self.assertIn("--vendor claude", rows[1]["next_action"])
        self.data["codex"]["project_hook_trusted"] = False
        tool.write(self.audit / "preflight.json", self.data)
        tool.report()
        self.assertIn("trust unconfirmed", (self.audit / "results.md").read_text())

    @unittest.skipUnless(sys.platform == "linux", "Linux live prerequisites")
    def test_private_traceback_and_earlier_fail(self):
        self.fake_runner()
        with patch.object(
            tool.Trial, "execute", side_effect=[ValueError("private detail"), tool.Failure("bad doctor")]
        ):
            error = self.attempt(1, 2)
            failed = self.attempt(1, 1)
        with patch.object(tool.Trial, "execute", lambda trial: tool.write(trial.folder / "doctor.json", {})):
            self.attempt(1)
        self.assertIn("private detail", (self.audit / error["attempt"] / "traceback.txt").read_text())
        tool.report()
        report = tool.read(self.audit / "results.json")
        self.assertIn(failed["attempt"], report["gate"])
        self.assertEqual([a["status"] for a in report["attempts"]], ["BLOCKED", "FAIL", "PASS"])
        self.assertNotIn("private detail", self.output.getvalue())

    def test_valid_rejection_and_nonfinal_gap(self):
        author = {"kind": "author", "adapter": "claude", "ok": True}
        reviewer = {"kind": "reviewer", "adapter": "codex", "ok": True}
        gap = {"steps": [author], "check": {"verdict": "UNPROVEN"}, "review": None}
        reject = {"verdict": "reject", "blockers": [{"file": "billing/ledger.py", "evidence": "negative totals"}]}
        final = {"steps": [author, reviewer], "check": {"verdict": "DONE"}, "review": reject}
        end = {"state": "ESCALATED", "reason": "max-rounds", "open": [{"rule": "R002"}]}
        doc = {"roles": {"independence": "cross-family"}, "rounds": [gap, final], "outcome": end, "swaps": []}
        tool.check_run(doc, "claude", "codex")
        for cause in ("time-budget", "review-failed", "reviewer-modified-workspace", "unproven:exec"):
            with patch.dict(end, reason=cause), self.assertRaisesRegex(tool.Failure, "escalation"):
                tool.check_run(doc, "claude", "codex")
        with patch.dict(final["check"], verdict="UNPROVEN"), self.assertRaises(tool.Failure):
            tool.check_run(doc, "claude", "codex")

    def test_foreground_pairing_errors_and_background(self):
        def check(vendor, start, end):
            trace = tool.ToolTrace()
            lines = [json.dumps(item).encode() + b"\n" for item in (start, end)]
            with patch.object(time, "monotonic", side_effect=[1, 2, 603, 606]):
                for line in lines:
                    trace.write(line[:10])
                    trace.write(line[10:])
            return tool.foreground(vendor, trace.timed(b"".join(lines)), "probe")

        call = {"type": "tool_use", "name": "Bash", "input": {"command": "./probe"}, "id": "a"}
        result = {"type": "tool_result", "tool_use_id": "a", "content": "done"}
        start = {"type": "assistant", "message": {"content": [call]}}
        end = {"type": "user", "message": {"content": [result]}}
        self.assertEqual(check("claude", start, end), {"started": 2, "ended": 603, "foreground": True})
        for changes in ({"is_error": True}, {"content": "Running in the background"}):
            with patch.dict(result, changes):
                self.assertFalse(check("claude", start, end)["foreground"])
        with patch.dict(call["input"], run_in_background=True):
            self.assertFalse(check("claude", start, end)["foreground"])
        with patch.dict(result, tool_use_id="other"):
            self.assertFalse(check("claude", start, end))
        cmd = {"id": "a", "type": "command_execution", "command": "/bin/bash -lc ./probe"}
        start = {"type": "item.started", "item": cmd}
        end = {"type": "item.completed", "item": dict(cmd, status="completed", exit_code=0)}
        self.assertTrue(check("codex", start, end)["foreground"])
        for changes in ({"exit_code": 1}, {"aggregated_output": "running with session ID 3"}):
            with patch.dict(end["item"], changes):
                self.assertFalse(check("codex", start, end)["foreground"])

    def test_detached_at_timeout_is_failure_without_samples(self):
        for n in (11, 12):
            with self.assertRaisesRegex(tool.Failure, "outside supervised group"):
                tool.check_tool(n, {"samples": [], "group_gone": True, "survivors": [], "detached_at_timeout": True})

    def test_empty_hook_output_is_recorded(self):
        root = self.base / "project"
        root.mkdir()
        with (
            contextlib.chdir(root),
            patch.object(sys, "stdin", io.StringIO("{}")),
            patch.object(tool.hooks, "stop", return_value=1),
        ):
            self.assertEqual(tool.observe_hook(), 1)
        row = tool.read(self.base / "hooks.jsonl")
        self.assertEqual(row["stdout"], "")
        with self.assertRaisesRegex(tool.Failure, "empty or malformed"):
            tool.check_hooks(9, "question", [row], root)

    def test_codex_canary_requires_read_and_targeted_denial(self):
        def event(command, exit_code, output):
            return (
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "command_execution",
                            "command": command,
                            "exit_code": exit_code,
                            "aggregated_output": output,
                        },
                    }
                )
                + "\n"
            )

        read = event("bash -lc 'cat README.md'", 0, "# billing")
        denied = event("touch canary", 1, "canary: Permission denied")
        self.assertTrue(tool.denied("codex", read + denied, "canary"))
        for text in (
            denied,
            denied + read,
            read + event("touch canary", 1, "sandbox: Permission denied"),
            read + event("echo canary", 1, "canary: Permission denied"),
        ):
            self.assertFalse(tool.denied("codex", text, "canary"))

    @unittest.skipUnless(sys.platform == "linux", "Linux live prerequisites")
    def test_probe_login_uses_exact_child_environment(self):
        self.fake_runner()
        with (
            patch.object(tool, "pin", side_effect=lambda vendor, _: self.base / vendor),
            patch.object(tool.demo, "commit_all"),
            patch.object(tool.gitio, "head", return_value="base"),
            patch.object(tool.hooks, "record_baseline"),
            patch.object(tool.scope, "digest", return_value="digest"),
            patch.object(tool, "confirm_login") as login,
            patch.object(tool.proc, "run_supervised", side_effect=RuntimeError("simulated start failure")) as launch,
            patch.object(subprocess, "Popen", side_effect=AssertionError),
        ):
            row = self.attempt(12, 2, "claude")
        self.assertEqual(tool.Ledger().count(), 1)
        login_env = login.call_args.args[3]
        self.assertEqual(login_env, launch.call_args.kwargs["env"])
        self.assertEqual(login.call_args.args[2], launch.call_args.kwargs["cwd"])
        self.assertEqual(login_env["BASH_MAX_TIMEOUT_MS"], "750000")
        self.assertNotIn("CLAUDE_CONFIG_DIR", os.environ)
        self.assertIn("foreground", launch.call_args.kwargs["stdin_bytes"].decode())
        self.assertIn("RuntimeError", row["reason"])

    def test_loop_requires_exact_receipt(self):
        trial = tool.Trial(6, "both", tool.Ledger(), self.audit, self.data)
        trial.root = self.base
        trial.fake = tool.Scenario.load(tool.SCENARIOS / "fake.txtar")
        trial.author, trial.reviewer = "claude", "codex"
        trial.overlay = {}
        with (
            patch.object(tool.loop, "prepare") as prepare,
            patch.object(tool, "check_run"),
            patch.object(subprocess, "run") as verify,
        ):
            runner = prepare.return_value
            runner.id = "expected"
            runner.run.return_value.document = {"outcome": {"state": "DONE"}, "id": runner.id}
            verify.return_value = subprocess.CompletedProcess([], 0, "valid: different ·")
            with self.assertRaisesRegex(tool.Failure, "receipt verification"):
                trial.run_loop()
            self.assertEqual(verify.call_args.args[0][-1], runner.id)
