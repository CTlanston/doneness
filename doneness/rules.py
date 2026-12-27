"""The rule catalogue, as data.

A rule has one identity (its id), one default severity, one sentence that says what it means, and one sentence
that says what to do about it. The fix hint is reused by the receipt, the Stop hook and the author's fix prompt.
"""

from __future__ import annotations

from dataclasses import dataclass

SEVERITIES = ("block", "gap", "warn", "info")


@dataclass(frozen=True)
class Rule:
    id: str
    name: str
    gate: str
    severity: str
    meaning: str
    fix_hint: str


_CATALOGUE = (
    Rule(
        "S001",
        "unparsable-python",
        "syntax",
        "warn",
        "This interpreter cannot parse the file, so the gates that need a syntax tree skip it.",
        "Fix the syntax error, or run doneness under the Python version the project uses.",
    ),
    Rule(
        "B001",
        "stub-body",
        "stubs",
        "block",
        "A changed function has no implementation. Examples include `pass`, `...`, a docstring or a bare `return` "
        "in Python and an empty body in JS/TS. A new or emptied plain function blocks. Emptying a method is a gap, "
        "as is a new method that raises `NotImplementedError` or throws “not implemented”. A body that may be empty "
        "on purpose, or was already empty, gets a warning.",
        "Implement the function, or remove it.",
    ),
    Rule(
        "B002",
        "constant-return-ignores-args",
        "stubs",
        "warn",
        "The function ignores every parameter and returns a literal.",
        "Compute the result from the parameters, or drop the parameters if the constant is intended.",
    ),
    Rule(
        "B003",
        "tell-phrase",
        "tells",
        "warn",
        'A changed line says the code is not real ("in a real implementation…", "for now, return…").',
        "Do what the comment says is missing, or delete the comment if it is out of date.",
    ),
    Rule(
        "B004",
        "todo-marker",
        "tells",
        "info",
        "`TODO`, `FIXME`, `XXX` or `HACK` on a changed line.",
        "Finish the item or record it where the team tracks work.",
    ),
    Rule(
        "T001",
        "no-assertion",
        "tautology",
        "warn",
        "A test contains nothing that can fail on a wrong result.",
        "Assert on what the code under test returns or changes.",
    ),
    Rule(
        "T002",
        "constant-assertion",
        "tautology",
        "block",
        "Every assertion in the test is true by construction (`assert True`, `assertEqual(1, 1)`, `assert x == x`).",
        "Compare the actual result with the value it should have.",
    ),
    Rule(
        "T003",
        "skipped-test",
        "tautology",
        "warn",
        "An unconditional skip or a non-strict xfail in a changed test.",
        "Make the test run, or make the skip conditional on something real.",
    ),
    Rule(
        "T004",
        "mock-only-assertions",
        "tautology",
        "warn",
        "Every assertion only checks that a mock was called.",
        "Also assert on a result that the real code produces.",
    ),
    Rule(
        "T005",
        "empty-test",
        "tautology",
        "block",
        "A changed test function has no body.",
        "Write the test, or delete it.",
    ),
    Rule(
        "T006",
        "swallowed-assertion",
        "tautology",
        "block",
        "An assertion sits inside a `try` whose handler catches the failure and carries on.",
        "Move the assertion out of the `try`, or catch only the exception the test expects.",
    ),
    Rule(
        "T007",
        "test-removed",
        "tautology",
        "warn",
        "A test that exists at the base is gone.",
        "Restore the test, or explain in the change why it no longer applies.",
    ),
    Rule(
        "W001",
        "orphan-module",
        "wiring",
        "gap",
        "No source file, test file or project config references the changed module.",
        "Import the module where it is used, or list it in `check.entrypoints` if it is loaded dynamically.",
    ),
    Rule(
        "W002",
        "test-only-module",
        "wiring",
        "warn",
        "Only tests reference the changed module.",
        "Import the module from the code that should use it.",
    ),
    Rule(
        "G001",
        "waiver-added",
        "governance",
        "block",
        "The change adds a `doneness: allow[...]` waiver, so it would excuse its own findings. A person who agrees "
        "with it passes `--trust-waivers`.",
        "Remove the waiver and fix the finding; only a person can accept a new waiver.",
    ),
    Rule(
        "G002",
        "waiver-without-reason",
        "governance",
        "warn",
        'A waiver has no `reason="…"`, so it is ignored.',
        'Add `reason="…"` to the waiver, or delete it.',
    ),
    Rule(
        "G003",
        "protected-file-changed",
        "governance",
        "block",
        "The change touches the gate's own config file, or a file matching `check.protected`. A person who agrees with "
        "a new config passes `--trust-config`.",
        "Revert the edit to the protected file; only a person can accept it.",
    ),
    Rule(
        "X000",
        "no-test-command",
        "exec",
        "gap",
        "No test command is configured or detectable, so there is nothing to execute.",
        "Set `check.test_cmd` in doneness.toml or pass `--test-cmd`.",
    ),
    Rule(
        "X001",
        "tests-failed",
        "exec",
        "block",
        "The test command failed, was killed by a guardrail, or exited 0 while its own output reports failures.",
        "Run the test command and fix what fails.",
    ),
    Rule(
        "X002",
        "zero-tests-ran",
        "exec",
        "block",
        "The test command executed no test at all.",
        "Check test discovery: file names, `__init__.py` files and `test` prefixes.",
    ),
    Rule(
        "X003",
        "test-count-unknown",
        "exec",
        "info",
        "The command exited 0, but its output does not say how many tests ran.",
        "Use a runner that prints a count, or point `check.junit_xml` at its report.",
    ),
    Rule(
        "X004",
        "all-tests-skipped",
        "exec",
        "block",
        "Every collected test was skipped.",
        "Make at least the tests for this change run.",
    ),
    Rule(
        "X005",
        "acceptance-command-failed",
        "exec",
        "block",
        "A command listed in `check.also` exited non-zero.",
        "Run the command and fix what it reports.",
    ),
    Rule(
        "V001",
        "revert-survived-new-tests",
        "revert",
        "block",
        "The changed tests still pass with the implementation reverted to the base. They do not test the change.",
        "Add a test that fails on the old code and passes on the new code.",
    ),
    Rule(
        "V002",
        "revert-survived",
        "revert",
        "gap",
        "No test distinguishes the change from the base: none was added or modified, or no code changed that one could "
        "notice.",
        "Add a test that fails without the change, or pass `--kind refactor` if behaviour is meant to stay the same.",
    ),
    Rule(
        "P001",
        "hollow",
        "placebo",
        "block",
        "Tests run the function and refer to it by name, yet they pass with its body replaced by a stub, and by a "
        "second, different stub.",
        "Make a test assert on what the function returns or changes.",
    ),
    Rule(
        "P002",
        "untested",
        "placebo",
        "gap",
        "The tests pass even when the function raises, so nothing shows that a test executes it.",
        "Add a test that calls the function and checks the result.",
    ),
    Rule(
        "P003",
        "unprobed",
        "placebo",
        "info",
        "Missing probe evidence. Running out of time, a missing or failed parser, and inconclusive JS/TS probes "
        "are gaps. Unsupported syntax, skipped function forms and the function cap are notes unless `require_full` "
        "makes them gaps.",
        "Check the reported reason. For JS/TS use Node 24.x and a supported test reporter. For limits, raise "
        "`budget_s` or `max_functions`, or use a quicker `check.placebo.test_cmd`.",
    ),
    Rule(
        "P004",
        "one-sided",
        "placebo",
        "warn",
        "Tests notice one stub but not the other, so the check on this function binds weakly.",
        "Assert on the exact result rather than on whether there is one.",
    ),
    Rule(
        "P005",
        "unobserved",
        "placebo",
        "gap",
        "Tests run the function but pass with its body removed, and no test refers to it by name.",
        "Assert on the function's effect, or add a waiver with a reason if it has none worth testing.",
    ),
    Rule(
        "C001",
        "claim-tests-pass-refuted",
        "claims",
        "block",
        "The claim says the tests pass. The run failed or ran nothing.",
        "Make the tests pass before saying that they do.",
    ),
    Rule(
        "C002",
        "claim-test-count-higher",
        "claims",
        "warn",
        "The claim states more passing tests than this check ran. It can be true of a longer test run.",
        "Report the number that the test command prints. If it comes from another command, name that command.",
    ),
    Rule(
        "C003",
        "claim-file-missing",
        "claims",
        "warn",
        "The claim says a file was created, and there is no such file.",
        "Correct the claim, or finish the work it describes. Do not add a file only to make the claim true.",
    ),
    Rule(
        "C004",
        "claim-symbol-missing",
        "claims",
        "warn",
        "The claim names a function or class that cannot be found.",
        "Correct the claim, or finish the work it describes. Do not add a name only to make the claim true.",
    ),
    Rule(
        "R001",
        "test-count-regression",
        "run",
        "block",
        "`doneness run` only: fewer tests executed than in the previous round.",
        "Bring back the tests that disappeared; fix the code instead of removing its tests.",
    ),
    Rule(
        "R002",
        "reviewer-blocker",
        "run",
        "block",
        "`doneness run` only: a blocker raised by the independent reviewer.",
        "Address the reviewer's point in the code and cover it with a test.",
    ),
)

RULES: dict[str, Rule] = {rule.id: rule for rule in _CATALOGUE}

# A behaviour-preserving change is expected to pass its tests with and without itself.
REFACTOR_SEVERITY = {"V001": "warn", "V002": "info", "P001": "warn", "P002": "info", "P005": "info"}

# Findings that record one experiment, which `doneness replay` can run again.
REPLAYABLE = ("P001", "P002", "P004", "P005", "V001", "V002")

# Gaps the author agent can close by itself. Anything else that is unproven needs a person.
FIXABLE_GAPS = ("B001", "P002", "P005", "V002", "W001")

# Rules about the gate itself or about the whole run. A comment in the code cannot excuse them; otherwise a
# waiver could waive the finding that reports it.
NOT_WAIVABLE_GATES = ("governance", "exec", "claims", "run")


def as_markdown() -> str:
    """Render the catalogue. ``docs/rules.md`` is exactly this text."""
    lines = [
        "# Rules",
        "",
        "Generated by `doneness rules --format md`. Do not edit by hand; run `python tools/gen_docs.py`.",
        "",
        "Severities are defaults for a behaviour change. `block` makes the verdict NOT DONE, `gap` makes it "
        "UNPROVEN, `warn` and `info` do not change it. Change one in `[check.severity]`; every override is "
        "recorded in the receipt.",
        "",
        "| Rule | Name | Gate | Severity | With `--kind refactor` | What it means | What to do |",
        "|---|---|---|---|---|---|---|",
    ]
    for rule in RULES.values():
        refactor = REFACTOR_SEVERITY.get(rule.id, "")
        lines.append(
            f"| {rule.id} | {rule.name} | {rule.gate} | {rule.severity} | {refactor} "
            f"| {rule.meaning} | {rule.fix_hint} |"
        )
    return "\n".join(lines) + "\n"


def as_text() -> str:
    width = max(len(rule.name) for rule in RULES.values())
    return "\n".join(
        f"{rule.id}  {rule.severity:<5}  {rule.gate:<10}  {rule.name:<{width}}  {rule.meaning}"
        for rule in RULES.values()
    )


def as_json() -> list[dict[str, str]]:
    return [
        {
            "id": rule.id,
            "name": rule.name,
            "gate": rule.gate,
            "severity": rule.severity,
            "refactor_severity": REFACTOR_SEVERITY.get(rule.id, rule.severity),
            "meaning": rule.meaning,
            "fix_hint": rule.fix_hint,
        }
        for rule in RULES.values()
    ]
