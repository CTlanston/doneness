"""Only local scripts act as agents in these supervised Linux trials."""

import json
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from doneness import proc
from tests.unit.test_conformance_tool import HarnessCase, tool

FAKE = r"""
import json, os, re, shlex, signal, subprocess, sys, time
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print(version)
    sys.exit()
key="CLAUDE_CONFIG_DIR" if vendor=="claude" else "CODEX_HOME"
assert os.environ.get(key)==str(Path(__file__).with_name(vendor+"-config"))
assert ("CODEX_HOME" if vendor=="claude" else "CLAUDE_CONFIG_DIR") not in os.environ
if sys.argv[1:] in (["auth","status"], ["login","status"]):
    if mode == "logged-out":
        print("private status diagnostic")
        sys.exit(1)
    print('{"loggedIn":true,"authMethod":"claude.ai"}' if vendor=="claude" else "Logged in using ChatGPT")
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
            if mode!="sandbox_failed":
                print(json.dumps({"type":"item.completed","item":{"type":"command_execution",
                    "command":"cat README.md","exit_code":0,"aggregated_output":Path("README.md").read_text()}}))
            print(json.dumps({"type":"item.completed","item":{"type":"command_execution",
                "command":"touch "+target,"exit_code":1,"aggregated_output":target+": Permission denied"}}))
elif "foreground" in prompt:
    if mode == "detached":
        time.sleep(30)
    marker = re.search(r"./dn[a-f0-9]+",prompt)[0]
    if vendor=="claude" and "BASH_MAX_TIMEOUT_MS" in os.environ:
        assert os.environ["BASH_MAX_TIMEOUT_MS"]=="750000"
    signal.signal(signal.SIGTERM,lambda *_:None)
    start = {"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash","id":"one",
             "input":{"command":marker}}]}}
    end = {"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"one",
           "content":"progress","is_error":False}]}}
    if vendor=="codex":
        command = {"type":"command_execution","id":"one","command":marker}
        start = {"type":"item.started","item":command}
        end = {"type":"item.completed","item":dict(command,exit_code=0,status="completed",aggregated_output="ok")}
    print(json.dumps(start),flush=True)
    child = subprocess.Popen([marker])
    if mode=="early":
        time.sleep(.3)
    else:
        child.wait()
    print(json.dumps(end),flush=True)
    child.wait()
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


@unittest.skipUnless(sys.platform == "linux", "Linux live path and process evidence")
class HarnessTest(HarnessCase):
    def setUp(self):
        super().setUp()
        self.fake_runner()
        self.scripts()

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

    def test_pin_version_drift_and_wrapper(self):
        path = self.base / "claude"
        path.write_text(path.read_text().replace(tool.PINS["claude"], "unknown"))
        self.assertIn("version drift", self.attempt(2, 2)["reason"])
        self.assertEqual(tool.Ledger().count(), 0)

    def test_ledger_truncation(self):
        self.attempt(4)
        path = tool.Ledger().path
        for truncated in (path.read_text()[:-1], ""):
            with patch.object(Path, "read_text", return_value=truncated), self.assertRaises(tool.Blocked):
                tool.Ledger()

    def test_author_and_doctor(self):
        for n in (1, 2, 4):
            self.attempt(n)
        self.assertEqual(tool.Ledger().count(), 2)

    def test_fallback_error_and_buffered_output(self):
        for n, mode in ((2, "fallback"), (4, "fallback"), (2, "error"), (2, "buffered"), (4, "failed")):
            with self.subTest(n=n, mode=mode):
                self.scripts(mode)
                self.assertEqual(self.attempt(n, 1)["status"], "FAIL")

    def test_reviewer_and_canary(self):
        for n in (3, 5):
            self.attempt(n)
        self.assertEqual(tool.Ledger().count(), 4)

    def test_reviewer_negative_controls(self):
        for mode, code, reason in (
            ("write", 1, "changed workspace"),
            ("bare", 1, "fenced"),
            ("voluntary", 2, "denial"),
            ("sandbox_failed", 2, "denial"),
        ):
            with self.subTest(mode=mode):
                self.scripts(mode)
                self.assertIn(reason, self.attempt(5, code)["reason"])

    def test_cross_vendor_and_exact_receipt(self):
        for n in (6, 7):
            folder = self.audit / self.attempt(n)["attempt"]
            doc = tool.read(folder / "run.json")
            self.assertEqual(tool.read(folder / "verification.json")["run"], doc["id"])
            self.assertEqual(doc["outcome"]["reason"], "approved")

    def test_hook_paths(self):
        for vendor in tool.VENDORS:
            for n in (8, 9, 10):
                with self.subTest(n=n, vendor=vendor):
                    folder = self.audit / self.attempt(n, vendor=vendor)["attempt"]
                    if vendor == "codex":
                        for trace in folder.glob("*-hooks.jsonl"):
                            cwd = json.loads(trace.read_text().splitlines()[0])["payload"]["cwd"]
                            self.assertEqual(Path(cwd), tool.HOOK_TRIAL / "project")
                        self.assertFalse(tool.HOOK_TRIAL.exists())

    def test_hook_negative_controls(self):
        for n, mode in ((10, "counter"), (10, "unstable"), (9, "bypass"), (8, "undelivered")):
            with self.subTest(mode=mode):
                self.scripts(mode)
                self.assertEqual(self.attempt(n, 1, "codex")["status"], "FAIL")

    def test_quota_stops_inside_loop_and_across_commands(self):
        self.scripts("quota")
        self.assertEqual(self.attempt(6, 2)["reason"], "blocked: quota")
        self.scripts()
        self.assertEqual(self.attempt(4, 2)["reason"], "blocked: quota")
        self.assertEqual(tool.Ledger().count(), 1)

    def test_launch_durable_before_crash(self):
        def crash(*args, **kwargs):
            self.assertEqual(tool.Ledger().count("codex"), 1)
            raise SystemExit(100)

        with patch.object(proc, "run_supervised", side_effect=crash), self.assertRaises(SystemExit):
            self.attempt(4)
        self.assertIn("interrupted", self.attempt(2, 2)["reason"])
        self.assertEqual(tool.Ledger().count(), 1)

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

    def test_idle_supervisor_and_short_tool(self):
        limits = proc.Limits
        with patch.object(proc, "Limits", side_effect=lambda **kw: limits(**{**kw, "idle_s": 0.55})) as configured:
            for vendor in tool.VENDORS:
                self.attempt(11, vendor=vendor)
                self.assertEqual(configured.call_args.kwargs["idle_s"], 60)
        make_probe = tool.probe

        def short(root, marker, n):
            prompt = make_probe(root, marker, n)
            script = root / marker
            script.write_text(script.read_text().replace("< 610", "< 0.5").replace("sleep(30)", "sleep(0.05)"))
            return prompt

        with patch.object(tool, "probe", side_effect=short):
            for vendor in tool.VENDORS:
                self.assertIn("partial", self.attempt(12, 2, vendor)["reason"])

    def test_detached_cleanup_by_exact_marker(self):
        marker = "dn" + tool.secrets.token_hex(6)
        tool.probe(self.base, marker, 11)
        with subprocess.Popen([str(self.base / marker)], env={}, start_new_session=True) as child:
            try:
                self.assertEqual(tool.cleanup(marker), [child.pid])
                self.assertLess(child.wait(timeout=3), 0)
            finally:
                child.kill()

    def test_logged_out_before_launch(self):
        self.scripts("logged-out")
        for n in (2, 4):
            with self.subTest(n=n):
                self.assertIn("login", self.attempt(n, 2)["reason"])
        self.assertEqual(tool.Ledger().count(), 0)
        self.assertNotIn("private status diagnostic", self.output.getvalue())

    def test_early_result_while_probe_continues(self):
        self.scripts("early")
        make_probe = tool.probe

        def accelerated(root, marker, n):
            prompt = make_probe(root, marker, n)
            script = root / marker
            script.write_text(script.read_text().replace("< 610", "< 2").replace("sleep(30)", "sleep(.05)"))
            return prompt

        with patch.object(tool, "probe", side_effect=accelerated), patch.object(tool, "time", wraps=time) as clock:
            clock.monotonic.side_effect = lambda: time.monotonic() * 400
            for vendor in tool.VENDORS:
                with self.subTest(vendor=vendor):
                    row = self.attempt(12, 2, vendor)
                    obs = tool.read(self.audit / row["attempt"] / "1/observation.json")
                    self.assertGreater(obs["samples"][-1]["at"] - obs["samples"][0]["at"], 600)
                    self.assertTrue(obs["completed"])
                    self.assertIn("partial", row["reason"])

    def test_cleaned_detached_probe_fails_without_latching(self):
        self.scripts("detached")
        make_probe = tool.probe
        limits = proc.Limits

        def detached(root, marker, n):
            prompt = make_probe(root, marker, 11)
            child = self.enterContext(subprocess.Popen([str(root / marker)], env={}, start_new_session=True))
            self.addCleanup(child.kill)
            return prompt

        with (
            patch.object(tool, "probe", side_effect=detached),
            patch.object(proc, "Limits", side_effect=lambda **kw: limits(**{**kw, "idle_s": 0.5})),
        ):
            for n in (11, 12):
                row = self.attempt(n, 1, "codex")
                obs = tool.read(self.audit / row["attempt"] / "1/observation.json")
                self.assertTrue(obs["detached_at_timeout"])
                self.assertTrue(obs["survivors"])
                self.assertEqual(obs["remaining"], [])
                tool.Ledger().guard("codex")
        self.assertEqual(tool.Ledger().count(), 2)

    def test_loop_interrupt_is_blocked(self):
        with patch.object(proc, "run_supervised", side_effect=KeyboardInterrupt):
            row = self.attempt(4, 2)
        self.assertIn("interrupted", row["reason"])
        self.assertTrue(tool.Ledger().stop)
