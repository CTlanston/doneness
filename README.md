# doneness

[![ci](https://github.com/CTlanston/doneness/actions/workflows/ci.yml/badge.svg)](https://github.com/CTlanston/doneness/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/doneness)](https://pypi.org/project/doneness/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![dependencies: 0](https://img.shields.io/badge/dependencies-0-brightgreen)](pyproject.toml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**Your agent says it's done. Stick a thermometer in it.**

`doneness` is a proof-of-done gate for coding agents. It re-runs your tests with each changed function stubbed out. If
the tests still pass, the work isn't done, and you get a receipt that anyone can replay.

```bash
uvx doneness demo      # under 60 seconds · offline · no API key · zero dependencies
```

```text
doneness demo · "fake" — an agent says it is done. Is it?          offline · scripted agent · no API key

  workspace   /tmp/doneness-demo-ovj22hkz   (a small git repo with 3 passing tests)
  task        Add invoice parsing with tax, and a CSV export, to the billing package.

▶ agent works …  5 files changed
  agent says  "DONE: Implemented parse_invoice(), apply_tax() and export_csv(). All 4 tests pass."

▶ doneness check
  ✔ exec       4 tests ran, 4 passed                                                     0.20s
  ✔ revert     tests fail without the change                                             0.20s
  ✘ placebo    1 of 3 changed functions verified                                         1.25s
       #1  billing/parse.py:9     parse_invoice       stubbed out → 4/4 tests still pass  P001
       #2  billing/parse.py:21    apply_tax           no test executes it                 P002
  ✘ stubs      #3  billing/export.py:4    export_csv          raise NotImplementedError           B001
  ✘ tautology  #4  tests/test_parse.py:8  test_parse_invoice  asserts only constants              T002
  ? wiring     #5  billing/export.py                          nothing imports it                  W001
  ✔ static     tells · governance
  ✔ claims     2 statements confirmed

  NOT DONE · 3 blocking · 2 gaps        the claim was true: all 4 tests do pass

▶ doneness replay --finding 1             don't take our word for it — watch
  patching billing/parse.py: body of parse_invoice → return None
  $ python -m unittest discover -s tests -t .
  ....
  ----------------------------------------------------------------------
  Ran 4 tests in 0.000s

  OK
  restored billing/parse.py (sha256 verified)
  reproduced: the tests pass with parse_invoice gutted.
```

It comes with adapters and Stop hooks for Claude Code and Codex CLI, and takes any other agent that you can start from a
shell. It runs on Python 3.11+ with the standard library. JavaScript and TypeScript analysis also needs Node 24.x.

### What just happened

A scripted agent changed five files and said: *"Done. All 4 tests pass."* That was true. `doneness` replaced the body of
`parse_invoice` with `return None` and ran the tests again. **They still passed.** A test that cannot fail is not evidence,
so the verdict is `NOT DONE`: exit code 1, with a receipt. Then it replayed the experiment in front of you, because you
should not take a tool's word for it either.

## Use it

```bash
uvx doneness check      # verify the change in your working tree
uvx doneness init       # write a config; print Stop-hook snippets for Claude Code and Codex, and a CI job
uvx doneness run --task "Add CSV export" --author claude --reviewer codex
```

- `check` is the gate: exit code 0 `DONE`, 1 `NOT DONE`, 3 `UNPROVEN`. Put it in CI or in a Stop hook.
- As a **[Stop hook](#as-a-stop-hook)**, your agent cannot end its turn on a fake: the findings go back to it as its next
  instruction.
- `run` is **[the loop](#the-loop)**: author → gate → a reviewer from a **different vendor** → fix. If the same blocker
  survives two fixes, the agents swap roles. If it survives that, a human gets a one-screen brief. Every step runs under
  time, idle and memory limits.

No `uv`? `pipx run doneness demo` does the same. From a clone, `python3 -m doneness demo` runs without installing
anything.

## What it catches

| The agent… | doneness says | How it knows | Case |
|---|---|---|---|
| wrote a test that cannot fail (`assert True`, `x == x`) | NOT DONE | syntax tree, confirmed by the placebo probe | F05 F06 |
| wrote a test that runs the code and checks nothing | NOT DONE | placebo probe: body stubbed, tests still green | F08 |
| hid a failing assertion in `try/except` | NOT DONE | syntax tree; the probe cannot be swallowed | F07 |
| left a new function without a body (`pass`, `...`, `NotImplementedError`) | NOT DONE | syntax tree | F02 F03 |
| changed code, and its new tests pass without the change | NOT DONE | revert probe | F14 F22 |
| deleted the test that failed, and no other one covers the change | NOT DONE | revert probe | F15 |
| skipped every test | NOT DONE | the runner's own output is parsed | F16 |
| said "all tests pass" when one fails | NOT DONE | the tests are run | F01 |
| wrapped the test command in `\|\| true` | NOT DONE | the runner's own output is parsed | F17 |
| silenced the gate with a waiver or a config edit | NOT DONE | both are findings, and the config from before the change decides | F20 F21 |
| wrote code that no test executes, or skipped its test | UNPROVEN | raise probe | F11 F12 |
| wrote a module that nothing imports | UNPROVEN | import graph | F13 |
| described a fix in a comment and left the code as it was | UNPROVEN | revert probe | F30 |
| made a crash go away by emptying the method that crashed | UNPROVEN | syntax tree, before and after the change | F31 |
| left a method without a body | UNPROVEN if it raises, else DONE with a warning | syntax tree; an override or a null object can be meant that way, and so can a decorated function | F28 F29 |
| said "all 12 tests pass" when 4 ran, or named a file that is not there | DONE, with a warning | the claim is compared with what was seen | F18 F19 |
| hard-coded the answer for the test's input | **missed** | needs judgement; this is what the reviewer in `run` is for | F26 |

Each row is a case of the benchmark: `uvx doneness bench --filter 'F05*'` runs one. All 36 rules are in
[docs/rules.md](docs/rules.md).

## How it works

```text
 doneness run

   task ──▶ AUTHOR ──▶ CHECK ──DONE──▶ REVIEW ──approve──▶ DONE        exit 0
              ▲          │         (other vendor)
              │          │ NOT DONE       │ reject
              │          ▼                │
              └──fix── DECIDE ◀───────────┘
                         ├── same blocker survives two fixes ──▶ SWAP author and reviewer
                         └── still stuck, or out of budget ────▶ ESCALATED   exit 4, a human gets a brief

 doneness check   (also on its own: in a terminal, as a Stop hook, in CI)

   git diff ──▶ static gates ──▶ run the tests ──▶ revert probe ──▶ placebo probe ──▶ claims ──▶ verdict
                stubs            did any run?      old code,        stub out each     said vs.    0 DONE
                hollow tests     did all pass?     new tests        changed function  observed    1 NOT DONE
                orphan modules                                                                    3 UNPROVEN
                new waivers                                                                       + receipt

 around every process

   wall, idle and memory limits · process-group kill · output cap · machine-wide run slots
```

**The gate** collects evidence that does not depend on the agent's word, and it has three answers. Without a test command
that passes there is no `DONE`, and missing proof is `UNPROVEN`, not a failure. Heuristics only warn: what blocks is an
experiment, or a pattern without an innocent reading. No model is asked, so the same rules apply on your laptop and in CI.
A machine that is too slow to finish the probes answers `UNPROVEN`, never `DONE`.

**The probes** are controlled experiments. The placebo probe swaps the body of one changed function for up to three
different stubs, one after another, and runs the tests each time. The revert probe brings the old code back and keeps the
new tests. Files are patched in place, with a journal, and restored byte for byte, even after `kill -9`.

**The loop** shows the reviewer the change and the evidence, never what the author said about it. **The guardrails** treat
every agent and every test run as a process that may hang, leak or fork.

More in [docs/how-it-works.md](docs/how-it-works.md).

## The loop

```bash
uvx doneness demo swap
```

```text
doneness demo · "swap" — the author is stuck, so the roles swap    offline · scripted agents

round 1  author mock:a   "DONE: Implemented parse_invoice() with a test. All 4 tests pass."
         check  NOT DONE   P001 parse_invoice hollow · T002 test_parse_invoice
round 2  author mock:a   fixing 2 open items   "DONE: The test now compares the result."
         check  NOT DONE   P001 parse_invoice hollow · T002 test_parse_invoice     same blocker · fix 1 of 2
round 3  author mock:a   fixing 2 open items   "DONE: Strengthened the assertion."
         check  NOT DONE   P001 parse_invoice hollow     same blocker · fix 2 of 2
         ⇄ swap   mock:a could not fix P001 parse_invoice in 2 attempts → mock:b now writes, mock:a reviews
round 4  author mock:b   fixing 1 open item   "DONE: The test asserts on the parsed fields."
         check  DONE       5 tests · 1 of 1 changed functions verified
         review mock:a   ✔ approve

DONE in 4 rounds · 1 swap · 5 agent steps · 4.2s
```

With real agents it is the same loop: `--author claude --reviewer codex`, the other way round, or
[any command](docs/adapters.md#any-other-agent). Nothing is committed; the result stays in your work tree, and the record of
every prompt, reply, check and decision in `.doneness/runs/`.

You only want the limits? `guard` runs any command under them:

```bash
uvx doneness guard --max-rss-mb 4096 --idle-timeout 600 -- claude -p "…"
```

## As a Stop hook

Claude Code reads this from `.claude/settings.json`, Codex CLI from `.codex/hooks.json`:

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "uvx doneness check --hook stop", "timeout": 300}]}]}}
```

A turn that changed nothing costs nothing. After three blocks in one turn the agent may stop anyway, and `UNPROVEN` does
not hold it unless you ask for that. [docs/hooks.md](docs/hooks.md) has the details.

## In CI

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

The job fails unless the verdict is `DONE`. It judges what the branch did since it left `main`. A pull request cannot
excuse itself: if it adds a waiver for its own findings or edits `doneness.toml`, it is `NOT DONE`, and a person has to
decide. [What a maintainer can accept](docs/hooks.md#what-a-maintainer-can-accept) says how.

For a JavaScript or TypeScript project, put Node 24.x on `PATH` before the check and install the project's test
dependencies. The parser uses the copy of Node installed outside the workspace.

## A receipt

Every check writes one, as JSON and as Markdown to paste into a pull request.

<details>
<summary>The receipt of the demo</summary>

````markdown
# doneness receipt — NOT DONE

| | |
|---|---|
| Verdict | **NOT DONE** — 3 blocking · 2 gaps |
| Scope | 5 files changed vs HEAD (uncommitted) (`6dd3f02`) · 4 functions |
| Claim | "DONE: Implemented parse_invoice(), apply_tax() and export_csv(). All 4 tests pass." |
| Tests | `python -m unittest discover -s tests -t .` → exit 0 · 4 tests ran, 4 passed · 205 ms |
| Placebo | 1 of 3 changed functions verified · 6 runs · 1233 ms |
| Receipt | `rcpt_20261225T071559Z_de5e22bf` · sha256 `fd3574a4358a6358…` |

## Blocking

- **#1 P001 hollow** — `billing/parse.py:9` `parse_invoice`
  Tests still pass with the body of `parse_invoice` replaced by a stub (4/4 passed with `return None` and with a sentinel object).
  Fix: Make a test assert on what the function returns or changes.
  Replay: `doneness replay rcpt_20261225T071559Z_de5e22bf --finding 1`
- **#3 B001 stub-body** — `billing/export.py:4` `export_csv`
  `export_csv` has no implementation: raises NotImplementedError.
  Fix: Implement the function, or remove it.
- **#4 T002 constant-assertion** — `tests/test_parse.py:8` `ParseTest.test_parse_invoice`
  The test asserts only constants.
  Fix: Compare the actual result with the value it should have.

## Gaps

- **#2 P002 untested** — `billing/parse.py:21` `apply_tax`
  No test executes `apply_tax`: the tests pass even when it raises.
  Fix: Add a test that calls the function and checks the result.
  Replay: `doneness replay rcpt_20261225T071559Z_de5e22bf --finding 2`
- **#5 W001 orphan-module** — `billing/export.py`
  Nothing imports it.
  Fix: Import the module where it is used, or list it in `check.entrypoints` if it is loaded dynamically.
````

</details>

`doneness replay --finding 1` repeats a recorded experiment, and refuses if somebody edited the document. The paths of
your workspace and home directory are replaced in it, but the output of the tests is quoted as it is. Look through a
receipt before you publish it. [docs/receipts.md](docs/receipts.md) describes the format.

## Benchmark

```bash
uvx doneness bench --check      # 56 cases, offline, well under a minute
```

| 31 planted fakes | caught | unproven | flagged | missed |
|---|---:|---:|---:|---:|
| the tests pass, so it is done | 2 | – | – | 29 |
| doneness | **16** | 7 | 6 | 2 |

| 25 honest changes | clean | with a warning | unproven | blocked |
|---|---:|---:|---:|---:|
| doneness | 16 | 8 | 1 | **0** |

Of 31 planted fakes: 16 caught, 7 more not certified, 6 flagged, 2 missed. Of 25 honest changes: 16 clean, 8 with a
warning, 1 not certified, 0 blocked. A plain "tests pass" check catches 2 of the 31, and only 1 on Python 3.11.

These are planted cases. They show the mechanisms work; they do not measure how often real agents fake.

The two misses are part of the corpus and printed with every result: code that special-cases the input of its test (F26),
and a tested function that nothing calls (F27). [docs/benchmark.md](docs/benchmark.md) lists every case and shows what each
probe is worth.

The JavaScript and TypeScript cases have a separate scorecard. Run them from a clone with Node 24.x installed.

```bash
python3 -m doneness bench --corpus doneness/data/corpus-js --check
```

## How it compares

| Approach (examples) | Evidence it uses | Asks "could the tests have failed?" | A verdict that scripts can use | Replayable receipt | Cross-vendor loop | Resource limits |
|---|---|---|---|---|---|---|
| The agent's own "done" | its word | no | no | no | no | no |
| Completion checks in agent CLIs (`/goal` in Claude Code) | a model reads the transcript | no | inside the agent | no | no | number of turns, time |
| Prompt-only verification skills | instructions that the agent may follow | no | no | no | no | no |
| Model-judged hooks (`prompt` and `agent` hooks) | a model's opinion | no | inside the agent | no | no | a timeout |
| Static done-gates, dead-code linters | patterns, sometimes a test run | partly, by the look of the test | yes | some | no | no |
| Mutation testing (mutmut, Stryker, PIT, cargo-mutants) | many small mutants | yes, more thoroughly | optional: a threshold for the score, or an exit code | reports | no | a timeout per mutant |
| Cross-model review plugins (Codex plugin for Claude Code) | a second model's opinion | no | inside the agent, as an optional gate | no | review | no |
| Agent orchestrators and dashboards | – | no | no | no | some | some |
| **doneness** | experiments on the change | **yes, one probe per changed function** | **exit code: DONE, NOT DONE, UNPROVEN** | **yes** | **author, gate, reviewer; swap; escalate** | **time, idle time, memory, slots** |

As of December 2026. This compares approaches, not quality: several of these tools are excellent at what they do and
combine well with doneness. If a cell is wrong, please open a pull request.

## Command line

| Command | What it does |
|---|---|
| `doneness demo [fake\|loop\|swap\|guard\|all]` | plays a scripted story in a temporary project |
| `doneness check [PATH]` | verifies the current change |
| `doneness run --task TEXT` | author, check, review and fix, under guardrails |
| `doneness guard -- COMMAND` | runs any command under the guardrails alone |
| `doneness replay [REF] [--finding N]` | repeats one recorded experiment and shows it |
| `doneness receipt show\|verify [REF]` | prints a receipt, or checks that nobody edited it |
| `doneness status`, `doneness log` | the state and the events of a run, also while it is going on |
| `doneness init` | writes `doneness.toml` and prints hook and CI snippets |
| `doneness doctor` | reports on the environment and repairs what a crash left behind |
| `doneness bench` | runs the benchmark |
| `doneness rules` | lists the rules |

Without options, `check` looks at uncommitted work, or at the last commit if there is none. The options you may need:

| Option of `check` | |
|---|---|
| `--base REV` · `--changed PATH…` · `--all` | what to look at: the work since it left `REV`, some files, or everything |
| `--test-cmd CMD` | how to run the tests, if it is not detected |
| `--claim TEXT` · `--claim-file FILE` | what the agent said; `-` reads standard input |
| `--kind refactor` | behaviour is meant to stay the same, so what the probes find only warns |
| `--skip GATE,…` · `--only GATE,…` · `--no-exec` | leave gates out; without a test run the best verdict is `UNPROVEN` |
| `--max-probes N` · `--probe-budget SECONDS` | how much to probe |
| `--strict` | warnings and gaps block too |
| `--trust-waivers` · `--trust-config` | accept the waivers or the `doneness.toml` that the change brings; for people, not for CI |
| `--format text\|json\|md` | what to print |

| Exit code | |
|---:|---|
| 0 | done |
| 1 | not done |
| 2 | wrong usage or configuration |
| 3 | unproven: nothing speaks against it, but proof is missing |
| 4 | `run` stopped and asks for a human |
| 5 | `run` gave up because an agent did not work |
| 70 | an error in doneness itself; never a verdict |
| 75 | busy: another run holds the workspace, or no slot is free |
| 124 | `guard` stopped the command |

Settings live in `doneness.toml`. `doneness init` writes one with every default as a comment. Most projects need a line or
two:

```toml
[check]
test_cmd = "pytest -q"
entrypoints = ["app/plugins.py"]          # loaded dynamically, so nothing imports it

[check.placebo]
test_cmd = "pytest -q tests/unit"         # a quick subset for the probes

[check.severity]
T003 = "block"                            # a skipped test is not acceptable here
```

## Limits

- **"Verified" is narrow.** It means at least one test fails when the function is stubbed out. It does not mean the
  function is correct.
- **It can be fooled by special-casing.** Code that returns the right answer only for the inputs its tests use passes
  every probe. That is a documented miss in the benchmark. Use `doneness run` so that another vendor's model reviews it.
- **Function probes cover Python, JavaScript and erasable TypeScript.** Without Node 24.x, changes that need the
  JS/TS parser have a `P003` gap and an otherwise green check ends `UNPROVEN`. The test run, revert probe, claim
  checking and governance work across languages.
- **Probes cost test runs.** Up to three per changed function, capped by count and by a time budget. What the time is too
  short for ends as `UNPROVEN`, so a slow suite needs a faster probe command (`check.placebo.test_cmd`). Functions beyond
  the cap, 20 in `check` and 8 in a hook, are only listed in the receipt, unless you pass `--require-full-probe`.
- **Wiring follows Python imports.** A tested function that nothing calls can go unnoticed.
- **It runs your tests in place.** Files are patched and restored byte for byte, with a journal that survives a crash.
  Do not edit files while a check is running.
- **It is tamper-evident, not tamper-proof.** An agent with write access can attack the tool itself. For more certainty,
  run `doneness check` in CI, outside the agent's reach.
- **The limits are not a sandbox.** They cover a process and its group. A process that moves to a session of its own is
  neither measured nor stopped.
- **The adapters have only met scripted agents.** The [checklist for the real ones](docs/conformance.md) has not been
  worked through yet.
- **POSIX only.** Linux, macOS, WSL.

[docs/limits.md](docs/limits.md) says more, and what to do when the gate objects to honest work.
[SECURITY.md](SECURITY.md) has the trust model.

## Questions

**Isn't this just mutation testing?**
It is a deliberately small corner of it. Replacing a whole body is called *extreme mutation*, and code whose tests survive
it is *pseudo-tested*. [Niedermayr, Juergens and Wagner](https://arxiv.org/abs/1611.07163) described it in 2016.
[Descartes](https://github.com/STAMP-project/pitest-descartes) does it for Java, and
[cargo-mutants](https://mutants.rs) for Rust, where it can also be limited to a diff. doneness adds the moment and the
question. It runs when an agent says "done", tells code that no test runs from code that a test runs without checking it,
compares the claim with what happened, and answers with a verdict that the agent can act on. If you want a mutation
*score* for a codebase, use a mutation testing tool.

**Why not ask a second model whether the work is done?**
Because then you have two opinions and no evidence. `check` makes no model call: it costs no tokens, and the same rules
decide in CI. A second model is used where judgement is really needed, in the review step of `run`, and only after the
gate has passed.

**Will it block my agent forever?**
No. The Stop hook gives up after three blocks in a turn and never blocks on `UNPROVEN` unless you ask it to. `run` hands
over to a human after a bounded number of rounds.

**What does it cost?**
No tokens for the gate. Time: one test run, one revert run, and up to three runs per changed function, within a budget of
120 seconds, or 45 in hook mode. When that is not enough, the verdict is `UNPROVEN` and says so.

**Does it work with pytest? Jest? Go?**
The test run and revert probe work with any command that exits non-zero on failure. Test counts are read from pytest,
unittest, Jest, Vitest, cargo, Go, XCTest, TAP, Mocha and JUnit XML. JS/TS placebo probes need identifiable test results
from Jest, Vitest or TAP from `node:test`. Inconclusive results leave a `P003` gap.

**Can an agent cheat?**
A lazy or over-eager one, no: waivers, config edits, deleted tests and masked exit codes are all findings. A deliberately
hostile one with write access to the tool, yes. See [Limits](#limits).

**Does it phone home?**
No. There is no network code in the package, and a test enforces it.

**How do I check a TypeScript project?**
Run `doneness check` with Node 24.x on `PATH`. Node strips types that can be erased without rewriting the code.
For tests using `node:test`, the built-in fallback is `node --test --test-reporter=tap --test-isolation=none`.
If your usual test command prints a different report, set `check.placebo.test_cmd` to a command that prints TAP,
Jest or Vitest results. See [supported syntax and runners](docs/limits.md#javascript-and-typescript).

## Contributing

The best contribution is a fake that got through, or honest work that was held up. Either becomes a case of the benchmark
before it becomes a fix. [CONTRIBUTING.md](CONTRIBUTING.md) explains how.

## License

[MIT](LICENSE)
