"""Defaults, TOML loading, overlays and strict validation.

``DEFAULT_TOML`` below is the single source of defaults: it is parsed at import time, printed as comments by
``doneness init``, and compared with the documentation by a test. Unknown keys are errors, because a typo must
not silently weaken the gate.
"""

from __future__ import annotations

import copy
import re
import tomllib
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from doneness import rules, util
from doneness.errors import ConfigError

CONFIG_NAME = "doneness.toml"

DEFAULT_TOML = """\
[check]
test_cmd   = ""          # "" = auto-detect
also       = []          # extra commands that must exit 0; run once, never probed
base       = "auto"      # auto | a git revision
kind       = "auto"      # auto | behavior | refactor; auto means behavior, whatever the claim says
timeout_s  = 600
strict     = false
fail_fast  = false
junit_xml  = ""          # path to a JUnit XML report that test_cmd writes, if any
import_roots = ["", "src"]
entrypoints  = []        # extra wiring roots, e.g. ["app/main.py"]
protected    = ["doneness.toml"]
test_globs = ["tests/**", "test/**", "**/test_*.py", "**/*_test.py", "**/conftest.py",
              "**/*.test.*", "**/*.spec.*", "**/__tests__/**", "**/*_test.go",
              "Tests/**", "**/*Tests.swift"]
exclude    = [".git/**", ".doneness/**", "**/__pycache__/**", "**/*.pyc", ".venv/**", "venv/**",
              "node_modules/**", "dist/**", "build/**", ".tox/**", ".mypy_cache/**",
              ".pytest_cache/**", ".ruff_cache/**", "**/*.egg-info/**", ".coverage", "coverage.xml",
              "htmlcov/**", "target/**", ".build/**", "DerivedData/**", "Pods/**"]

[check.placebo]
enabled       = true
max_functions = 20
budget_s      = 120
fail_fast     = true     # add -x (pytest) or -f (unittest) to probe runs
require_full  = false    # true: unprobed functions become gaps
test_cmd      = ""       # "" = use check.test_cmd
exclude       = []       # globs of files never probed
exclude_names = ["__repr__", "__str__", "__hash__", "__del__"]

[check.revert]
enabled = true

[check.wiring]
enabled   = true
max_files = 5000
exempt    = ["**/migrations/**", "**/alembic/versions/**", "**/management/commands/**",
             "docs/**", "examples/**", "scripts/**", "bin/**", "tools/**"]

[check.severity]         # rule id = "block" | "gap" | "warn" | "info" | "off"

[run]
author            = "claude"
reviewer          = "codex"
review            = true
allow_same_family = false
max_rounds        = 6
swap_after        = 2
max_swaps         = 1
max_minutes       = 90        # a number; fractions are allowed
adapter_retries   = 1
diff_max_kb       = 200

[guard]
step_timeout_s      = 1800
idle_timeout_s      = 600
max_rss_mb          = 4096
min_free_mb         = 1024
max_output_mb       = 64
kill_grace_s        = 5
poll_interval_s     = 0.5
max_concurrent_runs = 2
slot_wait_s         = 600

[hook]
max_blocks        = 3
block_on_unproven = false
max_functions     = 8
budget_s          = 45        # placebo budget inside a hook call
timeout_s         = 240       # whole hook call; must stay below the timeout in the agent's hook settings
max_commits       = 10        # more new commits than this since the last stop are treated as outside history

[adapters.claude]
type          = "claude"
family        = "anthropic"
cmd           = "claude"
model         = ""
base_args     = ["-p", "--output-format", "stream-json", "--verbose"]
author_args   = ["--permission-mode", "acceptEdits"]
reviewer_args = ["--permission-mode", "plan"]

[adapters.codex]
type          = "codex"
family        = "openai"
cmd           = "codex"
model         = ""
base_args     = ["exec", "--color", "never"]
author_args   = ["--sandbox", "workspace-write"]
reviewer_args = ["--sandbox", "read-only"]
"""

DEFAULTS: dict[str, Any] = tomllib.loads(DEFAULT_TOML)

SEVERITY_WORDS = ("block", "gap", "warn", "info", "off")
KINDS = ("auto", "behavior", "refactor")

# Keys whose value must be one of a few words, and numeric keys with a lower bound other than zero.
_CHOICES = {"check.kind": KINDS}
_AT_LEAST_ONE = {"run.max_rounds", "run.swap_after", "guard.max_concurrent_runs", "guard.max_output_mb"}
_ABOVE_ZERO = {
    "check.timeout_s",
    "run.max_minutes",
    "guard.step_timeout_s",
    "guard.poll_interval_s",
    "hook.timeout_s",
}

_SHELL_DEFAULTS: dict[str, Any] = {
    "type": "shell",
    "family": "",
    "cmd": "",
    "reviewer_cmd": "",
    "model": "",
    "stdin": True,
    "final": "stdout",
}
_ADAPTER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


class Section(dict):
    """A dict whose keys can also be read as attributes: ``cfg.check.placebo.budget_s``."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def _to_section(value: Any) -> Any:
    if isinstance(value, dict):
        return Section({key: _to_section(item) for key, item in value.items()})
    return value


class Config:
    """The effective configuration, read once and never changed afterwards."""

    def __init__(self, data: dict[str, Any], source: str):
        self.data: Section = _to_section(data)
        self.source = source  # "defaults", or the name of the file that was read
        self.check: Section = self.data["check"]
        self.run: Section = self.data["run"]
        self.guard: Section = self.data["guard"]
        self.hook: Section = self.data["hook"]
        self.adapters: Section = self.data["adapters"]

    @property
    def sha256(self) -> str:
        return util.sha256_bytes(util.canonical_json(util.without_floats(self.data)))


def _describe(value: Any) -> str:
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    return "a list of strings"


def _is_fractional(key: str) -> bool:
    return key.endswith("_s") or key == "run.max_minutes"


def _check_value(key: str, value: Any, default: Any) -> None:
    """Validate one leaf against the type of its default."""
    if isinstance(default, bool):
        valid = isinstance(value, bool)
    elif isinstance(default, (int, float)):
        numeric = (int, float) if _is_fractional(key) else (int,)
        valid = isinstance(value, numeric) and not isinstance(value, bool)
        if isinstance(value, float) and valid is False:
            raise ConfigError(f"{key} must be a whole number, not {value!r}")
    elif isinstance(default, str):
        valid = isinstance(value, str)
    else:
        valid = isinstance(value, list) and all(isinstance(item, str) for item in value)
    if not valid:
        raise ConfigError(f"{key} must be {_describe(default)}, not {value!r}")
    if key in _CHOICES and value not in _CHOICES[key]:
        raise ConfigError(f"{key} must be one of {', '.join(_CHOICES[key])}, not {value!r}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if key in _AT_LEAST_ONE and value < 1:
            raise ConfigError(f"{key} must be at least 1, not {value!r}")
        if key in _ABOVE_ZERO and value <= 0:
            raise ConfigError(f"{key} must be greater than 0, not {value!r}")
        if value < 0:
            raise ConfigError(f"{key} must not be negative (got {value!r})")


def _merge_table(target: dict[str, Any], overlay: Any, defaults: dict[str, Any], prefix: str) -> None:
    if not isinstance(overlay, dict):
        raise ConfigError(f"{prefix.rstrip('.')} must be a table, not {overlay!r}")
    for name, value in overlay.items():
        key = prefix + name
        if key == "check.severity":
            _merge_severity(target[name], value)
        elif key == "adapters":
            _merge_adapters(target[name], value)
        elif name not in defaults:
            kind = "table" if isinstance(value, dict) else "key"
            raise ConfigError(f"unknown {kind}: {key}")
        elif isinstance(defaults[name], dict):
            _merge_table(target[name], value, defaults[name], key + ".")
        else:
            _check_value(key, value, defaults[name])
            target[name] = copy.deepcopy(value)


def _merge_severity(target: dict[str, str], overlay: Any) -> None:
    if not isinstance(overlay, dict):
        raise ConfigError(f"check.severity must be a table, not {overlay!r}")
    for rule_id, word in overlay.items():
        if rule_id not in rules.RULES:
            raise ConfigError(f"unknown rule: check.severity.{rule_id}")
        if word not in SEVERITY_WORDS:
            raise ConfigError(f"check.severity.{rule_id} must be one of {', '.join(SEVERITY_WORDS)}, not {word!r}")
        target[rule_id] = word


def _merge_adapters(target: dict[str, dict[str, Any]], overlay: Any) -> None:
    if not isinstance(overlay, dict):
        raise ConfigError(f"adapters must be a table, not {overlay!r}")
    for name, table in overlay.items():
        prefix = f"adapters.{name}"
        if not isinstance(table, dict):
            raise ConfigError(f"{prefix} must be a table, not {table!r}")
        if name == "mock" or not _ADAPTER_NAME.fullmatch(name):
            raise ConfigError(f"{prefix} is not a usable adapter name")
        current = target.get(name)
        kind = table.get("type", current["type"] if current else None)
        if kind not in ("claude", "codex", "shell"):
            raise ConfigError(f"{prefix}.type must be claude, codex or shell, not {kind!r}")
        template = _SHELL_DEFAULTS if kind == "shell" else DEFAULTS["adapters"][kind]
        merged = copy.deepcopy(current if current and current["type"] == kind else template)
        for key, value in table.items():
            if key not in template:
                raise ConfigError(f"unknown key: {prefix}.{key}")
            _check_value(f"{prefix}.{key}", value, template[key])
            merged[key] = copy.deepcopy(value)
        for required in ("family", "cmd"):
            if not merged[required].strip():
                raise ConfigError(f"{prefix}.{required} is required")
        if kind == "shell" and merged["final"] not in ("stdout", "file"):
            raise ConfigError(f"{prefix}.final must be stdout or file, not {merged['final']!r}")
        target[name] = merged


def parse_toml(data: bytes, name: str) -> dict[str, Any]:
    try:
        return tomllib.loads(data.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{name}: {exc}") from exc


def build(
    file_data: dict[str, Any] | None = None,
    overlays: Iterable[dict[str, Any]] = (),
    *,
    source: str = "defaults",
) -> Config:
    """Merge the layers, lowest precedence first: defaults, file, overlays (scenario, then flags)."""
    merged = copy.deepcopy(DEFAULTS)
    if file_data:
        try:
            _merge_table(merged, file_data, DEFAULTS, "")
        except ConfigError as exc:
            raise ConfigError(f"{source}: {exc}") from None
    for overlay in overlays:
        _merge_table(merged, overlay, DEFAULTS, "")
    return Config(merged, source)


def load(root: Path, config_file: str | None = None, overlays: Iterable[dict[str, Any]] = ()) -> Config:
    """Load ``--config FILE`` or ``<root>/doneness.toml``; a missing default file means defaults."""
    path = Path(config_file) if config_file else Path(root) / CONFIG_NAME
    data = util.read_bytes(path)
    if data is None:
        if config_file or path.exists():
            raise ConfigError(f"cannot read {path}")
        return build(None, overlays)
    return build(parse_toml(data, path.name), overlays, source=path.name)
