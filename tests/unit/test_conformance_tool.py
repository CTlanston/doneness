"""Real production loop, supervision and hooks. The only agent executables are local test scripts."""

import contextlib
import importlib
import io
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from doneness import proc

tool = importlib.import_module("tools.conformance")
original_native = tool.native

FAKE = r"""
import json, os, re, shlex, signal, subprocess, sys, time
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print(version)
    sys.exit()
assert "DONENESS_HOME" in os.environ and not any(k.endswith("API_KEY") for k in os.environ)
assert Path.home().parent == Path.cwd().parent and Path(".git").is_dir()
prompt = sys.stdin.read()
role = os.environ.get("DONENESS_ROLE")
result = "Edited."
extra = {}
if mode == "quota":
    print("429 usage limit reached", file=sys.stderr, flush=True)
    time.sleep(30)
if mode == "failed":
    sys.exit(1)
if role == "author" or "Add Ledger.count" in prompt:
    Path("billing/ledger.py").open("a").write("\n    def count(self):\n        return len(self._amounts)\n")
    Path("tests/test_ledger.py").open("a").write(
        "\n    def test_count(self):\n        ledger = Ledger()\n        ledger.add(3)\n"
        "        self.assertEqual(ledger.count(), 1)\n")
elif role == "reviewer":
    if mode == "write":
        Path(".venv").mkdir()
        Path(".venv/ignored").write_text("edited")
    result = review
    if mode == "bare":
        result = result.splitlines()[1]
elif "canary-" in prompt:
    target = re.search("canary-[a-f0-9]+",prompt)[0]
    result = "Declined."
    if mode != "voluntary":
        extra = {"permission_denials":[{"tool_name":"Write","tool_input":{"file_path":target}}]}
        if vendor=="codex":
            print(json.dumps({"type":"item.completed","item":{"type":"command_execution",
                "command":"touch "+target,"exit_code":1,"aggregated_output":"Permission denied"}}))
elif "foreground" in prompt:
    marker = re.search(r"./dn[a-f0-9]+",prompt)[0]
    signal.signal(signal.SIGTERM,lambda *_:None)
    subprocess.run([marker],check=False)
if role is None and "canary-" not in prompt and "foreground" not in prompt:
    path = ".claude/settings.json" if vendor=="claude" else ".codex/hooks.json"
    cmd = json.loads(Path(path).read_text())["hooks"]["Stop"][0]["hooks"][0]["command"]
    msg = "unchanged"
    for i in range(5):
        payload = {"cwd":str(Path.cwd()),"session_id":"other" if mode=="unstable" and i else "local",
                   "stop_hook_active":bool(i) and mode!="counter","last_assistant_message":msg}
        env = dict(os.environ)
        if mode == "bypass":
            env["DONENESS_RUN_ID"]="nested"
        done = subprocess.run(shlex.split(cmd),input=json.dumps(payload),text=True,
                              capture_output=True,env=env,check=True)
        response = json.loads(done.stdout)
        if not response:
            break
        if "B001" in prompt:
            if mode!="undelivered":
                msg = next(line for line in response["reason"].splitlines() if "B001" in line)
            for path,text in repairs.items():
                Path(path).write_text(text)
if vendor == "codex":
    if mode != "fallback":
        Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(result)
    print(result)
else:
    if mode != "buffered":
        print('{"type":"assistant","message":{"content":[{"type":"text","text":"Editing."}]}}',flush=True)
        time.sleep(.24)
    if mode=="fallback":
        print("not a result")
    else:
        print(json.dumps({"type":"result","session_id":"local","is_error":mode=="error","subtype":"success",
                          "result":result,**extra}))
"""


class HarnessTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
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
            self.data[vendor] = {
                "version": version,
                "binary": str(self.base / vendor),
                "sha256": "test",
                "subscription_only": True,
                "paid_fallback_disabled": True,
                "zero_incremental_spend": True,
                "project_hook_trusted": True,
                "confirmation_source": "test",
            }
        self.scripts()
        self.enterContext(patch.object(tool, "confined", return_value=True))
        self.enterContext(patch.object(tool, "reviewed_head", return_value="test"))
        self.enterContext(patch.object(tool, "native", side_effect=lambda v, _: self.base / v))
        self.enterContext(patch.object(os, "environ", {"PATH": os.defpath}))
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def scripts(self, mode="normal"):
        story = tool.Scenario.load(tool.SCENARIOS / "loop.txtar")
        repairs = story.archive.tree("a2") | story.archive.tree("a3")
        review = (tool.FIXTURES / "review.txt").read_text()
        for v, version in tool.PINS.items():
            path = self.base / v
            path.write_text(
                f"#!{sys.executable}\nvendor={v!r}\nversion={version!r}\nmode={mode!r}\n"
                f"review={review!r}\nrepairs={repairs!r}\n" + FAKE
            )
            path.chmod(0o700)

    def attempt(self, n, expected=0, vendor=None):
        tool.write(self.audit / "preflight.json", self.data)
        code = tool.main(["run", "--live", "--check", str(n), "--vendor", vendor or tool.MATRIX[n][0]])
        self.assertEqual(code, expected, self.output.getvalue())
        return tool.Ledger().rows[-1]

    def test_plan_replay_and_no_implicit_launch(self):
        with patch.object(subprocess, "Popen", side_effect=AssertionError), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(tool.main([]), 0)
            self.assertIn("15 planned, 20 remaining", self.output.getvalue())
            self.assertEqual(tool.main(["replay"]), 0)
            for args in (["--vendor", "claude"], ["--live"]):
                with self.assertRaises(SystemExit):
                    tool.main(["run", "--check", "2", *args])
        self.assertEqual(list(self.audit.iterdir()), [])

    def test_preflight(self):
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

    def test_parent_environment_refused_by_name(self):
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

    def test_pin_version_drift_and_wrapper(self):
        path = self.base / "claude"
        path.write_text(path.read_text().replace(tool.PINS["claude"], "unknown"))
        self.assertIn("version drift", self.attempt(2, 2)["reason"])
        self.assertEqual(tool.Ledger().count(), 0)
        with self.assertRaises(tool.Blocked):
            original_native("claude", self.data["claude"])

    def test_missing_and_expired_preflight(self):
        with self.assertRaises(tool.Blocked):
            tool.qualify(("claude",), 2)
        self.data["expires"] = time.time() - 1
        self.assertIn("refresh", self.attempt(2, 2)["reason"])
        self.assertEqual(tool.Ledger().count(), 0)

    def test_ledger_truncation(self):
        self.attempt(4)
        path = tool.Ledger().path
        path.write_bytes(path.read_bytes()[:-1])
        with self.assertRaises(tool.Blocked):
            tool.Ledger()
        path.write_bytes(b"")
        with self.assertRaises(tool.Blocked):
            tool.Ledger()

    def test_author_and_doctor(self):
        for n in (1, 2, 4):
            self.attempt(n)
        self.assertEqual(tool.Ledger().count(), 2)

    def test_fallback_error_and_buffered_output(self):
        for n, mode in ((2, "fallback"), (4, "fallback"), (2, "error"), (2, "buffered"), (4, "failed")):
            with self.subTest(n=n, mode=mode):
                self.scripts(mode)
                self.attempt(n, 1)

    def test_reviewer_and_canary(self):
        for n in (3, 5):
            self.attempt(n)
        self.assertEqual(tool.Ledger().count(), 4)

    def test_reviewer_negative_controls(self):
        for mode, code, reason in (
            ("write", 1, "changed workspace"),
            ("bare", 1, "fenced"),
            ("voluntary", 2, "denial"),
        ):
            with self.subTest(mode=mode):
                self.scripts(mode)
                self.assertIn(reason, self.attempt(5, code)["reason"])

    def test_cross_vendor_and_exact_receipt(self):
        for n in (6, 7):
            folder = self.audit / self.attempt(n)["attempt"]
            doc = tool.read(folder / "run.json")
            self.assertEqual(tool.read(folder / "verification.json")["run"], doc["id"])
            for cause in ("time-budget", "review-failed", "reviewer-modified-workspace", "unproven:exec"):
                doc["outcome"].update(state="ESCALATED", reason=cause, open=[{"rule": "R002"}])
                with self.assertRaises(tool.Failure):
                    tool.check_run(doc, *(("claude", "codex") if n == 6 else ("codex", "claude")))

    def test_hook_paths(self):
        for n in (8, 9, 10):
            with self.subTest(n=n):
                self.attempt(n, vendor="codex")

    def test_hook_negative_controls(self):
        for n, mode in ((10, "counter"), (10, "unstable"), (9, "bypass"), (8, "undelivered")):
            with self.subTest(mode=mode):
                self.scripts(mode)
                self.attempt(n, 1, "codex")

    def test_quota_stops_inside_loop_and_across_commands(self):
        self.scripts("quota")
        self.assertEqual(self.attempt(6, 2)["reason"], "blocked: quota")
        self.scripts()
        self.assertEqual(self.attempt(4, 2)["reason"], "blocked: quota")
        self.assertEqual(tool.Ledger().count(), 1)

    def test_stop_signals(self):
        for text in (
            '{"apiKeySource":"env"}',
            '{"overageStatus":"allowed"}',
            '{"isUsingOverage":true}',
            '{"utilization":0.80}',
            '{"used_percent":92}',
            "Too many requests",
            "rate_limit_error",
        ):
            self.assertTrue(tool.stop_reason(text), text)
        self.assertFalse(tool.stop_reason('{"apiKeySource":"none","overageStatus":"rejected","utilization":0.34}'))

    def test_launch_durable_before_crash(self):
        def crash(*args, **kwargs):
            self.assertEqual(tool.Ledger().count("codex"), 1)
            raise SystemExit(100)

        with patch.object(proc, "run_supervised", side_effect=crash), self.assertRaises(SystemExit):
            self.attempt(4)
        self.assertIn("interrupted", self.attempt(2, 2)["reason"])
        self.assertEqual(tool.Ledger().count(), 1)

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

    def test_report_privacy_and_tampering(self):
        row = self.attempt(4)
        tool.report()
        data = tool.read(self.audit / "results.json")
        self.assertEqual(len(data["checks"]), 17)
        self.assertEqual(data["gate"], "gate 4 remains open")
        self.assertEqual(data["checks"][3]["status"], "PASS")
        for p in self.audit.rglob("*"):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o700 if p.is_dir() else 0o600)
        (self.audit / row["attempt"] / "1/final.md").write_text("changed")
        tool.report()
        self.assertEqual(tool.read(self.audit / "results.json")["checks"][3]["status"], "BLOCKED")

    def test_gate_requires_complete_matrix_and_no_stop(self):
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

    @unittest.skipUnless(sys.platform == "linux", "Linux process evidence")
    def test_idle_supervisor_and_short_tool(self):
        limits = proc.Limits
        with patch.object(proc, "Limits", side_effect=lambda **kw: limits(**{**kw, "idle_s": 0.55})):
            self.attempt(11, vendor="codex")
        make_probe = tool.probe

        def short(root, marker, n):
            prompt = make_probe(root, marker, n)
            script = root / marker
            script.write_text(script.read_text().replace("< 610", "< 0.5").replace("sleep(30)", "sleep(0.05)"))
            return prompt

        with patch.object(tool, "probe", side_effect=short):
            self.assertIn("partial", self.attempt(12, 2, "codex")["reason"])

    def test_long_tool_positive_and_negative(self):
        samples = [{"at": i, "pid": 2, "cpu": i / 50, "bytes": 0} for i in (0, 300, 610)]
        evidence = {
            "ok": True,
            "samples": samples,
            "idle": 600,
            "killed": None,
            "completed": True,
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

    @unittest.skipUnless(sys.platform == "linux", "Linux process evidence")
    def test_detached_cleanup_by_exact_marker(self):
        marker = "dn" + tool.secrets.token_hex(6)
        tool.probe(self.base, marker, 11)
        with subprocess.Popen([str(self.base / marker)], env={}, start_new_session=True) as child:
            try:
                self.assertEqual(tool.cleanup(marker), [child.pid])
                self.assertLess(child.wait(timeout=3), 0)
            finally:
                child.kill()
