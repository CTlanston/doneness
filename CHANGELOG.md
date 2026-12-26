# Changelog

Every release has the same three headings, because users ask two questions first: what does it catch now, and what does
it no longer complain about? Versions follow [Semantic Versioning](https://semver.org); while the major version is 0,
a minor release may add rules or raise a default severity.

## 0.2.0-dev [Unreleased]

### Catches more

- JavaScript and erasable TypeScript now get stub checks, test analysis and placebo probes. This includes anonymous
  default exports. A new method that throws “not implemented” leaves a `B001` gap.
- A missing parser or an inconclusive probe leaves a `P003` gap. Unsupported syntax and skipped function forms are
  reported as notes by default and become gaps with `--require-full-probe`.

### Complains less

- A conditional `assert.fail("message")` counts as a real assertion. Its literal message no longer triggers `T002`.

### Other

- JS/TS analysis uses Node 24.x. Probes can attribute results from Jest, Vitest and the TAP reporter of `node:test`.
  Run the separate benchmark with `doneness bench --corpus doneness/data/corpus-js --check` from a checkout.

## [0.1.0] - Unreleased

The first release.

### Catches more

- **Placebo probe.** The body of every changed Python function is replaced by a stub and the tests run again. If they
  still pass, the function is hollow (`P001`), unobserved (`P005`), checked on one side only (`P004`) or not executed
  at all (`P002`).
- **Revert probe.** The old code comes back, the new tests stay. If they pass, they do not test the change (`V001`,
  `V002`). It works for any language that has a test command.
- **Static rules** for stubs, wording that gives a stub away, tests that cannot fail, removed or skipped tests, and
  modules that nothing imports (`B001`–`B004`, `T001`–`T007`, `W001`, `W002`).
- **Test runs that prove nothing:** no test collected, every test skipped, or a failure hidden behind exit code 0
  (`X001`–`X005`).
- **Claims** that the evidence contradicts: "all tests pass" after a run that failed (`C001`). A test count that is too
  high, or a file that does not exist, is a warning (`C002`–`C004`).
- **Tampering with the gate** by a new waiver or an edit to its configuration (`G001`–`G003`), also in CI. Only a person
  can accept them, with `--trust-waivers` and `--trust-config`.
- **Probes that ran out of time.** What they did not get to is a gap (`P003`), so a slow suite or a slow machine ends as
  `UNPROVEN` and not as `DONE`.

### Complains less

- Three verdicts instead of two. Missing proof is `UNPROVEN`, with an exit code of its own, and never counts as a
  failure.
- Heuristics only warn. A finding blocks when it is an experiment, or a pattern without an innocent reading.
- An empty body blocks only in a plain function that is new or was emptied by the change (`B001`). An override, a null
  object, a function that a decorator registers, or a migration without a way back can be finished work, so there it is
  a warning. It is a gap if a method raises `NotImplementedError`, or had an implementation before the change. What was
  empty before is not held against the change.
- What was added to `main` after a branch left it is not held against the branch: `--base` compares with the merge base.
- A change to comments, docstrings and layout alone needs no test, unless somebody claims that work was done.
- A message can be corrected. If a sentence is held against an agent in the Stop hook, a message that takes it back is
  judged again, without a change to the files.
- Abstract methods, protocols, groups of Click commands, no-op hooks such as `close()` and functions that return `None`
  on purpose are recognised.
- Known friction is part of the benchmark: a helper that only logs is reported as unproven (case H15).

### Other

- `doneness run`: author, gate, a reviewer from another vendor, fix; roles swap when a blocker survives two fixes; a
  person is asked when that does not help either.
- `doneness guard`: any command under limits on time, idle time, memory and output, in a machine-wide slot.
- `doneness check --hook stop`: a Stop hook for Claude Code and Codex CLI.
- Receipts as JSON and Markdown, `doneness replay` for every recorded experiment, and a hash-chained ledger. A receipt
  that was edited is not replayed.
- `doneness demo`: four scripted stories, offline. `doneness bench`: 56 cases with known answers, of which it misses
  two, and says so.
- Adapters for Claude Code, Codex CLI and any agent that starts from a shell.

### Not in 0.1.0

- In 0.1.0, only Python had placebo probes and syntax-tree checks. JavaScript and TypeScript support starts in 0.2.
- Reachability between functions. A tested function that nothing calls goes unnoticed if its module is imported.
- Choosing the tests that a probe has to run. Every probe runs the whole probe command.
- Resuming an interrupted `run`, SARIF output, signed receipts, and Windows (WSL works).
- Results on real projects and with real agents. The benchmark consists of planted cases, and the checks of
  [docs/conformance.md](docs/conformance.md) against the real agent CLIs are done by hand before a release.
