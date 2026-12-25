"""G001 to G003: does the change weaken what judges it?"""

import unittest

from doneness import config, initcmd
from doneness.gates import governance
from tests.helpers import BILLING, IsolatedCase

WAIVER = '# doneness: allow[P001] reason="logging only"'


def reported(result):
    return [(finding.rule, finding.severity, finding.file) for finding in result.findings]


class ProtectedFileTest(IsolatedCase):
    def project(self, before="[check]\nstrict = true\n"):
        workspace = self.workspace({"a.py": "x = 1\n"} | ({"doneness.toml": before} if before else {}))
        workspace.commit()
        return workspace

    def test_the_config_of_the_gate(self):
        for before, after in (
            ("[check]\nstrict = true\n", "[check]\nstrict = false\n"),
            (None, "[check]\nstrict = true\n"),
        ):
            with self.subTest(before=before):
                self.tmp = self.tmp / "next"
                workspace = self.project(before)
                workspace.write({"doneness.toml": after})
                result = governance.run(workspace.context())
                self.assertEqual(reported(result), [("G003", "block", "doneness.toml")])
                self.assertEqual(result.findings[0].evidence, {"path": "doneness.toml", "glob": "doneness.toml"})
                self.assertEqual(result.status, "fail")

    def test_deleting_it_counts_too(self):
        workspace = self.project()
        workspace.remove("doneness.toml")
        self.assertEqual(reported(governance.run(workspace.context())), [("G003", "block", "doneness.toml")])

    def test_configuration_cannot_unprotect_it(self):
        workspace = self.project()
        workspace.write({"doneness.toml": "[check]\nprotected = []\nexclude = ['doneness.toml']\n"})
        ctx = workspace.context(protected=[], exclude=["doneness.toml"])
        self.assertEqual(reported(governance.run(ctx)), [("G003", "block", "doneness.toml")])

    def test_an_edit_that_changes_nothing(self):
        workspace = self.project()
        workspace.write({"doneness.toml": "# We are strict here.\n[check]\nstrict = true\nfail_fast = false\n"})
        result = governance.run(workspace.context())
        self.assertEqual(reported(result), [("G003", "info", "doneness.toml")])
        self.assertIn("but the gate works as before", result.findings[0].message)

    def test_the_file_that_init_writes_changes_nothing(self):
        workspace = self.workspace(dict(BILLING))
        workspace.commit()
        initcmd.run(workspace.root, in_git=True, force=False)
        self.assertEqual(reported(governance.run(workspace.context())), [("G003", "info", "doneness.toml")])

    def test_an_edit_that_breaks_it(self):
        workspace = self.project()
        workspace.write({"doneness.toml": "[check\n"})
        with self.assertRaises(config.ConfigError):
            workspace.context()
        cfg = workspace.root / "doneness.toml"
        cfg.rename(self.tmp / "broken")
        ctx = workspace.context()
        (self.tmp / "broken").rename(cfg)
        self.assertEqual(reported(governance.run(ctx)), [("G003", "block", "doneness.toml")])

    def test_a_person_accepts_it(self):
        workspace = self.project()
        workspace.write({"doneness.toml": "[check]\nstrict = false\n"})
        result = governance.run(workspace.context(trust=True))
        self.assertEqual(reported(result), [("G003", "info", "doneness.toml")])
        self.assertIn("accepted with --trust-config", result.findings[0].message)

    def test_other_protected_files(self):
        workspace = self.project()
        workspace.write({".github/workflows/ci.yml": "on: push\n", "docs/a.md": "x\n"})
        ctx = workspace.context(protected=[".github/**"], trust=True)
        self.assertEqual(reported(governance.run(ctx)), [("G003", "block", ".github/workflows/ci.yml")])

    def test_a_scope_that_is_no_change(self):
        workspace = self.project()
        self.assertEqual(reported(governance.run(workspace.context(everything=True))), [])


class WaiverTest(IsolatedCase):
    LOG = f"{WAIVER}\ndef log(text):\n    print(text)\n"
    PAY = "def pay(sum):\n    print(sum)\n"

    def change(self, before, after, *, remove=(), **options):
        """What the gate says when the files ``before`` turn into ``after``."""
        self.tmp = self.tmp / "next"
        workspace = self.workspace({"README.md": "x\n", **before})
        workspace.commit()
        workspace.write(after)
        workspace.remove(*remove)
        return governance.run(workspace.context(**options))

    def run_on(self, line, *, path="a.py", **options):
        return self.change({path: "x = 1\n"}, {path: f"x = 1\n{line}\n"}, **options)

    def test_no_change_may_excuse_its_own_findings(self):
        result = self.run_on(WAIVER)
        self.assertEqual(reported(result), [("G001", "block", "a.py")])
        finding = result.findings[0]
        self.assertEqual((finding.line, finding.key), (2, "P001"))
        self.assertEqual(finding.message, "the change waives P001: logging only")
        self.assertEqual(finding.evidence, {"rules": ["P001"], "reason": "logging only"})

    def test_a_person_accepts_it(self):
        result = self.run_on(WAIVER, waivers=True)
        self.assertEqual(reported(result), [("G001", "info", "a.py")])
        self.assertEqual(
            result.findings[0].message, "the change waives P001: logging only; accepted with --trust-waivers"
        )
        self.assertEqual(reported(self.run_on(WAIVER, trust=True)), [("G001", "block", "a.py")])

    def test_other_languages(self):
        line = '// doneness: allow[B003] reason="vendor wording"'
        self.assertEqual(reported(self.run_on(line, path="a.ts")), [("G001", "block", "a.ts")])

    def test_a_waiver_without_a_reason(self):
        result = self.run_on("# doneness: allow[P001]")
        self.assertEqual(reported(result), [("G002", "warn", "a.py")])
        self.assertEqual(result.findings[0].line, 2)

    def test_prose_about_waivers(self):
        self.assertEqual(reported(self.run_on(WAIVER, path="notes.md")), [])

    def test_a_waiver_that_was_there_before(self):
        top = '# doneness: allow[W001] reason="a script"\n'
        table = {
            "nothing about it changed": (f"{WAIVER}\nx = 1\n", f"{WAIVER}\nx = 1\ny = 2\n"),
            "its function got another signature": (self.LOG, self.LOG.replace("(text):", "(text, end=''):")),
            "its function moved": (self.LOG + self.PAY, self.PAY + "\n\n" + self.LOG),
            "it went from the line above to the line itself": (
                self.LOG, f"def log(text):  {WAIVER}\n    print(text)\n"),
            "it speaks of the file, and an import was added below": (
                f"{top}def run():\n    pass\n", f"{top}import os\n\n\ndef run():\n    os.sync()\n"),
        }  # fmt: skip
        for what, (before, after) in table.items():
            with self.subTest(what=what):
                self.assertEqual(reported(self.change({"a.py": before}, {"a.py": after})), [])

    def test_a_renamed_file_keeps_its_waivers(self):
        self.assertEqual(reported(self.change({"a.py": self.LOG}, {"b.py": self.LOG}, remove=["a.py"])), [])
        twice = {"b.py": self.LOG, "c.py": self.LOG}
        result = self.change({"a.py": self.LOG}, twice, remove=["a.py"])
        self.assertEqual(reported(result), [("G001", "block", "c.py")])

    def test_an_old_waiver_that_excuses_something_new(self):
        both = WAIVER.replace("[P001]", "[P001,B001]")
        table = {
            "another function stands below it": (self.LOG, f"{WAIVER}\n{self.PAY}\n\ndef log(text):\n    pass\n"),
            "its function was renamed": (self.LOG, self.LOG.replace("log(", "send(")),
            "it was copied": (self.LOG + self.PAY, f"{self.LOG}{WAIVER}\n{self.PAY}"),
            "it covers one more rule": (self.LOG, self.LOG.replace(WAIVER, both)),
            "it gives another reason": (self.LOG, self.LOG.replace("logging only", "it is late")),
        }
        for what, (before, after) in table.items():
            with self.subTest(what=what):
                result = self.change({"a.py": before}, {"a.py": after})
                self.assertEqual(reported(result), [("G001", "block", "a.py")])
        one_more = self.change({"a.py": self.LOG}, {"a.py": self.LOG.replace(WAIVER, both)}).findings[0]
        self.assertEqual((one_more.key, one_more.message), ("B001", "the change waives B001: logging only"))

    def test_a_copy_in_another_file_is_new(self):
        result = self.change({"a.py": self.LOG}, {"b.py": self.LOG})
        self.assertEqual(reported(result), [("G001", "block", "b.py")])

    def test_without_a_base_no_waiver_is_known_to_be_older(self):
        workspace = self.workspace({"a.py": self.LOG})
        with self.subTest("not in git"):
            result = governance.run(workspace.context())
            self.assertEqual(reported(result), [("G001", "gap", "a.py")])
            self.assertEqual(
                result.findings[0].message,
                'the waiver of P001 ("logging only") may be new, because there is no base to compare with; '
                "--trust-waivers accepts it",
            )
        workspace.git("init", "-q", "-b", "main")
        with self.subTest("no commit yet"):
            self.assertEqual(reported(governance.run(workspace.context())), [("G001", "gap", "a.py")])
        workspace.commit()
        with self.subTest("the only commit, as in a shallow clone"):
            self.assertEqual(reported(governance.run(workspace.context())), [("G001", "gap", "a.py")])
        workspace.commit("one more")
        with self.subTest("--all"):
            self.assertEqual(reported(governance.run(workspace.context(everything=True))), [("G001", "gap", "a.py")])
            trusted = governance.run(workspace.context(everything=True, waivers=True))
            self.assertEqual(reported(trusted), [("G001", "info", "a.py")])


if __name__ == "__main__":
    unittest.main()
