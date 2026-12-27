# How it works

`doneness` answers one question: is this change done? It does not ask the agent, and it does not ask a model. It runs
experiments on the change and reports what happened.

```text
                 ┌────────────────────────── doneness check ──────────────────────────┐
  git diff ─────▶│ scope ─▶ static gates ──────────▶ execution gates ──────▶ verdict  │──▶ exit code
  claim text ───▶│          syntax · stubs · tells   exec (run the tests)             │──▶ receipt.json
  doneness.toml ▶│          tautology · wiring       revert probe                     │──▶ receipt.md
                 │          governance               placebo probe · claims           │──▶ ledger.jsonl
                 └────────────────────────────────────────────────────────────────────┘
```

`check` is that box. `run` puts two agents around it. `guard` is the supervisor that every process runs under, on its
own.

- [The verdict](#the-verdict)
- [Which change is judged](#which-change-is-judged)
- [The gates](#the-gates)
- [The placebo probe](#the-placebo-probe)
- [The revert probe](#the-revert-probe)
- [Changing files in place, safely](#changing-files-in-place-safely)
- [The loop](#the-loop)
- [Guardrails](#guardrails)
- [What is stored where](#what-is-stored-where)

## The verdict

Every gate produces findings. A finding has a rule, a severity and a place.

| Severity | Meaning | Effect |
|---|---|---|
| `block` | evidence that the claim is false | `NOT DONE`, exit code 1 |
| `gap` | proof is missing; nothing shows that the claim is false | `UNPROVEN`, exit code 3 |
| `warn` | suspicious; shown to people and to the reviewer agent | none |
| `info` | context | none |

No blocker and no gap means `DONE`, exit code 0. That requires a test command that ran and passed, and if it says how
many tests it executed, at least one. If a gate itself breaks, the best verdict is `UNPROVEN`. If doneness crashes, the
exit code is 70, which is not a verdict.

Two principles decide what may block:

1. **Static gates accuse, execution gates convict.** A finding blocks when it is an experiment that was carried out, or
   a pattern without an innocent reading. Every heuristic is a warning. So a new plain function without a body blocks,
   but an empty method does not: it may be an override that switches something off
   ([the details](limits.md#how-some-rules-decide)).
2. **A claim can only lose.** What the agent said is compared with what was observed. A confirmed claim adds nothing to
   the verdict, and no wording makes a check more lenient.

All 36 rules are listed in [rules.md](rules.md). Severities can be changed in `[check.severity]`, and every change is
recorded in the receipt.

## Which change is judged

The first line that applies wins. The choice is printed and stored in the receipt.

| | Given | What is judged |
|---|---|---|
| 1 | `--changed PATH…` | the listed files, whole; works without git |
| 2 | `--base REV`, or `check.base` in the config | the work tree, with untracked files, against the commit where it left `REV` |
| 3 | `--all` | every file of the project |
| 4a | no git, or no commit yet | every file |
| 4b | uncommitted work | the work tree against `HEAD` |
| 4c | a clean tree | the last commit |
| 4d | a clean tree with a single commit | every file |

A function is in scope when a changed line touches it, decorators included.

The commit where the work left `REV` is what git calls the merge base. What others have added to `REV` since then is not
part of the change, so a branch that is behind `main` is not blamed for it. If the two have no history in common, `REV`
itself is the base.

**The test command** is `--test-cmd`, then `check.test_cmd`, then what the project suggests: pytest, `unittest`,
`npm test`, `go test`, `cargo test`, `swift test`, `make test` or `node:test`, in that order. pytest is recognised by
its configuration, by a `conftest.py`, or by tests that import it or are bare functions. A test file importing
`node:test` selects `node --test --test-reporter=tap --test-isolation=none` if no earlier command matched. If there
is no test command, the finding is `X000`, a gap.

**Behaviour or refactoring.** A refactoring is supposed to pass its tests with and without itself, so `--kind refactor`
turns the experiment rules into warnings and notes. `check.kind` in the config does the same. A claim such as
"refactored the parser" or "and fixed a typo" has no effect, because an agent must not choose the lenient kind for
itself. A check that was lenient says so in its first line and in the receipt.

If only comments, docstrings or layout changed, the code can speak for itself: a Python file whose syntax tree is the
same as before, docstrings aside, does the same as before, and no test could notice the change. Such a change is judged
as a refactoring too, but only if nobody claims that work was done. A pull request that explains something needs no test.
An agent that ends its turn with a new comment and the words "fixed it" has shown nothing (`V002`).

The code cannot speak for the other files, though. If a test, a data file, a setting or a submodule changed as well, the
change is not judged as a refactoring, and the receipt names the files that no gate looked into.

## The gates

They run in this order. A gate that does not apply is skipped, and the receipt says why.

| Gate | Evidence | Question |
|---|---|---|
| `syntax` | static | Can the file be parsed? |
| `stubs` | static | Does a changed function have a body? |
| `tells` | static | Does the wording give a stub away? ("in a real implementation…") |
| `tautology` | static | Could this test fail at all? Was a test removed, skipped or silenced? |
| `wiring` | static | Does anything import the changed module? |
| `governance` | static | Does the change weaken the gate that judges it? |
| `exec` | run | Do the tests pass, and did any run? |
| `revert` | experiment | Do the tests notice when the old code comes back? |
| `placebo` | experiment | Do the tests notice when a function is replaced by a stub? |
| `claims` | comparison | Did what the agent said happen? |

The `syntax` and `wiring` gates cover Python. The `stubs`, `tautology` and `placebo` gates also cover
[JavaScript and erasable TypeScript](limits.md#javascript-and-typescript). The `tells`, `governance`, `exec`,
`revert` and `claims` gates work for any language.

The number of tests is read from the output of the runner: pytest, unittest, Jest, Vitest, cargo, Go, XCTest and Swift
Testing, TAP and node:test, Mocha, or a JUnit XML file. That is how a failure behind `|| true` is found, and an empty
test run that exits with 0.

## The placebo probe

The probe replaces the body of one changed function, runs the tests, and puts the file back. The signature, the
docstring and the decorators stay as they are. These are the Python replacements.

| Stub | `return` a value | returns nothing | generator |
|---|---|---|---|
| A, hollow | `return None` | `return None` | `return; yield` |
| C, raise | raises an exception that no `except Exception` can catch | the same | the same, as a generator |
| B, sentinel | returns an object that equals nothing | – | yields such an object |

In JS/TS, A returns `void 0` for a value or returns immediately for a procedure. C throws a unique marker that
the runner must report to confirm the failure. B returns or yields a sentinel object. Inconclusive results stop
the probe with a `P003` gap. The following outcomes assume the test run can be attributed to the probe.

```text
run A   tests fail   → verified                                              1 run
        tests pass   → run C   tests pass   → no test executes it    P002    2 runs
                               tests fail   → run B
                                              tests fail   → one-sided       P004    3 runs
                                              tests pass   → hollow          P001    3 runs
                                                             or P005, when no test names the function
```

Each stub rules out one excuse:

- **A** asks whether the tests can tell the function from one that does nothing.
- **C** checks whether a test notices the exception. In Python the exception bypasses `except Exception`. In JS/TS
  a catch block can swallow the marker, so `P002` can also mean the function ran and its caller hid the exception.
- **B** guards against a coincidence. A test that rightly expects `None` survives A. Only a function whose tests survive
  two very different stubs is called hollow.

A test that names a function, runs it and still cannot fail on it is theatre, and that blocks (`P001`). A helper that
only runs along with other code is unproven, and that is a gap (`P005`).

Not probed: functions that are stubs already, abstract methods and overloads, `__repr__` and its like
(`check.placebo.exclude_names`), files matched by `check.placebo.exclude`, and functions with a waiver for `P001`. The
largest bodies come first, until `max_functions` or `budget_s` is reached. The rest is listed as `P003`: as a note when
the number of functions was the limit, and as a gap when the time was. How much fits into the time depends on the
machine, and that must not decide between `DONE` and "nobody has looked".

"Verified" has a narrow meaning: at least one test fails when the body is removed. It does not mean that the function is
correct.

The idea is called *extreme mutation*, and code whose tests survive it is *pseudo-tested*. Niedermayr, Juergens and
Wagner described it in [Will my tests tell me if I break this code?](https://arxiv.org/abs/1611.07163) (2016).

## The revert probe

One extra test run for the whole change, in any language. Every changed source file goes back to its base version,
added files disappear, deleted ones return, and the test files stay as they are. If the tests still pass, they do not
test the change:

- `V001`, blocking, when the change adds or edits tests;
- `V002`, a gap, when it does not.

For a refactoring this is what one hopes for, so there `V001` is a warning and `V002` a note.

If the source files differ only in comments, docstrings or layout, the probe takes nothing away, and no test can notice.
Unless somebody claims that work was done, this is not held against tests that came with the change: it is `V002`, too.

A new test usually imports something that did not exist before, so it fails with the old code for a trivial reason. The
placebo probe covers that case.

## Changing files in place, safely

Probes edit the real files instead of a copy. A copy would not see editable installs, virtual environments or generated
files, and a probe that tests the wrong copy reports survivors that are not real. So the edit follows a contract, and
each line of it has a test:

1. **Journal first.** Paths, modes, hashes and the original bytes are on disk, synced, before anything is changed.
2. **Always restore.** After success, an exception, Ctrl-C or `SIGTERM`, every file is written back and its hash
   verified.
3. **Recover from a crash.** After `kill -9`, the next doneness command finds the journal and restores the files first.
4. **Never overwrite somebody else.** If another program wrote to a patched file meanwhile, its version stays. The
   original is saved next to it as `*.doneness-orig`, and the gate reports an error.
5. **Leave links alone.** A symbolic link is never patched.
6. **No stale caches.** Every run gets an empty Python bytecode cache. A restored file of equal length never carries the
   same second as the stub it replaces.

The content and the mode of a file come back; its modification time is new. That is on purpose: a build tool that saw
the stub has to build again.

The ordinary test run and the probes get the same environment, and no variable mentions doneness, so nothing changes by
accident because of a probe. A test suite that wants to know can find out: probes add `-f` or `-x` to the command where
the runner has it, and `journal.json` exists while a file is patched.

## The loop

`doneness run` needs a task, an author and a reviewer.

```text
                        ┌──────────────────────────── doneness run ────────────────────────────┐
                        │                                                                       │
 task ──▶ AUTHOR step ──┼─▶ CHECK ──DONE──▶ REVIEW step (other vendor) ──approve──▶ DONE        │
            ▲           │     │                    │                                            │
            │           │     │ NOT DONE /         │ reject                                     │
            │           │     │ fixable gaps       │                                            │
            └───────────┼─────┴──── DECIDE ◀───────┘                                            │
        fix, or swap    │              └─ same blocker survives 2 fixes ─▶ SWAP roles           │
        roles and fix   │              └─ still stuck / out of rounds   ─▶ ESCALATED            │
                        └───────────────────────────────────────────────────────────────────────┘
```

- **The gate comes first.** A reviewer only sees a change that passed it, so it can spend its judgement on what an
  experiment cannot decide: does the change do what the task asked, and does it special-case its own tests?
- **The reviewer comes from another vendor.** Two models of one family tend to share blind spots. One vendor in both
  roles needs `--allow-same-family`.
- **The reviewer never sees the author's message.** It gets the task, the change and the evidence, not the pitch.
- **The reviewer may not write.** If the workspace changes during a review, the run stops.
- **Open items go back word for word**, each with its hint. An item keeps its identity when lines move.
- **The swap rule.** When a blocker survives two fixes by the same author (`swap_after`), or an author changes nothing,
  the two agents exchange roles. The new author is told that another agent tried and did not succeed.
- **It always ends.** If the swap does not help either, or rounds or time run out, the run stops as `ESCALATED` (exit
  code 4) with a one-screen brief: what is open, who tried what, and where the receipts are.
- **Fewer tests than in the last round** block (`R001`). A failure cannot be solved by removing the test.

Nothing is committed. The result is in the work tree, the record in `.doneness/runs/<id>/RUN.md`.

## Guardrails

Every process that doneness starts, agent or test run, leads its own process group and is watched.

| Limit | Default | Applies to | When it is hit |
|---|---|---|---|
| wall time | 30 min | an agent's step | killed, tried once more |
| idle time | 10 min | an agent's step | killed, tried once more |
| memory of the whole group | 4 GB | everything | killed |
| free memory of the machine | 1 GB | everything | waits up to 60 s, then fails; killed while running |
| stored output, per stream | 64 MB | everything | the rest is read and dropped |
| test command | 10 min | the test run | `X001` |
| probe | 4 × the normal run + 10 s, at least 15 s | the probes | counts as noticed |
| placebo probes | 20 functions | one check | the rest is noted (`P003`) |
| time for them | 120 s, in a hook 45 s | one check | the rest is a gap (`P003`), so the verdict is `UNPROVEN` |
| rounds, swaps, time | 6, 1, 90 min | one run | `ESCALATED` |
| runs at once | 2 per machine | `run`, `guard` | waits up to 10 min, then exit code 75 |
| checks at once | 1 per workspace | `check`, `run`, `replay` | exit code 75 |

- **Idle means no output and no CPU time.** An agent that waits for a long test run prints nothing, but its process
  group is busy, so it is left alone. A process that waits on a dead connection is neither.
- **The group is killed, not the process.** First `SIGTERM`, then `SIGKILL`, and a last sweep for whatever the process
  left behind.
- **A process can leave the group** by starting a session of its own, as daemons do. Then it is neither measured nor
  killed. It cannot hold up the limits, though: two seconds after the group has ended, doneness stops listening, even if
  such a process is still printing.
- **Memory is sampled** every half second, so it is a cap and not a hard limit. A fast allocation can overshoot it.
- **Locks belong to the kernel.** They disappear with their holder, so there is no stale lock to clean up.

`doneness guard -- COMMAND` runs any command this way, without the rest of the tool. It exits with the command's own
code, or with 124 when it stopped the command.

## What is stored where

```text
<workspace>/doneness.toml        optional; written by a person, read once per command
<workspace>/.doneness/           all state; ignores itself in git
  receipts/<id>.json, .md        one pair per check
  runs/<id>/RUN.json, RUN.md     one record per run, with its prompts, logs, receipts and ledger
  ledger.jsonl                   one line per check and per run, each with the hash of the line before
  hook_state.json                the commit up to which a Stop hook has judged the work, and its last answer
  journal.json, backup/          only while files are patched
~/.doneness/slots/               the machine-wide run slots; DONENESS_HOME moves them
```

`doneness doctor` reports on all of this, and repairs what a crash left behind.
