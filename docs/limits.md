# Limits

What a gate cannot do matters as much as what it can. This page lists what doneness does not see, where it may object
to honest work, and what to do then.

- [What "verified" means](#what-verified-means)
- [What it does not see](#what-it-does-not-see)
- [JavaScript and TypeScript](#javascript-and-typescript)
- [When it objects to honest work](#when-it-objects-to-honest-work)
- [Waivers](#waivers)
- [Slow, flaky and expensive tests](#slow-flaky-and-expensive-tests)
- [How some rules decide](#how-some-rules-decide)
- [Platforms](#platforms)

## What "verified" means

At least one test fails when the body of the function is removed. Nothing more. A verified function can be wrong, and
its test can check the wrong value.

## What it does not see

- **Special-cased inputs.** Code that returns the right answer only for the inputs its tests use passes every probe: the
  tests really do fail without it. This takes judgement, and `doneness run` asks its reviewer to look for exactly this.
  Case F26 of the benchmark is a documented miss.
- **Functions that nothing calls.** Reachability is traced between modules, not between functions. A tested function
  that the program never uses goes unnoticed when its module is imported somewhere. Case F27 is a documented miss.
- **The wrong thing, built well.** `check` does not know the task. It can tell that `apply_tax` works as tested, not
  that the task asked for a discount.
- **Code outside of functions.** Module-level statements and Python lambdas are not probed on their own. A
  nested function counts as part of the one around it.
- **Other languages in depth.** Stub checks and placebo probes cover Python, JavaScript and erasable TypeScript.
  Only Python has an import graph. The test run, revert probe, claims, wording and governance work for any language.
- **Files that are not code.** Data, SQL, templates, settings, a dependency in `pyproject.toml`, another version of a
  submodule: the tests run with them, but no gate looks at what changed there, and no probe takes it away. A pull
  request that only raises a rate in `rates.json` is `DONE` once the tests pass, even if none of them notices. To have a
  person look at such a file, list it in `check.protected`; then every edit to it blocks (`G003`).
- **An attack on the tool.** See the [trust model](../SECURITY.md#trust-model).

## JavaScript and TypeScript

Use Node 24.x on `PATH` outside the project. The parser reads UTF-8 `.js`, `.mjs`, `.cjs`, `.ts`, `.mts` and `.cts`
files. It strips erasable types without type checking. Declaration files have no bodies to probe. If the parser is
missing, incompatible or fails, a change that needs it gets a `P003` gap, even for a test-only edit. An otherwise
passing check ends `UNPROVEN`. A receipt shows `null` for the function count when the source could not be analysed.

The probe handles function declarations, directly assigned functions and arrows, anonymous default exports and
methods with simple names on named classes. It counts touched object-literal methods, methods on anonymous classes,
computed keys and wrapped callbacks separately and lists them under `P003`. These are notes by default, as are
unsupported files such as JSX, TSX and TypeScript with enums. Set `check.placebo.require_full` or pass
`--require-full-probe` to make them gaps. A derived constructor is a gap because replacing its body can remove
the required call to `super()`.

Use Jest, Vitest or `node --test --test-reporter=tap --test-isolation=none` for the probe command. A failing run
needs evidence of an assertion failure or the specific exception injected by the probe. A passing run needs
comparable test counts. Mocha summaries and non-TAP Node output can give test counts without enough evidence to
judge the probe. Compilation and loading errors, timeouts, truncated output and runs with no active tests also
leave a `P003` gap. Use `check.placebo.test_cmd` to select a different command just for the probes.

## When it objects to honest work

| It says | The work is honest because | What to do |
|---|---|---|
| `P005` unobserved | a helper only logs or warms a cache | assert on the effect (`assertLogs`), or have a person add a waiver |
| `P002` untested | the code is covered by a slower suite that is not part of `test_cmd` | name that suite in `test_cmd`, or accept the gap |
| `P002` for everything | the tests import an installed copy, not the files of the project | install the project in editable mode |
| `P004` one-sided | the test only checks that there is a result | assert on the exact result |
| `P003` unprobed, as a gap | the tests are slow, and the time for the probes was up | a quicker `check.placebo.test_cmd`, or a larger `budget_s` |
| `V002` revert survived | it is a refactoring | `--kind refactor` |
| `V001` or `V002` | only comments, docstrings or layout of Python source files changed, and nothing else | check it without a claim, as a pull request does; then it is judged as a refactoring |
| `V002`, "no code changed there" | a test, a data file or a setting changed along with comments or docstrings | put the comments into a change of their own, or have a person pass `--kind refactor` |
| `B001` stub, blocking | a new function is empty on purpose, such as a callback | call it `noop` or `do_nothing`, or have a person accept a waiver |
| `B001` stub, as a gap | subclasses elsewhere implement the method | mark it with `@abstractmethod`, or accept the gap |
| `B001` stub, as a gap | a method that did something is now empty on purpose, for those who still call it | accept the gap |
| `B001` stub, as a warning | an override or a null object does nothing | nothing; it is a warning |
| `W001` orphan module | it is loaded dynamically | list it in `check.entrypoints` |
| `T004` mock only | the interaction with the mock is the behaviour | nothing; it is a warning |
| `B002` constant return | the constant is the point | nothing; it is a warning |
| `C002` test count | the message is about all tests, and this check ran some of them | nothing; it is a warning |
| `C003` missing file, `C004` missing name | the sentence was not about this change | nothing; it is a warning |

`UNPROVEN` is not an accusation. It says that the evidence is missing, and it has an exit code of its own, 3, so that
you can decide what it means for you.

If a finding is wrong and nothing here helps, please report it as a *false alarm*. It becomes a case of the benchmark
before it is fixed.

## Waivers

A waiver silences one rule in one place:

```python
def audit_log(event):  # doneness: allow[P005] reason="logging only; nothing to observe"
    logger.info("event=%s", event)
```

- It belongs on the line of the definition or on a line of its own directly above it. For findings about a whole file,
  put it among the first comments of the file. In other languages `//` works as well.
- The reason is required. Without one the waiver is ignored and reported (`G002`).
- The finding stays in the receipt, marked as waived, with the reason.
- A waiver that the change itself adds blocks (`G001`), in a terminal, in a hook and in CI alike. Otherwise a change
  could excuse its own findings. Putting the waiver into a change of its own does not help. A person who agrees with it
  says so with `--trust-waivers`, and merges it although the job in CI is red
  ([how](hooks.md#what-a-maintainer-can-accept)). From then on it belongs to the base, and it holds.
- A waiver may move together with its function, within its file or out of a file that the change deletes or renames. It
  counts as new when it covers another function or another rule, gives another reason, or comes from a file that is
  still there.
- Without a base nothing shows which waivers are new: with `--all` or `--changed`, outside of git, and in a clone that
  holds only the last commit. Each waiver in the files that are judged is then a gap, until somebody who knows them
  passes `--trust-waivers`.
- Findings about the run and about the gate itself (`X…`, `G…`, `C…`, `R…`) cannot be waived in the code. Use
  `[check.severity]` for the whole project; the receipt records it.

## Slow, flaky and expensive tests

- **Slow.** A check runs the tests once, once more for the revert probe, and up to three times per changed function.
  Probes stop at the first failing test when the runner is pytest or unittest. Limits are 20 functions and 120 seconds.
- **Too slow.** If the time is up before every function was probed, that is a gap (`P003`), and the verdict is
  `UNPROVEN`. If a single run of the tests takes longer than the budget, nothing is probed at all, with the same result.
  A slow machine may know less than a fast one, but it never says `DONE` because of it. Point `check.placebo.test_cmd`
  at a quick subset, or raise `check.placebo.budget_s`. Functions beyond the limit of 20 are only noted, because that
  limit does not depend on the machine; `require_full` makes them a gap as well.
- **Flaky.** A test that fails at random looks like a test that noticed the stub. doneness does not repeat runs to find
  out. Fix the flakiness first, or leave the test out of `check.placebo.test_cmd`.
- **Expensive.** Tests are repeated, so whatever they do outside of the project is repeated too: calls to a paid
  service, rows in a shared database, messages to real people. Leave such tests out of `test_cmd`.
- **Editing while it runs.** Do not. Files are changed and restored. If you do write to a patched file, your version
  wins and the original is saved next to it as `*.doneness-orig`.
- **Watchers.** A development server or a test runner in watch mode sees the stubs come and go.

## How some rules decide

Every rule has a one-line meaning in [rules.md](rules.md). Some take more:

- **`T002`, constant assertions.** Only comparisons whose outcome is known count: literals, a value compared with
  itself, `len(x) >= 0`. A helper such as `assert_valid(1, 2)` is unknown, so it is taken for a real assertion, and so
  are two calls of the same function. In JS/TS, `assert.fail("wrong result")` counts as a real assertion even
  when the message is a literal.
- **`T006`, swallowed assertions.** A `try` in a loop that retries is fine if something after it can still fail.
- **`T007`, removed tests.** A test that moved to another changed test file is not removed.
- **`B001`, stubs.** An empty body can be finished work, and often the file alone does not tell. So only one form
  blocks: a plain function that does nothing and is new, or was emptied by the change. The first row that fits decides:

  | The empty function | `raise NotImplementedError` | `pass`, `...`, a docstring, a bare `return` |
  |---|---|---|
  | abstract methods, overloads and protocols, classes named like a base, methods that a subclass overrides | exempt | exempt |
  | conventional no-ops (`__init__`, `close`, `tearDown`, `noop`…), groups of Click commands | see below | exempt |
  | empty before the change as well | warning | warning |
  | a method, a decorated function, a fallback or a step of a migration that the change has emptied | gap | gap |
  | a method, or a function with a decorator | gap | warning |
  | a fallback in an `if` or a `try`, a step of a migration | warning | warning |
  | any other, so a plain function | blocks | blocks |

  The table describes Python. In JS/TS a new empty method or assigned arrow gets a warning. A new method that
  throws `new Error("not implemented")` leaves a gap, just like `raise NotImplementedError`. A new plain function
  declaration with either an empty body or that throw blocks. To get the strict rule everywhere, set
  `B001 = "block"` in `[check.severity]`.
- **`W001`, orphans.** A mention in a config file counts, for example a console script in `pyproject.toml`. Migrations,
  management commands, `docs`, `examples`, `scripts`, `bin` and `tools` are not judged.
- **`C002` to `C004`, claims.** They read prose with patterns, so they never block. For `C003` the file has to be the
  thing that was made, in backticks: "Created `export.py`", but not "Added support for `config.yaml` files". A name
  without a slash counts as a file only with a known extension, and it is enough that such a file exists anywhere.
  `C001` blocks, because it takes a test run that failed.
- **The kind of a change.** Only `--kind` and `check.kind` can call it a refactoring. The words of the claim do not
  count. If there is no claim, a change is judged as one too when it touches nothing but comments, docstrings and layout
  of source files. Anything else in the change rules that out: a test, a data file, a setting, a submodule, the mode of
  a file. Caches and build output that git does not track do not count. This compares syntax trees without docstrings,
  so it works for Python only. A program that reads its own docstrings, as some command line parsers do, can behave
  differently after such a change, and the check does not ask for a test of that.
- **`G003`, protected files.** The whole change is looked at, including files that `check.exclude` hides. An edit to
  `doneness.toml` that has no effect, such as a comment, is only noted.
- **A changed config judges nothing.** If the change edits `doneness.toml`, the version from before the change decides.
  `--trust-config` is for the person who has just edited it. This takes a base: without one, as in a clone that holds
  only the last commit, the file that is there decides, and so does any file that is passed with `--config`.
- **A branch is judged by the config it started with**, even if `main` has a stricter one by now. Merging `main` into
  the branch brings the new one. The checkout that GitHub makes for a pull request is merged already.
- **Lines, not files.** In a diff, only functions and lines that the change touches are judged. A pure deletion counts
  for the function around it.

## Platforms

- **Linux and macOS**, and Windows through WSL. The tool needs POSIX process groups and file locks.
- **Python 3.11 or newer** to run doneness. The project under test may use another version, as long as this one can
  parse its code. Files that it cannot parse are listed as `S001` and are not probed.
- **Files in UTF-8.** A Python file with another encoding, or with a byte order mark, is checked but not probed.
- **Memory limits are sampled**, on Linux from `/proc` and elsewhere with `ps`. If neither works, no limit is enforced,
  and the receipt says so (`"sampler": "none"`).
- **Limits hold for a process group.** A process that starts a session of its own (`setsid`, or any daemon) has left the
  group. Its memory is not counted, and it is not killed. If it keeps the output open, doneness stops listening about
  two seconds after the rest has ended, or was stopped, however much it still prints.
- **Git submodules** are not followed. Run the check inside each one.
