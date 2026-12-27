"""Defaults, validation and precedence."""

import unittest

from doneness import config
from doneness.errors import ConfigError
from tests.helpers import IsolatedCase, run_cli

# Every key of the specification with its default, written out so that a changed default is a visible decision.
SNAPSHOT = {
    "check.test_cmd": "",
    "check.also": [],
    "check.base": "auto",
    "check.kind": "auto",
    "check.timeout_s": 600,
    "check.strict": False,
    "check.fail_fast": False,
    "check.junit_xml": "",
    "check.import_roots": ["", "src"],
    "check.entrypoints": [],
    "check.protected": ["doneness.toml"],
    "check.test_globs": [
        "tests/**", "test/**", "**/test_*.py", "**/*_test.py", "**/conftest.py", "**/*.test.*", "**/*.spec.*",
        "**/__tests__/**", "**/*_test.go", "Tests/**", "**/*Tests.swift",
    ],
    "check.exclude": [
        ".git/**", ".doneness/**", "**/__pycache__/**", "**/*.pyc", ".venv/**", "venv/**", "node_modules/**",
        "dist/**", "build/**", ".tox/**", ".mypy_cache/**", ".pytest_cache/**", ".ruff_cache/**",
        "**/*.egg-info/**", ".coverage", "coverage.xml", "htmlcov/**", "target/**", ".build/**",
        "DerivedData/**", "Pods/**",
    ],
    "check.placebo.enabled": True,
    "check.placebo.max_functions": 20,
    "check.placebo.budget_s": 120,
    "check.placebo.fail_fast": True,
    "check.placebo.require_full": False,
    "check.placebo.test_cmd": "",
    "check.placebo.exclude": [],
    "check.placebo.exclude_names": ["__repr__", "__str__", "__hash__", "__del__"],
    "check.revert.enabled": True,
    "check.wiring.enabled": True,
    "check.wiring.max_files": 5000,
    "check.wiring.exempt": [
        "**/migrations/**", "**/alembic/versions/**", "**/management/commands/**", "docs/**", "examples/**",
        "scripts/**", "bin/**", "tools/**",
    ],
    "run.author": "claude",
    "run.reviewer": "codex",
    "run.review": True,
    "run.allow_same_family": False,
    "run.max_rounds": 6,
    "run.swap_after": 2,
    "run.max_swaps": 1,
    "run.max_minutes": 90,
    "run.adapter_retries": 1,
    "run.diff_max_kb": 200,
    "guard.step_timeout_s": 1800,
    "guard.idle_timeout_s": 600,
    "guard.max_rss_mb": 4096,
    "guard.min_free_mb": 1024,
    "guard.max_output_mb": 64,
    "guard.kill_grace_s": 5,
    "guard.poll_interval_s": 0.5,
    "guard.max_concurrent_runs": 2,
    "guard.slot_wait_s": 600,
    "hook.max_blocks": 3,
    "hook.block_on_unproven": False,
    "hook.max_functions": 8,
    "hook.budget_s": 45,
    "hook.timeout_s": 240,
    "hook.max_commits": 10,
    "adapters.claude.type": "claude",
    "adapters.claude.family": "anthropic",
    "adapters.claude.cmd": "claude",
    "adapters.claude.model": "",
    "adapters.claude.base_args": ["-p", "--output-format", "stream-json", "--verbose"],
    "adapters.claude.author_args": ["--permission-mode", "acceptEdits"],
    "adapters.claude.reviewer_args": ["--permission-mode", "plan"],
    "adapters.codex.type": "codex",
    "adapters.codex.family": "openai",
    "adapters.codex.cmd": "codex",
    "adapters.codex.model": "",
    "adapters.codex.base_args": ["exec", "--color", "never"],
    "adapters.codex.author_args": ["--sandbox", "workspace-write"],
    "adapters.codex.reviewer_args": ["--sandbox", "read-only"],
}  # fmt: skip

LOCAL = {"type": "shell", "family": "local", "cmd": "my-agent {prompt_file}"}


def flatten(table, prefix=""):
    found = {}
    for key, value in table.items():
        if isinstance(value, dict):
            found |= flatten(value, f"{prefix}{key}.")
        else:
            found[prefix + key] = value
    return found


class DefaultsTest(unittest.TestCase):
    def test_every_default(self):
        self.assertEqual(flatten(config.DEFAULTS), SNAPSHOT)

    def test_no_severity_is_overridden(self):
        self.assertEqual(config.DEFAULTS["check"]["severity"], {})

    def test_attribute_access(self):
        cfg = config.build()
        self.assertEqual(cfg.check.placebo.max_functions, 20)
        self.assertEqual(cfg.source, "defaults")
        with self.assertRaises(AttributeError):
            cfg.check.no_such_key  # noqa: B018

    def test_building_does_not_change_the_defaults(self):
        config.build({"check": {"also": ["make lint"], "severity": {"T001": "off"}}})
        self.assertEqual(flatten(config.DEFAULTS), SNAPSHOT)


class ValidationTest(unittest.TestCase):
    REJECTED: tuple[tuple[dict[str, object], str], ...] = (
        ({"chekc": {}}, "unknown table: chekc"),
        ({"strict": True}, "unknown key: strict"),
        ({"check": {"test_comand": "x"}}, "unknown key: check.test_comand"),
        ({"check": {"placebo": {"budget": 1}}}, "unknown key: check.placebo.budget"),
        ({"check": {"placebo": 3}}, "check.placebo must be a table"),
        ({"check": {"strict": "yes"}}, "check.strict must be true or false, not 'yes'"),
        ({"check": {"test_cmd": ["pytest"]}}, "check.test_cmd must be a string"),
        ({"check": {"also": "make lint"}}, "check.also must be a list of strings"),
        ({"check": {"also": [1]}}, "check.also must be a list of strings"),
        ({"check": {"kind": "fix"}}, "check.kind must be one of auto, behavior, refactor"),
        ({"check": {"timeout_s": 0}}, "check.timeout_s must be greater than 0"),
        ({"check": {"timeout_s": True}}, "check.timeout_s must be a number"),
        ({"check": {"placebo": {"max_functions": 2.5}}}, "check.placebo.max_functions must be a whole number"),
        ({"run": {"max_rounds": 0}}, "run.max_rounds must be at least 1"),
        ({"run": {"max_swaps": -1}}, "run.max_swaps must not be negative"),
        ({"check": {"severity": {"Z999": "off"}}}, "unknown rule: check.severity.Z999"),
        ({"check": {"severity": {"T001": "error"}}}, "check.severity.T001 must be one of"),
        ({"check": {"severity": "off"}}, "check.severity must be a table"),
        ({"adapters": {"mock": LOCAL}}, "adapters.mock is not a usable adapter name"),
        ({"adapters": {"a b": LOCAL}}, "adapters.a b is not a usable adapter name"),
        ({"adapters": {"x": {"cmd": "agent"}}}, "adapters.x.type must be claude, codex or shell"),
        ({"adapters": {"x": {"type": "shell", "cmd": "agent"}}}, "adapters.x.family is required"),
        ({"adapters": {"x": {"type": "shell", "family": "f"}}}, "adapters.x.cmd is required"),
        ({"adapters": {"x": {**LOCAL, "final": "stderr"}}}, "adapters.x.final must be stdout or file"),
        ({"adapters": {"x": {**LOCAL, "args": []}}}, "unknown key: adapters.x.args"),
        ({"adapters": {"claude": {"base_args": "-p"}}}, "adapters.claude.base_args must be a list of strings"),
    )

    def test_rejected(self):
        for data, message in self.REJECTED:
            with self.subTest(message=message), self.assertRaises(ConfigError) as caught:
                config.build(data)
            self.assertIn(message, str(caught.exception))
            self.assertEqual(caught.exception.exit_code, 2)

    def test_severity_words(self):
        for word in ("block", "gap", "warn", "info", "off"):
            with self.subTest(word=word):
                self.assertEqual(config.build({"check": {"severity": {"T001": word}}}).check.severity, {"T001": word})

    def test_fractions_are_fine_for_time(self):
        cfg = config.build({"guard": {"poll_interval_s": 0.1}, "run": {"max_minutes": 0.5}})
        self.assertEqual((cfg.guard.poll_interval_s, cfg.run.max_minutes), (0.1, 0.5))

    def test_shell_adapter(self):
        cfg = config.build({"adapters": {"local": LOCAL}})
        self.assertEqual(
            cfg.adapters.local, {**LOCAL, "reviewer_cmd": "", "model": "", "stdin": True, "final": "stdout"}
        )

    def test_a_second_claude_adapter_starts_from_the_defaults(self):
        cfg = config.build({"adapters": {"claude-fast": {"type": "claude", "model": "small"}}})
        self.assertEqual(cfg.adapters["claude-fast"].model, "small")
        self.assertEqual(cfg.adapters["claude-fast"].base_args, SNAPSHOT["adapters.claude.base_args"])
        self.assertEqual(cfg.adapters.claude.model, "")


class PrecedenceTest(IsolatedCase):
    def test_defaults_then_file_then_scenario_then_flags(self):
        (self.tmp / "doneness.toml").write_text("[run]\nmax_rounds = 2\nmax_swaps = 2\nswap_after = 3\n")
        scenario, flags = {"run": {"max_swaps": 3, "swap_after": 4}}, {"run": {"swap_after": 5}}
        cfg = config.load(self.tmp, None, [scenario, flags])
        self.assertEqual(
            (cfg.run.max_minutes, cfg.run.max_rounds, cfg.run.max_swaps, cfg.run.swap_after), (90, 2, 3, 5)
        )
        self.assertEqual(cfg.source, "doneness.toml")

    def test_a_named_file_replaces_the_one_in_the_workspace(self):
        (self.tmp / "doneness.toml").write_text("[check]\nstrict = true\n")
        (self.tmp / "other.toml").write_text("[check]\nfail_fast = true\n")
        cfg = config.load(self.tmp, str(self.tmp / "other.toml"))
        self.assertEqual((cfg.check.strict, cfg.check.fail_fast, cfg.source), (False, True, "other.toml"))

    def test_a_named_file_must_exist(self):
        with self.assertRaisesRegex(ConfigError, "cannot read"):
            config.load(self.tmp, str(self.tmp / "missing.toml"))

    def test_errors_name_the_file(self):
        (self.tmp / "doneness.toml").write_text("[check]\nstrict = 1\n")
        with self.assertRaisesRegex(ConfigError, r"doneness\.toml: check\.strict must be true or false"):
            config.load(self.tmp)

    def test_files_that_are_not_toml(self):
        for content in (b"[check\n", b"\xff\xfe"):
            (self.tmp / "doneness.toml").write_bytes(content)
            with self.subTest(content=content), self.assertRaisesRegex(ConfigError, "doneness.toml: "):
                config.load(self.tmp)

    def test_a_typo_stops_the_command_line_tool(self):
        self.workspace({"doneness.toml": "[check]\ntest_comand = 'x'\n"}, name=".")
        code, out, err = run_cli(["check"], self.tmp)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("unknown key: check.test_comand", err)


class HashTest(unittest.TestCase):
    def test_equal_configs_have_equal_hashes(self):
        plain = config.build()
        spelled_out = config.build({"run": {"max_rounds": 6}, "check": {"timeout_s": 600.0}})
        self.assertEqual(plain.sha256, spelled_out.sha256)

    def test_every_change_shows(self):
        self.assertNotEqual(config.build().sha256, config.build({"check": {"severity": {"T001": "off"}}}).sha256)


if __name__ == "__main__":
    unittest.main()
