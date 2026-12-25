"""W001 and W002: is the changed module connected to anything?"""

import unittest

from doneness.gates import wiring
from tests.helpers import IsolatedCase

MODULE = "def f():\n    return 1\n"
APP = {"app.py": "import pkg.core\n", "pkg/__init__.py": "", "pkg/core.py": "x = 1\n"}


class WiringTest(IsolatedCase):
    def findings(self, files, new="pkg/new.py", **settings):
        """What the gate says about one new module among ``files``."""
        self.tmp = self.tmp / "next"
        workspace = self.workspace({k: v for k, v in files.items() if k != new})
        workspace.commit()
        workspace.write({new: files.get(new, MODULE)})
        self.result = wiring.run(workspace.context(**settings))
        return [(finding.rule, finding.key) for finding in self.result.findings]

    def test_an_orphan(self):
        self.assertEqual(self.findings(APP), [("W001", "pkg.new")])
        finding = self.result.findings[0]
        self.assertEqual(
            (finding.severity, finding.file, finding.line, finding.symbol), ("gap", "pkg/new.py", None, "")
        )
        self.assertEqual(finding.evidence, {"module": "pkg.new", "importers": [], "roots_checked": 2})

    def test_only_tests_import_it(self):
        test = {"tests/test_new.py": "from pkg.new import f\n"}
        self.assertEqual(self.findings(APP | test), [("W002", "pkg.new")])
        self.assertEqual(self.result.findings[0].evidence["importers"], ["tests/test_new.py"])
        self.assertEqual(self.result.findings[0].severity, "warn")

    def test_tests_reach_it_through_another_orphan(self):
        more = {"pkg/other.py": "from . import new\n", "tests/test_other.py": "import pkg.other\n"}
        self.assertEqual(self.findings(APP | more), [("W002", "pkg.new")])

    def test_imports_that_wire_it(self):
        lines = {
            "import pkg.new": "app.py", "from pkg import new": "app.py", "from pkg.new import f": "app.py",
            "from . import new": "pkg/core.py", "from .new import f": "pkg/__init__.py",
            "import importlib\nimportlib.import_module('pkg.new')": "pkg/core.py",
            "def later():\n    from pkg.new import f\n    return f": "pkg/core.py",
        }  # fmt: skip
        for line, path in lines.items():
            with self.subTest(line=line):
                self.assertEqual(self.findings(APP | {path: f"{APP[path]}{line}\n"}), [])

    def test_a_chain_counts_only_if_it_starts_at_a_root(self):
        chain = {"pkg/a.py": "import pkg.b\n", "pkg/b.py": "import pkg.new\n"}
        self.assertEqual(self.findings(APP | chain), [("W001", "pkg.new")])
        self.assertEqual(self.findings(APP | chain | {"pkg/core.py": "import pkg.a\n"}), [])

    def test_modules_that_are_roots_themselves(self):
        for new in ("pkg/__main__.py", "pkg/sub/__init__.py", "manage.py", "tasks.py"):
            with self.subTest(new=new):
                self.assertEqual(self.findings(APP, new), [])
        script = {"pkg/new.py": 'if __name__ == "__main__":\n    print(1)\n'}
        self.assertEqual(self.findings(APP | script), [])

    def test_mentions_in_project_files(self):
        mentions = {
            "pyproject.toml": '[project.scripts]\ntool = "pkg.new:main"\n',
            "Procfile": "web: gunicorn pkg.new:app\n",
            "settings.yaml": "handler: pkg.new.Handler\n",
            "Dockerfile.dev": 'CMD ["python", "pkg/new.py"]\n',
            "deploy/run.sh": "exec python -m pkg.new\n",
        }
        for path, text in mentions.items():
            with self.subTest(path=path):
                self.assertEqual(self.findings(APP | {path: text}), [])
        self.assertEqual(self.findings(APP | {"pyproject.toml": 'name = "pkg.newer"\n'}), [("W001", "pkg.new")])
        self.assertEqual(self.findings(APP | {"README.md": "Use pkg.new\n"}), [("W001", "pkg.new")])

    def test_configured_entrypoints_and_exemptions(self):
        self.assertEqual(self.findings(APP, entrypoints=["pkg/new.py"]), [])
        self.assertEqual(self.findings(APP, wiring={"exempt": ["pkg/new.py"]}), [])
        self.assertEqual(self.result.skipped, "no-python-modules")
        self.assertEqual(self.findings(APP, wiring={"enabled": False}), [])
        self.assertEqual(self.result.skipped, "disabled")

    def test_the_src_layout(self):
        files = {"src/pkg/__init__.py": "", "src/pkg/cli.py": 'import pkg.new\nif __name__ == "__main__":\n    pass\n'}
        self.assertEqual(self.findings(files, "src/pkg/new.py"), [])
        files["src/pkg/cli.py"] = 'if __name__ == "__main__":\n    pass\n'
        self.assertEqual(self.findings(files, "src/pkg/new.py"), [("W001", "src.pkg.new")])

    def test_a_script_finds_its_neighbours(self):
        files = {"tools_dir/run.py": 'import new\nif __name__ == "__main__":\n    pass\n'}
        self.assertEqual(self.findings(files, "tools_dir/new.py"), [])

    def test_circular_imports(self):
        files = APP | {"pkg/new.py": "import pkg.core\n", "pkg/core.py": "import pkg.new\n"}
        self.assertEqual(self.findings(files), [])
        self.assertEqual(
            self.findings(APP | {"pkg/new.py": "import pkg.a\n", "pkg/a.py": "import pkg.new\n"}), [("W001", "pkg.new")]
        )

    def test_when_the_gate_has_nothing_to_say(self):
        self.assertEqual(self.findings({"lib.py": ""}, "new.py"), [])
        self.assertEqual(self.result.skipped, "no-entrypoints")
        self.assertEqual(self.findings(APP, wiring={"max_files": 2}), [])
        self.assertEqual(self.result.skipped, "too-many-files")
        self.assertEqual(self.findings(APP, "notes.md"), [])
        self.assertEqual(self.result.skipped, "no-python-modules")

    def test_a_module_that_does_not_parse_is_left_alone(self):
        self.assertEqual(self.findings(APP | {"pkg/new.py": "def f(:\n"}), [])


if __name__ == "__main__":
    unittest.main()
