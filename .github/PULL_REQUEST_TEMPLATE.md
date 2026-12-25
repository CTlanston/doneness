## What changes, and why

<!-- One or two sentences. Link the issue if there is one. -->

## Evidence

<!-- The summary of `python3 -m doneness check`, or the reason why it does not apply. -->

- [ ] `python3 -m unittest discover -s tests -t .` passes.
- [ ] A change to a gate or to language support comes with a corpus case or a test.
- [ ] `python3 -m doneness bench --check` reports every case as expected. If an expectation changed, this text says why.
- [ ] `python3 tools/gen_docs.py` was run after a change to a rule or to the corpus.
- [ ] `CHANGELOG.md` has a line under *Catches more*, *Complains less* or *Other*.
