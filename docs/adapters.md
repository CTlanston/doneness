# Agents

`doneness run` starts agents as ordinary processes. An adapter knows how to build the command line and where to find the
last message. It never starts anything itself: every agent goes through the same supervisor, under the same limits.

```bash
doneness run --task "Add CSV export" --author claude --reviewer codex
doneness run --task-file task.md --author codex --reviewer claude:MODEL
```

What follows the colon is passed on as the model. The defaults can be set in `doneness.toml`:

```toml
[run]
author = "codex"
reviewer = "claude"
```

The author and the reviewer must come from different vendors, which is what `family` in the tables below is for.
`--allow-same-family` lifts that, `--no-review` leaves the reviewer out.

## Claude Code and Codex CLI

These are the defaults. Repeat a key in your own `doneness.toml` to change it.

```toml
[adapters.claude]
type          = "claude"
family        = "anthropic"
cmd           = "claude"
model         = ""
base_args     = ["-p", "--output-format", "stream-json", "--verbose"]
author_args   = ["--permission-mode", "acceptEdits"]
reviewer_args = ["--permission-mode", "plan"]

[adapters.codex]
type          = "codex"
family        = "openai"
cmd           = "codex"
model         = ""
base_args     = ["exec", "--color", "never"]
author_args   = ["--sandbox", "workspace-write"]
reviewer_args = ["--sandbox", "read-only"]
```

**Permissions are yours to decide.** With these defaults Claude Code may edit files, but it is not allowed to run shell
commands without asking, and in a run nobody is there to answer. If the author should run the tests itself, allow that
command in `author_args` or in the agent's own settings. doneness adds no flag that skips a permission check, and a test
makes sure of it.

**Keep the output streaming.** An agent that prints nothing until it is finished looks idle. That is why Claude Code runs
with `stream-json`.

If a new version of one of these tools renames a flag, change the list here. No release of doneness is needed.

## Any other agent

Describe it as a shell command:

```toml
[adapters.local]
type         = "shell"
family       = "local"         # required; decides whether a reviewer is independent
cmd          = "my-agent --prompt-file {prompt_file} --dir {workspace}"
reviewer_cmd = ""              # a different command for reviews, if needed
stdin        = true            # also send the prompt to standard input
final        = "stdout"        # or "file": the last message is in {final_file}
```

```bash
doneness run --task "Add CSV export" --author local --reviewer codex
```

`{prompt_file}`, `{workspace}`, `{final_file}`, `{role}`, `{round}`, `{model}` and `{python}` are replaced by quoted
values. The agent has succeeded when it exits with 0 and its last message is not empty.

What an agent must do:

- work in the current directory, and exit when it is finished;
- as an author, end with a line such as `DONE: added export_csv() with two tests`; the claim is checked against the run;
- as a reviewer, change nothing and finish with one fenced block. The prompt explains the format:

````text
```doneness-review
{"verdict": "reject",
 "blockers": [{"id": "negative-amounts", "file": "billing/parse.py", "summary": "Negative amounts are accepted.",
               "evidence": "parse_invoice('x -5') returns ('x', -5.0)"}],
 "resolved": []}
```
````

Every agent gets `DONENESS_RUN_ID`, `DONENESS_ROLE` and `DONENESS_ROUND` in its environment. A Stop hook that finds the
first one stays out of the way, because the loop does the checking.

## Scripted agents

The demo and the tests use agents that follow a script. They are real processes, so limits, retries and kills are
exercised for real, without a model. A scenario is one [txtar](https://pkg.go.dev/golang.org/x/tools/txtar) file:

```text
-- scenario.json --
{"schema": "doneness.scenario/v1",
 "name": "small",
 "task": "Say hi.",
 "test_cmd": "sh tests/run.sh",
 "defaults": {"author": "mock:a", "reviewer": "mock:b"},
 "agents": {
   "a": {"family": "mock-a", "author": [{"apply": "first", "say": "DONE: It says hi."}]},
   "b": {"family": "mock-b", "reviewer": [{"review": {"verdict": "approve", "blockers": [], "resolved": []}}]}}}
-- first/greet.sh --
echo hi
```

`doneness run --scenario FILE` plays it in the current project. Each entry of a list is one turn; the last one repeats.
Besides `apply`, `delete`, `say` and `review`, a turn can misbehave: `exit`, `sleep_s`, `hang`, `spin`, `hog_mb`,
`spam_mb`, `children`, `ignore_sigterm` and `garbage`. The four stories in `doneness/data/scenarios/` are good examples.
