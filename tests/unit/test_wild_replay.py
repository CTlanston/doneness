"""Offline Tier W protocol tests. Only synthetic repositories and receipts are used."""

import csv
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "wild_replay", Path(__file__).resolve().parents[2] / "tools/wild_replay.py"
)
assert spec is not None and spec.loader is not None
wild = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wild)


def document(verdict="NOT_DONE", reason="budget"):
    return {
        "summary": {"verdict": verdict},
        "scope": {"files": ["sample.py"]},
        "findings": [
            {
                "rule": "P003",
                "severity": "gap",
                "message": "unprobed",
                "fingerprint": "abc",
                "evidence": {"functions": [{"reason": reason}]},
            },
            {"rule": "V001", "severity": "block", "message": "unchanged", "fingerprint": "def"},
        ],
    }


class ReplayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        wild.git(self.repo, "init", "-q")
        wild.git(self.repo, "config", "user.name", "Test")
        wild.git(self.repo, "config", "user.email", "test@example.invalid")
        self.base = self.commit("a")
        self.parent = self.commit("b")
        self.tip = self.commit("c")

    def commit(self, value):
        (self.repo / "sample.py").write_text(f"value = '{value}'")
        wild.git(self.repo, "add", ".")
        wild.git(self.repo, "commit", "-qm", "fixture")
        return wild.git(self.repo, "rev-parse", "HEAD")

    def node(self):
        return {
            "mergeCommit": {
                "oid": self.tip,
                "committedDate": wild.CUTOFF,
                "parents": {"nodes": [{"oid": self.parent}]},
            },
            "commits": {"totalCount": 2},
            "number": 1,
            "headRefOid": self.tip,
            "baseRefOid": self.base,
            "mergedAt": "2025-01-01T00:00:00Z",
        }

    def test_classification(self):
        node = self.node()
        pr = wild.classify(self.repo, node)
        self.assertEqual(pr["merge_strategy"], "rebase_ff")
        self.assertTrue(wild.paired(pr))
        self.assertEqual(pr["pr_base_sha"], self.base)
        node.update(headRefOid=self.base, baseRefOid=self.parent)
        self.assertEqual(wild.classify(self.repo, node)["merge_strategy"], "squash")
        node["mergeCommit"]["parents"]["nodes"].append({"oid": self.base})
        self.assertEqual(wild.classify(self.repo, node)["merge_strategy"], "merge_commit")

    def test_sampling(self):
        self.assertFalse(wild.qualifies(["tests/utils.py", "test_a.py"]))
        self.assertFalse(wild.qualifies(["a.py", "tests/data.txt"]))
        paths = [{"path": "src/sample.py"}, {"path": "tests/sample.py"}]
        nodes = [
            dict(self.node(), number=i, files={"nodes": paths, "pageInfo": {"hasNextPage": False}}) for i in range(82)
        ]
        nodes[81]["mergedAt"] = wild.CUTOFF
        nodes[80]["files"]["nodes"] = paths[:1]
        page = {"nodes": nodes, "pageInfo": {"hasNextPage": False}}
        nodes[-1]["updatedAt"] = wild.CUTOFF
        with patch.object(
            wild.subprocess, "check_output", return_value=json.dumps({"data": {"repository": {"pullRequests": page}}})
        ):
            selected = wild.candidates("org/lib")
            self.assertEqual([n["number"] for n in selected], list(reversed(range(80))))
            with self.assertRaises(ValueError):
                wild.candidates("org/flask")

    def test_selection_license_and_diagnostics(self):
        slug = "pytest-dev/pluggy"
        manifest = self.root / "manifest.json"
        config = """
[project]
name = "pluggy"
license = {text = "MIT"}
[build-system]
build-backend = "setuptools.build_meta"
"""

        def sample(green, seconds):
            def run_sample(repo, project, pr, log, result):
                log.write_text("prefix" + "." * 4000 + "suite output")
                result.update(green=green, seconds=seconds)

            return run_sample

        with (
            patch.dict(wild.CANDIDATES, {slug: wild.CANDIDATES[slug]}, clear=True),
            patch.object(wild, "preflight", return_value="3.11"),
            patch.object(wild.subprocess, "check_output", return_value='{"private":false,"archived":false}'),
            patch.object(wild, "candidates", return_value=[self.node()]),
            patch.object(wild, "clone"),
            patch.object(wild, "classify", return_value={"head_or_merge_sha": self.tip}),
            patch.object(wild, "git", return_value=config),
            patch.object(wild, "stage") as stage,
        ):
            for green, seconds in [(False, 1), (True, 60)]:
                stage.side_effect = sample(green, seconds)
                with patch("builtins.print") as output, self.assertRaisesRegex(ValueError, "suite ineligible"):
                    wild.select(manifest)
                tail = output.call_args.args[0]
                self.assertTrue(tail.endswith("suite output"))
                self.assertNotIn("prefix", tail)
            stage.side_effect = sample(True, 1)
            wild.select(manifest)
            self.assertEqual(wild.read(manifest)["projects"][0]["license"], "MIT")

    def test_isolation(self):
        a, b = self.root / "a", self.root / "b"
        wild.checkout(self.repo, a, self.tip)
        (a / "leak").touch()
        wild.checkout(self.repo, b, self.tip)
        self.assertFalse((b / "leak").exists())
        self.assertEqual(wild.git(b, "status", "--porcelain"), "")
        self.assertIn("--unshare-net", wild.isolation())
        self.assertNotIn("--share-net", wild.isolation())
        for online in (True, False):
            args = wild.isolation(online)
            for path in ("/etc/passwd", "/etc/group"):
                i = args.index(path)
                self.assertEqual(args[i - 1 : i + 2], ["--ro-bind", path, path])
            self.assertNotIn("/etc/shadow", args)
        with patch.object(wild.subprocess, "check_output", side_effect=FileNotFoundError):
            with self.assertRaises(SystemExit):
                wild.preflight()

    def test_sandbox_commands(self):
        # Intercept only the sandbox boundary. Git still creates independent real clones.
        pr = wild.classify(self.repo, self.node())
        p = {"module": "sample", "test_command": ["python", "-m", "pytest", "-q"], "requires": ["pytest"]}
        original = wild.subprocess.run
        cache = self.root / ".uv-cache"
        seen = []

        def sandbox(args, **kwargs):
            if args[0] != "bwrap":
                return original(args, **kwargs)
            cmd = args[args.index("--chdir") + 2 :]
            source = Path(args[args.index("/src") - 1])
            self.assertEqual(kwargs["env"]["HOME"], "/tmp/user")
            self.assertNotIn("GH_TOKEN", kwargs["env"])
            if cmd[:3] == ["uv", "pip", "install"]:
                self.assertIn("--share-net", args)
                self.assertIn("--exclude-newer", cmd)
                mount = args.index("/env/cache")
                self.assertEqual(args[mount - 2 : mount], ["--bind", str(cache)])
                self.assertEqual((cache / "wheel").exists(), bool(seen))
                (cache / "wheel").touch()
                (source / "build-output").touch()
            else:
                self.assertIn("--unshare-net", args)
                self.assertNotIn("--share-net", args)
                self.assertNotIn(str(cache), args)
                self.assertNotIn("/env/cache", args)
            data = ""
            code = 0
            if "list" in cmd:
                data = "[]"
            if cmd == p["test_command"]:
                self.assertFalse((source / "build-output").exists())
                (source / "untracked").touch()
                seen.append("baseline")
            if wild.IMPORT in cmd:
                self.assertFalse((source / "untracked").exists())
                data = json.dumps(
                    {"interpreter": "/env/venv/bin/python", "sys_path": ["/src"], "module_file": "/src/sample.py"}
                )
                seen.append("import")
            if "check" in cmd:
                self.assertFalse((source / "untracked").exists())
                self.assertEqual(cmd[-5:], ["check", "--base", self.parent, "--format", "json"])
                doc = document()
                doc["scope"]["base"] = self.parent
                doc["config"] = {"test_cmd": "{user_python} -m pytest -q"}
                data = json.dumps(doc)
                code = 1
                seen.append("probe")
            return wild.subprocess.CompletedProcess(args, code, data)

        with patch.object(wild.subprocess, "run", side_effect=sandbox):
            wild.stage(self.repo, p, pr, self.root / "baseline.log", {}, cache=cache)
            self.assertEqual(seen, ["baseline"])
            result = {}
            wild.stage(self.repo, p, pr, self.root / "primary.log", result, self.parent, cache=cache)
            self.assertEqual(seen, ["baseline", "import", "probe"])
            self.assertEqual(result["receipt"]["summary"]["verdict"], "NOT_DONE")

    def test_project_environments(self):
        original = wild.subprocess.run
        pr = wild.classify(self.repo, self.node())
        project = {"requires": ["pytest"], "test_command": ["python", "-m", "pytest"]}
        calls = []

        def sandbox(args, **kwargs):
            if args[0] != "bwrap":
                return original(args, **kwargs)
            cmd = args[args.index("--chdir") + 2 :]
            calls.append(cmd)
            if runtime:
                i = args.index("/historical")
                expected = (self.root / f"cpython-{runtime}-linux-x86_64-gnu").resolve()
                self.assertEqual(args[i - 2 : i], ["--ro-bind", str(expected)])
            else:
                self.assertNotIn("/historical", args)
            if cmd == project["test_command"]:
                self.assertIn("--unshare-net", args)
                self.assertNotIn("--share-net", args)
            if wild.RESTORE_VERSION in cmd:
                self.assertIn("--unshare-net", args)
                i = args.index("/build")
                self.assertEqual(args[i - 2], "--ro-bind")
                self.assertEqual(Path(args[i - 1]).name, "build")
            data = f"Python {runtime}.1" if runtime else "Python 3.13.5"
            return wild.subprocess.CompletedProcess(
                args, int(cmd == project["test_command"]), data if "-V" in cmd else "[]"
            )

        pins = self.repo / "requirements/tests.txt"
        pins.parent.mkdir()
        for minor in ("3.10", "3.11"):
            (self.root / f"cpython-{minor}-linux-x86_64-gnu").mkdir()
        with patch.object(wild, "UV_PYTHONS", self.root), patch.object(wild.subprocess, "run", side_effect=sandbox):
            for slug, version, py, runtime in (
                ("jd/tenacity", None, None, None),
                ("pytest-dev/pluggy", None, None, None),
                ("pallets/jinja", "6.2.4", "1.10.0", "3.10"),
                ("pallets/jinja", "6.2.5", "1.10.0", "3.10"),
                ("pallets/jinja", "6.2.5", "1.11.0", "3.11"),
                ("pallets/jinja", "7.4.0", "1.11.0", "3.11"),
                ("pallets/jinja", "8.3.3", "1.11.0", None),
            ):
                calls.clear()
                if version:
                    pins.write_text(f"pytest=={version}\npy=={py}\n")
                    pr["head_or_merge_sha"] = self.commit(version)
                result = {}
                wild.stage(self.repo, dict(project, repo=slug), pr, self.root / "test.log", result)
                self.assertFalse(result["green"])
                expected = f"Python {runtime}.1" if runtime else "Python 3.13.5"
                self.assertEqual(result["dependencies"]["python"], expected)
                self.assertIn(f"/historical/bin/python{runtime}" if runtime else "/usr/bin/python3", calls[0])
                install = next(cmd for cmd in calls if "install" in cmd)
                requirements = ["pytest"]
                if version in ("6.2.4", "6.2.5"):
                    requirements.append("setuptools==65.5.1")
                self.assertEqual(result["dependencies"]["test_requirements"], requirements)
                if version:
                    self.assertEqual(
                        install[install.index("-e") + 2 :], [*requirements, "-r", "requirements/tests.txt"]
                    )
                self.assertEqual(install[install.index("-e") + 1], ".[test]" if slug == "jd/tenacity" else ".")
                self.assertIn("-r" if version else "--exclude-newer", install)
                self.assertEqual(any(wild.RESTORE_VERSION in cmd for cmd in calls), slug == "pytest-dev/pluggy")

    def test_import(self):
        info = {"interpreter": "/env/venv/bin/python", "module_file": "/src/src/pkg/__init__.py"}
        wild.verify_import(info)
        for path in ("/env/site-packages/pkg.py", "/src/.venv/site-packages/pkg.py", "/src/../env/pkg.py"):
            with self.assertRaises(ValueError):
                wild.verify_import(dict(info, module_file=path))

    def test_dependencies(self):
        self.assertEqual(wild.dependencies(self.repo, self.tip, "stamp"), {"exclude_newer": "stamp"})
        (self.repo / "uv.lock").touch()
        locked = self.commit("locked")
        self.assertEqual(wild.dependencies(self.repo, locked, "stamp")["lock"], "uv.lock")

    def test_resume(self):
        p = {"python": "3.11", "test_command": ["python"]}
        pr = wild.classify(self.repo, self.node())
        with patch.object(wild, "stage", side_effect=[RuntimeError("build"), None]) as stage:
            first = wild.measure(self.repo, p, pr, self.root, "baseline", None)
            self.assertIn("error", first)
            wild.measure(self.repo, p, pr, self.root, "baseline", None)
            wild.measure(self.repo, p, pr, self.root, "baseline", None)
            self.assertEqual(stage.call_count, 2)

    def test_retry_broken_baselines(self):
        p = {"python": "3.13", "test_command": ["python"]}
        pr = wild.classify(self.repo, self.node())
        args = (self.repo, p, pr, self.root, "baseline", None)
        old = {"pr": pr, "python": "3.13", "command": ["python"], "doneness_sha": wild.FROZEN, "green": False}
        for name in ("baseline", "primary", "repeat", "paired", "retry"):
            wild.write(self.root / f"{name}.json", old)
            (self.root / f"{name}.log").write_text(name)

        outcomes = iter([False, True])

        def remeasure(repo, project, pr, log, result, base, *, cache):
            self.assertFalse(list(self.root.glob("*.json")))
            self.assertFalse(list(self.root.glob("*.log")))
            log.write_text("new baseline")
            result.update(green=next(outcomes))

        with patch.object(wild, "stage", side_effect=remeasure) as stage:
            self.assertEqual(wild.measure(*args), old)
            wild.write(self.root / "retry.json", dict(old, green=True))
            self.assertEqual(wild.measure(*args, retry_broken=True), old)
            wild.write(self.root / "retry.json", old)
            self.assertFalse(wild.measure(*args, retry_broken=True)["green"])
            (first,) = self.root.glob("retry-broken-baselines-*")
            wild.write(self.root / "retry.json", old)
            for _ in range(2):
                self.assertTrue(wild.measure(*args, retry_broken=True)["green"])
            self.assertEqual(stage.call_count, 2)
        (second,) = set(self.root.glob("retry-broken-baselines-*")) - {first}
        self.assertEqual((second / "baseline.log").read_text(), "new baseline")
        self.assertEqual(wild.read(second / "baseline.json"), old)
        for name in ("baseline", "primary", "repeat", "paired", "retry"):
            self.assertEqual(wild.read(first / f"{name}.json"), old)
            self.assertEqual((first / f"{name}.log").read_text(), name)

    def test_compare(self):
        a, b = document(), document()
        b["findings"].reverse()
        self.assertTrue(wild.compare(a, b)["fingerprints"])
        b["scope"] = {}
        b["findings"][0]["fingerprint"] = "x"
        self.assertFalse(wild.compare(a, b)["fingerprints"])
        self.assertFalse(wild.compare(a, b)["scope"])
        self.assertTrue(wild.compare(a, document(reason="cap"))["budget_variance"])

    def test_skip_locations(self):
        doc = document()
        self.assertEqual(wild.changed_test_skips(doc), ("unknown", ""))
        doc["scope"]["files"] = [
            {"path": "tests/test_dev.py", "role": "test", "changed_lines": [[1, 1], [684, 713]]},
            {"path": "src/dev.py", "role": "source", "changed_lines": [[684, 713]]},
        ]
        execution = {"tests": {"skipped": 0}}
        doc["evidence"] = {"exec": execution, "revert": {"skipped": {"src/dev.py": "deleted"}}}
        self.assertEqual(wild.changed_test_skips(doc), ("none_reported", ""))
        execution["tests"]["skipped"] = 6
        execution["output_tail"] = "SKIPPED [1] other/test_dev.py:686: unrelated\nSKIPPED [1] src/dev.py:686: source"
        self.assertEqual(wild.changed_test_skips(doc), ("unattributed", ""))
        nearby = "SKIPPED [1] tests/test_dev.py:672: Needs Rich."
        execution["output_tail"] += "\n" + nearby
        self.assertEqual(wild.changed_test_skips(doc), ("same_file_only", nearby))
        first = "SKIPPED [2] /src/tests/test_dev.py:684: Needs Rich."
        last = "SKIPPED [1] tests/test_dev.py:713: Needs better-exceptions."
        execution["output_tail"] += f"\n{first}\n{last}"
        self.assertEqual(wild.changed_test_skips(doc), ("changed_line", f"{first} | {last}"))

    def test_skip_evidence_and_retries(self):
        pr = wild.classify(self.repo, self.node())
        primary = [dict(pr, pr_number=n, merge_strategy="squash") for n in (3, 2, 1)]
        project = {"repo": "org/lib", "url": "https://example.invalid", "primary": primary}
        skip = "SKIPPED [2] tests/test_dev.py:686: Needs Rich."
        for i, item in enumerate(primary):
            folder = wild.location(self.root, project, item)
            for j in range(i):
                wild.write(folder / f"retry-broken-baselines-{j}/baseline.json", {"green": False})
            wild.write(folder / "baseline.json", {"green": True})
            doc = document(["NOT_DONE", "UNPROVEN", "DONE"][i])
            doc["scope"]["files"] = [{"path": "tests/test_dev.py", "role": "test", "changed_lines": [[684, 713]]}]
            doc["evidence"] = {
                "exec": {
                    "tests": {"runner": "pytest", "passed": 827, "skipped": 32 - i},
                    "output_tail": skip if i == 0 else "",
                },
                "revert": {"tests": {"passed": 820, "skipped": 33}, "reverted": ["src/dev.py"]},
            }
            wild.write(folder / "primary.json", {"receipt": doc})

        report = wild.report([project], self.root)
        self.assertEqual(report["cumulative_green_by_attempt"], [1, 2, 3])
        self.assertEqual(report["objections"], 2)
        self.assertEqual(report["objection_skips"]["by_status"], {"changed_line": 1, "unattributed": 1})
        self.assertIn("Launch Gate 3 remains open", report["status"])
        wild.sheet([project], self.root)
        with self.assertRaises(FileExistsError):
            wild.sheet([project], self.root)
        with (self.root / "labels.csv").open() as stream:
            direct, inferred = csv.DictReader(stream)
        self.assertEqual(direct["changed_test_skip_status"], "changed_line")
        self.assertEqual(direct["skip_details"], skip)
        self.assertEqual(direct["reverted_files"], "src/dev.py")
        self.assertTrue((self.root / direct["receipt_path"]).is_file())
        self.assertEqual((direct["exec_skipped"], direct["revert_skipped"]), ("32", "33"))
        self.assertEqual(inferred["changed_test_skip_status"], "unattributed")
        self.assertEqual(inferred["skip_details"], "")
        self.assertIn("#1 had 827 passed, 30 skipped", inferred["more_skips_same_passes"])
        for row in (direct, inferred):
            self.assertEqual((row["human_label"], row["human_reason"]), ("", ""))

    def test_accounting_and_sheet(self):
        pr = wild.classify(self.repo, self.node())
        projects = [
            {
                "repo": str(i),
                "url": "https://example.invalid",
                "primary": [dict(pr, pr_number=j, merge_strategy="squash" if j else "rebase_ff") for j in range(40)],
            }
            for i in range(5)
        ]
        for p in projects:
            for j, item in enumerate(p["primary"]):
                folder = wild.location(self.root, p, item)
                if j < 36:
                    wild.write(folder / "baseline.json", {"green": True})
                    doc = document("UNPROVEN" if j else "NOT_DONE", "cap" if j else "budget")
                    wild.write(folder / "primary.json", {"receipt": doc, "model_label": "hidden"})
                    if not j:
                        wild.write(folder / "repeat.json", {"receipt": doc})
                        wild.write(folder / "paired.json", {"receipt": document("DONE")})
                elif j == 36:
                    wild.write(folder / "baseline.json", {"error": "build"})
                elif j == 37:
                    wild.write(folder / "baseline.json", {"green": False})
                elif j == 38:
                    wild.write(folder / "baseline.json", {"green": False})
                    wild.write(folder / "retry.json", {"green": True})
        report = wild.report(projects, self.root)
        self.assertTrue(report["health"]["green"])
        self.assertEqual(report["total"], 200)
        self.assertEqual(report["objections"], 180)
        self.assertEqual(report["rules"]["V001"], 180)
        self.assertEqual(report["p003_functions"], {"budget:gap": 5, "cap:gap": 175})
        self.assertEqual(report["repeatability"]["compared"], 5)
        self.assertEqual(report["partial_share"], 5 / 200)
        self.assertEqual(report["paired"][0]["full"], "DONE")
        self.assertNotIn("wrong", json.dumps(report))
        for key in ("infra", "missing", "broken", "flaky"):
            self.assertEqual(report[key], 5)
        wild.sheet(projects, self.root)
        path = self.root / "labels.csv"
        self.assertNotIn("hidden", path.read_text())
        with path.open() as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 180)
        self.assertTrue(all(row["changed_test_skip_status"] == "unknown" for row in rows))
        self.assertTrue(all(not row["more_skips_same_passes"] for row in rows))
        self.assertTrue(all(not row["human_label"] and not row["human_reason"] for row in rows))

        def baseline(i, j, green):
            wild.write(
                wild.location(self.root, projects[i], projects[i]["primary"][j]) / "baseline.json", {"green": green}
            )

        baseline(0, 35, False)
        self.assertFalse(wild.report(projects, self.root)["health"]["green"])
        baseline(0, 34, False)
        baseline(1, 37, True)
        baseline(1, 38, True)
        totals = wild.report(projects, self.root)
        self.assertEqual(totals["green"], 180)
        self.assertFalse(totals["health"]["green"])
