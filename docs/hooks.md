# Stop hooks

A Stop hook runs when an agent wants to end its turn. With doneness as the hook, an agent that hands in a fake does not
get to stop: the findings go back to it as its next instruction.

Claude Code, in `.claude/settings.json`:

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "doneness check --hook stop", "timeout": 300}]}]}}
```

Codex CLI, in `.codex/hooks.json`:

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "doneness check --hook stop", "timeout": 300}]}]}}
```

`doneness init` prints this with the command that works on your machine, for example with `uvx` in front. It does not
edit the settings of your agent. Codex runs a new hook only after you have reviewed and trusted it; `/hooks` shows it.

## What the agent sees

```text
doneness: NOT DONE — 3 blocking findings. Fix these, then finish again.
1. P001 billing/parse.py:9 — tests still pass with the body of parse_invoice replaced by a stub
   Make a test assert on what the function returns or changes.
2. B001 billing/export.py:4 — export_csv has no implementation: raises NotImplementedError
   Implement the function, or remove it.
3. T002 tests/test_parse.py:8 ParseTest.test_parse_invoice — the test asserts only constants
   Compare the actual result with the value it should have.
Receipt: .doneness/receipts/rcpt_20270112T091501Z_7f3a9c21.md
```

## When it blocks, and when it does not

| Situation | The agent |
|---|---|
| nothing changed since the last stop | may stop; nothing is run |
| the files are the same as last time, and the message says nothing new about them | gets the same answer; nothing is run |
| the message takes back what was held against it | is judged again |
| `DONE` | may stop |
| `NOT DONE` | goes on, with the findings as its instruction |
| `UNPROVEN` | may stop by default, with a message on standard error. See `block_on_unproven` below. |
| blocked three times in this turn | may stop; you see a line on standard error |
| the check takes too long | may stop; nothing is concluded |
| the project is not in git, or has no commit | may stop |
| another doneness command is running here, or the agent runs under `doneness run` | may stop |
| doneness itself fails | may stop; the error is on standard error |

With `block_on_unproven`, an `UNPROVEN` verdict blocks unless every gap is `P003`. Examples include probes that ran
out of time, a missing or failed parser, and inconclusive JavaScript or TypeScript probes.

An agent is never trapped, and a broken hook never blocks.

**Work that was committed counts.** The hook remembers the commit up to which it has judged everything and compares the
work tree with that one. If more than ten commits have appeared since, they are taken for a pull or a merge and are not
held against the agent. `doneness init` records the starting point.

**An agent cannot excuse itself.** A waiver it adds blocks, an edit to `doneness.toml` blocks, and calling the change a
refactoring has no effect.

**What it says is judged as well.** "All tests pass" blocks after a run that failed (`C001`). A test count that is
higher than what ran, or a file that is not there, is only a warning, because such a sentence is easily misread. If you
make one of these rules block in `[check.severity]`, the agent can still correct itself: the hook remembers what the
last message claimed, and a message that takes it back gets a new verdict on the same files. Nobody has to create a file
to make a sentence true.

## Settings

```toml
[hook]
max_blocks        = 3
block_on_unproven = false
max_functions     = 8          # placebo probes per call
budget_s          = 45         # and the time for them
timeout_s         = 240        # for the whole call
max_commits       = 10
```

Keep `timeout_s` below the timeout in the settings of the agent. Otherwise the agent gives up on the hook before the
hook gives up on the tests.

If the test suite is slow, give the hook a quick subset, either for all checks (`check.test_cmd`), for the probes alone
(`check.placebo.test_cmd`), or in the hook's command: `doneness check --hook stop --test-cmd "pytest -q tests/unit"`.
Without one, the time for the probes runs out and the verdict is `UNPROVEN`. With one, an agent that truthfully reports
"all 760 tests pass" may get a warning that fewer ran (`C002`), which does not hold it.

Of the options of `check`, the hook takes those that stand for a setting, such as `--test-cmd`, `--strict` or
`--max-probes`. It decides by itself what to compare with, what to run and what to trust, so `--base`, `--skip`,
`--no-exec`, `--trust-waivers` and the like have no effect here.

## Pull requests

The same check as a job in GitHub Actions. The exit code decides, and the receipt becomes the summary of the job:

```yaml
on: pull_request           # never pull_request_target: this runs the code of the pull request
permissions: { contents: read }
jobs:
  doneness:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with: { fetch-depth: 0, persist-credentials: false }
      - uses: actions/setup-python@v7
        with: { python-version: "3.13" }
      - run: pip install -r requirements.txt   # or whatever else your tests need
      - uses: astral-sh/setup-uv@v7
      - run: uvx doneness check --base "origin/$GITHUB_BASE_REF" --format md >> "$GITHUB_STEP_SUMMARY"
```

A job fails on any exit code but 0, and so on `UNPROVEN`, which is 3. To let missing proof pass, add
`|| [ $? -eq 3 ]` to the command.

Do not add `--trust-waivers` or `--trust-config` here. They are for a person who has looked at the change; in a job they
would let every change excuse itself. `fetch-depth: 0` matters too: without the history there is no base, and without a
base nobody can tell a new waiver from an old one.

### What a maintainer can accept

Some changes are right and stay red all the same, because nothing inside a pull request can excuse it: no comment, no
setting and no description. Splitting it up does not help either, except in the last of these cases. A maintainer looks
at the change and repeats the check on that branch, with the option that vouches for it:

| The pull request | The job says | The maintainer runs |
|---|---|---|
| adds a waiver | `NOT DONE`, `G001` | `doneness check --base origin/main --trust-waivers` |
| edits `doneness.toml` | `NOT DONE`, `G003` | `doneness check --base origin/main --trust-config` |
| changes the code, but not what it does | `UNPROVEN`, `V002`, or `NOT DONE`, `V001` | `doneness check --base origin/main --kind refactor` |
| changes comments or docstrings along with a test, data or a setting | `UNPROVEN`, `V002` | `doneness check --base origin/main --kind refactor` |

If that says `DONE`, the maintainer merges although the job is red. So if the job is a required check, maintainers need
the right to bypass it. After the merge the waiver or the config is part of the base, and the pull requests that follow
are judged with it. For other files listed in `check.protected` there is no option; the red job is their purpose.

A pull request that touches nothing but comments, docstrings and layout of Python source files needs none of this. Its
code is the same as before, so there is nothing to prove, and the receipt says so. With anything else in it, such as a
new rate in a data file, the receipt does not vouch for the change. It names the files that were not judged instead.

## In other places

- **A git hook:** `doneness check` in `.git/hooks/pre-push` judges uncommitted work, or the last commit if there is
  none. Use `--base origin/main` for the whole branch, from the commit where it left `main`.
- **Your own script:** `doneness check --claim-file - --format json` reads what the agent said from standard input and
  prints one JSON document.
