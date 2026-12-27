# Contributing

The most useful contribution is a fake that got through, or honest work that was held up. You do not have to fix it:
open a *missed fake* or a *false alarm* with the receipt.

## Getting started

You need Python 3.11 or newer and git. For the JavaScript and TypeScript tests and benchmarks, put Node 24.x on
`PATH`. Set `DONENESS_REQUIRE_NODE=1` to make the test suite fail if Node 24.x is unavailable.

```bash
git clone https://github.com/CTlanston/doneness && cd doneness
python3 -m doneness demo
python3 -m unittest discover -s tests -t .                 # everything, about three minutes
python3 -m unittest discover -s tests/unit -t .            # about a minute and a half
python3 -m unittest tests.unit.test_gate_placebo           # one module
python3 -m doneness bench --check                          # Python
python3 -m doneness bench --corpus doneness/data/corpus-js --check  # JavaScript and TypeScript
```

The tests need no network and never start a real agent. They keep all state in temporary directories.

## A case before a fix

Every report of a missed fake or a false alarm becomes a case of the benchmark before it becomes a fix:

1. Add one file to `doneness/data/corpus/fakes/` or `doneness/data/corpus/honest/` for Python, or to
   `doneness/data/corpus-js/` for JavaScript and TypeScript.
   [docs/benchmark.md](docs/benchmark.md#adding-a-case) explains the format. Use invented code only.
2. Let it say what happens *today*. A missed fake goes in with `expect = "missed"`.
3. Fix the gate, and change the expectation in the same pull request.

The corpus is a record of what the gate can and cannot do. Never change an expectation only to make `bench --check`
pass. CI refuses a change to `doneness/gates/` or `doneness/langs/` that comes with neither a case nor a test.

## What a change must respect

1. **Evidence over claims.** No verdict follows from what an agent wrote about its work. A claim can only lose.
2. **Static gates accuse, execution gates convict.** A static rule may block only if the pattern has no innocent
   reading. Everything else is a warning.
3. **Missing proof is not failure.** It is a gap, and the verdict is `UNPROVEN`.
4. **`check` is deterministic and offline.** The same tree and config give the same findings. No model, no network. The
   one thing that depends on the machine is how far the probes get in their time, and what they miss is a gap.
5. **No dependencies.** The standard library only, at run time and in the tests.
6. **A crash is not a verdict.** Unexpected exceptions exit with 70.
7. **The workspace is left as it was found**, also after `kill -9`.
8. **Everything has a limit**, and the receipt says when one was hit.
9. **Vendor knowledge stays in the adapter defaults**, as lists of arguments in the config.

`tests/unit/test_selfcheck.py` enforces the ones that a machine can check.

## How to add something

**A rule.** Add it to the catalogue in `doneness/rules.py`: id, name, gate, severity, one sentence that says what it
means and one that says what to do. Emit it from the gate with `ctx.finding(...)`, and give it a `key` that does not
contain a line number, because that is what makes a fingerprint stable. Test at least two positives and two negatives,
and add a fake to the corpus together with its honest twin.

**A test runner.** Write a function in `doneness/testparse.py` that takes the output and returns counts, or `None` if it
does not recognise it, and add it to `_PARSERS`. Put real output into `tests/fixtures/runner_output/`: passing, failing,
none collected.

**A language.** `doneness/langs/base.py` is the interface: `index` describes the functions of a file as plain data,
`mutants` returns the replacement bodies. Register it in `doneness/langs/__init__.py`, give its extensions a tier of
their own in `doneness/scope.py`, and let the gates that need a syntax tree accept that tier. Patching, probing,
verdicts and receipts do not depend on the language. Gates never import a parser; that knowledge stays in `langs/`.

**An agent.** Try the [shell adapter](docs/adapters.md#any-other-agent) first; for most agents it is all it takes. A
built-in adapter makes sense when the output needs parsing. It builds a command line and reads the result, and it never
starts a process itself.

**A phrase that gives a stub away.** One line in `doneness/gates/tells.py`, with a counter-example in the test.

## Style

- Write for the reader. Comments say why, not what. Names are whole words.
- Lines have at most 120 characters. The code has to run on Python 3.11, so no newer syntax.
- Limits in timing tests are small, and the bounds they check are generous. CI machines are slow.
- Fixtures are txtar files, never `.py` files, so that no tool mistakes a planted fake for code of the project.
- Everything invented: `billing`, `greet`, `your-org`. No real names, addresses or repositories.

## Generated files

`python3 tools/gen_docs.py` writes `docs/rules.md` and the results in `docs/benchmark.md`. Run it after a change to a
rule, a gate or the corpus. The tests fail if it was forgotten.

## Releasing

1. Work through [docs/conformance.md](docs/conformance.md) and write the result down.
2. Set the version in `doneness/__init__.py`, and the version and date in `CHANGELOG.md`.
3. Push a tag such as `v0.1.0`. The workflow runs all tests, builds, and publishes after one approval.

A release may not lower the score of the benchmark without a line in the changelog that says which case changed and why.
A default severity is only raised in a minor release, and announced one release ahead.
