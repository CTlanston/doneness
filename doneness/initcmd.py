"""``doneness init``: write a commented config, and say how to put the gate to work."""

from __future__ import annotations

import json
from pathlib import Path

from doneness import config, hooks, scope, util
from doneness.config import CONFIG_NAME
from doneness.errors import UsageError
from doneness.gates import execgate

_HEADER = """\
# doneness.toml — how the gate judges changes to this repository.
#
# Everything that is commented out is the default. An unknown key is an error, so a typo cannot weaken the gate.
# A change is judged by the version of this file that existed before it.

"""

# ``timeout`` is in seconds. It must be longer than ``hook.timeout_s``.
_STOP_HOOK = """\
{{"hooks": {{"Stop": [{{"hooks": [{{"type": "command", "command": {command}, "timeout": 300}}]}}]}}}}"""

_WORKFLOW = """\
- uses: actions/checkout@v7
  with: { fetch-depth: 0, persist-credentials: false }
- uses: actions/setup-python@v7
  with: { python-version: "3.13" }
- run: pip install -r requirements.txt   # or whatever else your tests need
- uses: astral-sh/setup-uv@v7
- run: uvx doneness check --base "origin/$GITHUB_BASE_REF" --format md >> "$GITHUB_STEP_SUMMARY"
"""

_EXPLANATION = """\
Wrote {name}. {tests}

1. Commit it, on its own. A change is judged by the config that existed before it.

2. Let your agent check itself before it stops (optional; add this to the settings you have):

   Claude Code · .claude/settings.json
   Codex CLI   · .codex/hooks.json

{hook}

3. Check pull requests in GitHub Actions (optional). Use the `pull_request` trigger, never `pull_request_target`:
   the gate runs the project's tests, and the second one would give untrusted code your secrets.

{workflow}
Next: {tool} check"""


def config_text(test_cmd: str) -> str:
    """The file to write: active table headers, an active ``test_cmd``, and every default as a comment."""
    lines = []
    for line in config.DEFAULT_TOML.splitlines():
        if line.startswith("test_cmd   = "):  # the one of [check]; it is the only key that depends on the project
            note = "  # {user_python}: python or python3, whichever PATH has" if "{user_python}" in test_cmd else ""
            lines.append(f"test_cmd   = {json.dumps(test_cmd, ensure_ascii=False)}{note}" if test_cmd else line)
        else:
            lines.append(line if not line or line.startswith("[") else f"# {line}")
    return _HEADER + "\n".join(lines) + "\n"


def _indent(text: str) -> str:
    return "\n".join(f"       {line}" if line else line for line in text.splitlines())


def run(root: Path, *, in_git: bool, force: bool) -> str:
    """Write the config and return what to tell the user. No other file of theirs is touched."""
    path = root / CONFIG_NAME
    if path.exists() and not force:
        raise UsageError(f"{path} exists already; --force overwrites it")
    test_cmd, origin = scope.find_test_command(root, config.build(), in_git=in_git)
    util.atomic_write(path, config_text(test_cmd))
    if in_git:
        hooks.record_baseline(root)
    tool = util.invocation()
    if test_cmd:
        tests = f"Tests run with `{execgate.display(test_cmd)}` ({origin})."
    else:
        tests = "No test command was found, so nothing can be proven yet: set `test_cmd` in it."
    return _EXPLANATION.format(
        name=CONFIG_NAME,
        tests=tests,
        hook=_indent(_STOP_HOOK.format(command=json.dumps(f"{tool} check --hook stop"))),
        workflow=_indent(_WORKFLOW) + "\n",
        tool=tool,
    )
