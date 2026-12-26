"""The project holds itself to what it promises: no dependencies, no network, no private data, honest documents."""

import ast
import json
import re
import sys
import tomllib
import unittest
from pathlib import Path

import doneness
from doneness import config, initcmd, rules, scope, verify
from doneness.gates import wiring
from tests.helpers import REPO

SKIPPED = {".git", ".doneness", ".venv", "__pycache__", "build", "dist", ".mypy_cache", ".ruff_cache"}
NETWORK = {"socket", "ssl", "http", "ftplib", "smtplib", "xmlrpc", "imaplib", "poplib", "telnetlib", "socketserver"}
FENCE = re.compile(r"(?ms)^(`{3,})(\w*)\n(.*?)^\1\s*$")


def project_files(*suffixes):
    """The text files of the repository, without what tools leave behind."""
    for path in sorted(REPO.rglob("*")):
        inside = path.relative_to(REPO)
        generated = SKIPPED.intersection(inside.parts) or any(part.endswith(".egg-info") for part in inside.parts)
        if path.is_file() and not generated and (not suffixes or path.suffix in suffixes):
            yield path


def imports(path):
    """Every module that a file imports, as dotted names."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield node.module or ""
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


class CodeTest(unittest.TestCase):
    def package(self, pattern="**/*.py"):
        found = sorted((REPO / "doneness").glob(pattern))
        self.assertTrue(found)
        return found

    def test_only_the_standard_library(self):
        for path in [*self.package(), *(REPO / "tests").rglob("*.py")]:
            allowed = {"doneness", "tests"} if "tests" in path.relative_to(REPO).parts else {"doneness"}
            with self.subTest(path=path.relative_to(REPO)):
                used = {name.partition(".")[0] for name in imports(path)}
                self.assertEqual(used - sys.stdlib_module_names - allowed, set())

    def test_no_network(self):
        for path in self.package():
            with self.subTest(path=path.relative_to(REPO)):
                used = set(imports(path))
                self.assertEqual({name for name in used if name.partition(".")[0] in NETWORK}, set())
                self.assertNotIn("urllib.request", used)

    def test_the_gate_works_without_the_loop(self):
        for path in [*self.package("gates/*.py"), *self.package("verify.py"), *self.package("receipt.py")]:
            with self.subTest(path=path.relative_to(REPO)):
                above = [
                    name for name in imports(path) if re.match(r"doneness\.(adapters|loop|hooks|demo|bench)\b", name)
                ]
                self.assertEqual(above, [])

    def test_language_boundaries(self):
        for path in self.package():
            with self.subTest(path=path.relative_to(REPO)):
                used = set(imports(path))
                if path.parent.name == "langs":
                    above = r"doneness\.(gates|verify|receipt|scope|runners|patch)\b"
                    self.assertFalse([name for name in used if re.match(above, name)])
                else:
                    concrete = r"doneness\.langs\.(python|javascript|generic|node)\b"
                    self.assertFalse([name for name in used if re.match(concrete, name)])
                if path != REPO / "doneness/langs/node.py":
                    self.assertNotRegex(path.read_text(encoding="utf-8"), r"js_helper|parse\.cjs")

    def test_gates_use_capabilities_instead_of_language_and_runner_names(self):
        allowed = {
            "execgate.py": {"{python}", "python"},
            "wiring.py": {"no-python-modules"},
            "syntax.py": {"no-python-files"},
            "stubs.py": {"no-python-functions"},
        }
        words = re.compile(
            r"\b(python|javascript|typescript|[mc]?[jt]sx?|node|npm|jest|vitest|pytest|unittest)\b", re.I
        )
        for path in self.package("gates/*.py"):
            with self.subTest(path=path.relative_to(REPO)):
                self.assertFalse(set(imports(path)) & {"ast", "tokenize", "doneness.scope.PYTHON", "doneness.scope.JS"})
                tree = ast.parse(path.read_text(encoding="utf-8"))
                docs = {
                    ast.get_docstring(n, clean=False)
                    for n in ast.walk(tree)
                    if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                }
                for node in ast.walk(tree):
                    if isinstance(node, ast.Attribute):
                        self.assertNotIn(node.attr, {"private", "PYTHON", "JS"})
                    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                        continue
                    if node.value in docs or node.value in allowed.get(path.name, set()):
                        continue
                    if path.name == "claims.py" and node.value.startswith("py pyi js jsx ts tsx "):
                        continue  # the file extension vocabulary for prose
                    self.assertNotRegex(node.value, words)

    def test_js_helper_is_parse_only(self):
        helpers = sorted(path for path in (REPO / "doneness/langs/js_helper").rglob("*") if path.is_file())
        self.assertEqual([path.name for path in helpers], ["parse.cjs"])
        source = helpers[0].read_text(encoding="utf-8")
        builtin = re.compile(r"""process\.getBuiltinModule\(\s*(['"])([^'"]+)\1\s*\)""")
        self.assertCountEqual(
            [name for _, name in builtin.findall(source)], ["internal/deps/acorn/acorn/dist/acorn", "node:module"]
        )
        # Reject computed module names and alternate loaders as well as executing a parsed program.
        self.assertNotRegex(
            builtin.sub("", source), r"\b(getBuiltinModule|require|import|createRequire|_load|load|runMain)\b"
        )
        self.assertNotRegex(
            source,
            r"\b(eval|Function|AsyncFunction|GeneratorFunction|WebAssembly|_compile|"
            r"vm|Script|runIn\w*Context|compileFunction|child_process|exec(File)?(Sync)?|spawn(Sync)?|"
            r"fork|dlopen|binding|process\.mainModule|worker_threads|"
            r"register|registerHooks|loadEnvFile|Worker|fetch)\b",
        )

    def test_the_syntax_of_the_oldest_supported_python(self):
        for path in project_files(".py"):
            with self.subTest(path=path.relative_to(REPO)):
                ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 11))

    def test_the_gate_has_nothing_to_say_about_its_own_modules(self):
        """Some gates are loaded by name. Unless doneness.toml lists them, only tests seem to import them."""
        everything = verify.Options(selection=scope.Selection(everything=True))
        ctx, _ = verify.prepare(REPO, config.load(REPO), everything, in_git=False)
        self.assertEqual([finding.file for finding in wiring.run(ctx).findings], [])

    def test_planted_fakes_are_not_code_of_the_project(self):
        executable = {".py", ".js", ".cjs", ".mjs", ".jsx", ".ts", ".cts", ".mts", ".tsx"}
        for folder in ("doneness/data", "tests/fixtures"):
            self.assertEqual([p for p in (REPO / folder).rglob("*") if p.suffix.lower() in executable], [])


class PrivacyTest(unittest.TestCase):
    """What must never be in a public repository."""

    ADDRESS = re.compile(r"(?<![\\\w.+-])[\w.+-]+@[\w-]+\.[\w.-]*\w")
    HOME = re.compile(r"/(?:home|Users)/(?!<)[\w.-]+")
    KEY = re.compile(
        r"\b(?:sk-[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|xox[abprs]-[\w-]{10,}|AKIA[0-9A-Z]{16}|AIza[\w-]{30,}"
        r"|pypi-[\w-]{40,})|-----BEGIN [A-Z ]*PRIVATE KEY"
    )
    INVENTED_HOMES = {"/home/someone", "/home/someones", "/home/someone-else"}

    def test_no_addresses_home_directories_or_keys(self):
        for path in project_files():
            text = path.read_text(encoding="utf-8")  # there are no binary files
            with self.subTest(path=path.relative_to(REPO)):
                self.assertEqual([found for found in self.ADDRESS.findall(text) if not self.harmless(found)], [])
                self.assertEqual(set(self.HOME.findall(text)) - self.INVENTED_HOMES, set())
                self.assertIsNone(self.KEY.search(text))

    @staticmethod
    def harmless(address):
        return address.startswith("noreply@") or address.endswith(("@example.invalid", "@example.com"))

    def test_no_files_that_hold_secrets(self):
        names = {path.name for path in project_files()}
        self.assertEqual({name for name in names if name.startswith(".env") or name.endswith((".pem", ".key"))}, set())


class DocumentTest(unittest.TestCase):
    """What the documents say about the code is compared with the code."""

    def text(self, path):
        return (REPO / path).read_text(encoding="utf-8")

    def fences(self, language):
        for path in [*REPO.glob("*.md"), *(REPO / "docs").glob("*.md")]:
            for _, name, body in FENCE.findall(path.read_text(encoding="utf-8")):
                if name == language:
                    yield path.relative_to(REPO), body

    def test_the_rule_catalogue(self):
        self.assertEqual(self.text("docs/rules.md"), rules.as_markdown(), "run tools/gen_docs.py")

    def test_every_rule_that_is_mentioned_exists(self):
        for path in [*REPO.glob("*.md"), *(REPO / "docs").glob("*.md")]:
            mentioned = set(re.findall(r"`([A-Z]\d{3})\b", path.read_text(encoding="utf-8")))
            with self.subTest(path=path.relative_to(REPO)):
                self.assertEqual(mentioned - set(rules.RULES), set())

    def test_the_file_that_init_writes_holds_the_defaults(self):
        written = initcmd.config_text("")
        uncommented = "\n".join(
            re.sub(r"^# (?=\s*[\w\"\]])", "", line) for line in written.splitlines() if "—" not in line
        )
        body = uncommented[uncommented.index("[check]") :]
        self.assertEqual(tomllib.loads(body), config.DEFAULTS)

    def test_the_version(self):
        latest = re.search(r"(?m)^## \[(.+?)\]", self.text("CHANGELOG.md"))
        self.assertEqual(latest.group(1), doneness.__version__)

    def test_the_package_needs_nothing(self):
        project = tomllib.loads(self.text("pyproject.toml"))["project"]
        self.assertEqual((project["dependencies"], project["requires-python"]), ([], ">=3.11"))
        self.assertNotIn("optional-dependencies", project)

    def test_config_examples_are_valid(self):
        examples = list(self.fences("toml"))
        self.assertGreaterEqual(len(examples), 5)
        for path, body in examples:
            with self.subTest(path=path, body=body):
                config.build(tomllib.loads(body))

    def test_json_examples_are_valid(self):
        examples = list(self.fences("json"))
        self.assertGreaterEqual(len(examples), 4)
        for path, body in examples:
            with self.subTest(path=path, body=body):
                json.loads(body)

    def test_the_recipes_for_ci_are_the_same_everywhere(self):
        def steps(text):
            lines = [re.sub(r"\s+#.*", "", line).strip() for line in text.splitlines()]
            return [line for line in lines[lines.index("- uses: actions/checkout@v7") :] if line]

        recipes = {str(path): steps(body) for path, body in self.fences("yaml") if "doneness check" in body}
        self.assertEqual(set(recipes), {"README.md", "docs/hooks.md"})
        for name, found in recipes.items():
            with self.subTest(name):
                self.assertEqual(found, steps(initcmd._WORKFLOW))

    def test_nothing_that_runs_by_itself_accepts_waivers_or_a_new_config(self):
        """``--trust-waivers`` in a recipe would let every change excuse itself."""
        texts = {"init": initcmd._WORKFLOW + initcmd._STOP_HOOK}
        texts |= {str(path.relative_to(REPO)): self.text(path) for path in (REPO / ".github").rglob("*.yml")}
        texts |= {f"{path} ({name})": body for name in ("yaml", "json") for path, body in self.fences(name)}
        self.assertGreaterEqual(len(texts), 8)
        for name, text in texts.items():
            with self.subTest(name):
                self.assertNotIn("--trust", text)

    def test_links_lead_somewhere(self):
        for path in [*REPO.glob("*.md"), *(REPO / "docs").glob("*.md")]:
            prose = FENCE.sub("", path.read_text(encoding="utf-8"))
            for target in re.findall(r"\]\(([^)\s]+)\)", prose):
                if re.match(r"[a-z]+:", target):
                    continue
                name, _, anchor = target.partition("#")
                page = (path.parent / name) if name else path
                with self.subTest(path=path.relative_to(REPO), target=target):
                    self.assertTrue(page.exists())
                    if anchor:
                        self.assertIn(anchor, self.anchors(page))

    @staticmethod
    def anchors(page: Path):
        titles = re.findall(r"(?m)^#{1,6} (.+)$", FENCE.sub("", page.read_text(encoding="utf-8")))
        return {re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-") for title in titles}

    def test_the_readme_keeps_its_tone(self):
        readme = self.text("README.md")
        for word in ("revolutionary", "powerful", "seamless"):
            self.assertNotIn(word, readme.lower())
        for heading in re.findall(r"(?m)^#{1,6} .+$", FENCE.sub("", readme)):
            self.assertTrue(heading.isascii(), heading)


if __name__ == "__main__":
    unittest.main()
