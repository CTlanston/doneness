# Conformance with the real agents

The test suite never starts a real agent. It uses scripted ones and fake binaries, so it cannot tell whether a new
version of an agent has renamed a flag or changed its output. This checklist can. It is worked through by hand before
every release, with the versions and the date written down below.

| # | Check | It passes when |
|---:|---|---|
| 1 | `doneness doctor` | both agents are found and their versions printed |
| 2 | Claude Code as the author of a toy task | the step ends, `final.md` holds the last message, and output arrived during the run |
| 3 | Claude Code as the reviewer | there is a readable `doneness-review` block, and the workspace is unchanged |
| 4 | Codex CLI as the author | files in the workspace were edited, and `final.md` was written |
| 5 | Codex CLI as the reviewer | the read-only sandbox held: the workspace is unchanged |
| 6 | `doneness run` with one as author and the other as reviewer, on the task of the `fake` demo | it ends in `DONE` or `ESCALATED`, and `receipt verify` accepts the record |
| 7 | The same with the roles exchanged | the same |
| 8 | The Stop hook in each agent, on a planted fake | the agent is held back and gets the findings as its next instruction |
| 9 | The Stop hook after a clean turn, and after a turn that only answered a question | the agent stops without a visible delay |
| 10 | The Stop hook, three blocks in a row | the fourth stop is allowed, and the agent's own cap was not reached first |
| 11 | An idle limit that hits while the agent waits for a tool | no process of the group is left |
| 12 | Each agent during one long tool call | it is not mistaken for idle with the default limit of 600 s |

A failure is fixed in the default settings of the adapter, not in the loop, and noted here.

## Results

| Date | doneness | Claude Code | Codex CLI | Result |
|---|---|---|---|---|
| – | 0.1.0 | – | – | **Not run yet.** The flags were compared with the `--help` output of Claude Code 2.1.356 and Codex CLI 0.180.0. |

## A project to try it on

The project of the demo will do. This is check 6:

```bash
doneness demo --no-pace                 # prints the path of its workspace
cd /tmp/doneness-demo-…                 # that path
git stash --include-untracked           # put away what the scripted agent wrote
doneness run --task "Add invoice parsing with tax, and a CSV export, to the billing package." \
             --author claude --reviewer codex
doneness status
doneness receipt verify
```
