# Receipts

Every `check` writes a receipt, once as JSON and once as Markdown. It records what was judged, what was run and what
came out, so that nobody has to take the verdict on trust.

```bash
doneness receipt show                        # the latest one, as Markdown
doneness receipt show --format json          # the same as data
doneness receipt verify path/to/receipt.json # was it edited?
doneness replay --finding 1                  # run that experiment again and watch
```

A receipt can be named by path, by id (`rcpt_…`), by the id of a run (`run_…`), or not at all: then the latest is
taken.

## Replay

`replay` looks up one finding, applies the recorded stub or puts the old code back, runs the recorded command with its
output on your terminal, and restores the files. Exit code 0 means that the result was the same, 1 that it was not.
It refuses with exit code 2, before it runs anything, if the receipt does not match its digest, or if a file has changed
since the receipt was written, because that would be a different experiment.

Only experiments can be replayed: `P001`, `P002`, `P004`, `P005`, `V001` and `V002`.

`replay` runs a command that the receipt names, and the digest does not say who wrote it. Treat a receipt from somebody
you do not know like a script from somebody you do not know.

## The document

`doneness.receipt/v1`, shortened:

```json
{
  "schema": "doneness.receipt/v1",
  "id": "rcpt_20270112T091501Z_7f3a9c21",
  "created_at": "2027-01-12T09:15:02Z",
  "tool": {"name": "doneness", "version": "0.1.0", "python": "3.13.5", "platform": "linux"},
  "workspace": {"name": "billing", "git": {"head": "9f2c1e7a…", "branch": "main", "dirty": true}},
  "scope": {
    "kind": "diff", "resolution": "4b: uncommitted changes vs HEAD", "base": "9f2c1e7a…",
    "files": [{"path": "billing/parse.py", "status": "added", "role": "source", "lang": "python",
               "changed_lines": [[1, 27]], "sha256": "…"}],
    "functions": 4
  },
  "change_kind": {"value": "behavior", "source": "default"},
  "claim": {"source": "arg", "sha256": "…", "excerpt": "DONE: … All 4 tests pass.",
            "assertions": [{"rule": "C001", "text": "All 4 tests pass", "status": "confirmed"}]},
  "config": {"test_cmd": "python -m unittest discover -s tests -t .", "strict": false,
             "severity_overrides": {}, "source": "defaults", "sha256": "…"},
  "gates": [{"gate": "exec", "status": "pass", "duration_ms": 208, "skipped_reason": null, "error": null, "stats": {}}],
  "evidence": {
    "exec": {"cmd": "…", "exit_code": 0, "killed": null, "tests": {"runner": "unittest", "total": 4, "passed": 4}},
    "revert": {"base": "9f2c1e7a…", "reverted": ["billing/parse.py"], "exit_code": 1},
    "placebo": {
      "probes": [{
        "file": "billing/parse.py", "symbol": "parse_invoice", "line": 9, "kind": "value",
        "span": [231, 390], "file_sha256": "…",
        "runs": [{"mutant": "A", "replacement": "return None", "outcome": "survived", "exit_code": 0, "duration_ms": 198}],
        "result": "hollow", "named_in_tests": ["tests/test_parse.py"]
      }],
      "stats": {"candidates": 3, "probed": 3, "verified": 1, "hollow": 1, "untested": 1, "runs": 6}
    }
  },
  "findings": [{
    "rule": "P001", "gate": "placebo", "severity": "block",
    "file": "billing/parse.py", "line": 9, "symbol": "parse_invoice",
    "message": "tests still pass with the body of parse_invoice replaced by a stub",
    "evidence": {}, "fingerprint": "036856bd37d1fc20", "waived": false
  }],
  "summary": {"verdict": "NOT_DONE", "reasons": ["3 blocking findings", "2 gaps"],
              "block": 3, "gap": 2, "warn": 0, "info": 0, "waived": 0, "test_runs": 8, "duration_ms": 1662},
  "integrity": {"algo": "sha256", "digest": "…"}
}
```

- **Findings are numbered** in the order of the list, starting at 1. That number is what every rendering prints and what
  `replay --finding` takes. The fingerprint is stable: it does not change when other lines of the file move.
- **`verdict`** is `DONE`, `NOT_DONE` or `UNPROVEN`; `reasons` says why it is not `DONE`.
- **`change_kind`** is `behavior` or `refactor`. Its source is `default`, `explicit` if a flag or the config said it, or
  `same-code` if nothing but comments, docstrings or layout of source files changed and nobody made a claim.
- **`scope.base`** is the commit that the change was compared with. For `--base REV` that is the merge base with `REV`.
- **`scope.functions`** counts functions in scope, including those skipped by the probes. It is `null` if a source
  file needed for the count could not be indexed.
- **A statement in `claim.assertions`** is `confirmed`, `refuted` by a test run, `doubtful` if it does not fit what this
  check saw, or `unverifiable`.
- **There are no floats.** Times are in milliseconds and sizes in bytes or kilobytes, so the text of a receipt has one
  form and its hash is stable. `peak_rss_kb: 0` means unknown.
- **A skipped gate** has a `skipped_reason`, a broken one an `error`. Whatever the config relaxed is listed in
  `severity_overrides`.
- **`config.test_cmd`** is the template, **`evidence.exec.cmd`** what it stood for.

The names and types of these fields are a contract. A breaking change gets a new schema name.

## Integrity

`integrity.digest` is the SHA-256 of the receipt itself: canonical JSON (keys sorted, no spaces, UTF-8) with the digest
set to an empty string. `receipt verify` recomputes it and exits with 1 if it does not match.

That makes an edit evident. It does not say who wrote the receipt, and somebody who recomputes the digest can write
anything. If it matters who ran the check, run it in CI and use the receipt from there.

## What is left out

Receipts are made to be pasted into a pull request. The path of the workspace is replaced by `.`, that of the home
directory by `~`, and doneness adds no host name and no environment variable. That is all: other absolute paths stay as
they are. The claim, the test command and the last lines of the test output are included, so look at them first. A path
such as `/tmp/pytest-of-<your name>/` is a common surprise.

## Runs and ledgers

`doneness run` writes a record, `doneness.run/v1`, to `.doneness/runs/<id>/RUN.json`, and the same for people to
`RUN.md`. It lists every round with its steps, the check, the review and the decision, and it names every prompt, log
and receipt together with its hash. `receipt verify <run id>` checks all of them.

Events are appended to `ledger.jsonl` as they happen. Each line contains the hash of the line before it, so a line that
was changed or removed shows. `doneness log` prints them, and `doneness status` works while the run is still going on.
There is one ledger per run and one per workspace; the latter gets one line for each check and each run.
