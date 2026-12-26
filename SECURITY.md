# Security

## Reporting a problem

Please use **Report a vulnerability** on the Security tab of the repository, not a public issue. Only the latest release
is supported.

What counts:

- a file of the workspace that is not restored after a probe, a crash or an interruption;
- a process that outlives its limits although it stayed in the process group it was started in;
- a receipt that still names the path of the workspace or the home directory, or a host name or environment variable
  that doneness itself put there;
- an edited receipt or ledger that `doneness receipt verify` accepts, other than one whose hashes were all recomputed;
- anything that makes `doneness` run a command it was not asked to run.

A fake that got past the gate is not a vulnerability. It is a *missed fake* and has its own issue template.

## Trust model

**What it defends against.** The common case: an agent that is hasty, over-confident or aiming for a green tick. Not one
that attacks the gate.

**What makes gaming expensive.**

- A waiver that the change adds blocks (`G001`), whoever runs the check. If there is no base to compare with, as with
  `--all` or in a shallow clone, a waiver may be new, and the verdict is `UNPROVEN` at best. A person accepts waivers
  with `--trust-waivers`; no hook and no CI recipe sets that flag.
- An edit to `doneness.toml` or another protected file blocks (`G003`), and a change is judged by the configuration
  that existed before it. That takes a base to compare with. Without one, as in a clone that holds only the last commit,
  the `doneness.toml` that is there applies, and nothing tells you that it is new. A file that is passed with `--config`
  always applies, so keep it where the agent cannot write. The published recipe for CI fetches the whole history.
- What the agent says never improves the verdict. Calling the change a refactoring or a typo has no effect; only
  `--kind` and the configuration can say so. A change of nothing but comments, docstrings and layout of source files is
  judged as a refactoring when there is no claim, and strictly when there is one.
- Removed tests are findings (`T007`, and `R001` in a run).
- Nothing announces a probe. The probes and the ordinary test run get the same environment, and no variable mentions
  doneness.
- Receipts carry a digest, and the ledger is a hash chain.

**What it does not defend against.** An agent with write access that deliberately rewrites `.doneness/` or the tool
itself. The hash chain shows careless edits; it is not a signature, and whoever recomputes all of it leaves no trace.
For more certainty, run `doneness check` in CI, outside the agent's reach.

Nor against a test suite that sets out to recognise the probes. It can: the runner gets `-f` or `-x` as well,
`.doneness/journal.json` exists while a file is patched, and the patched file itself can be read. No honest test looks
there.

**What it cannot see.** Code that special-cases exactly the inputs its tests use. That is what the reviewer in
`doneness run` is for, and it is a documented miss in the [benchmark](docs/benchmark.md).

## Running it safely

- **It runs your tests.** `check` executes the project's test command, and does so several times, with the rights of
  whoever starts it. Treat a repository you do not trust as you would before running `make` in it.
- **JS/TS parsing depends on a trusted Node 24.x executable.** Keep `PATH` under your control. The parser rejects
  Node paths inside the workspace, including links that resolve there. It starts the packaged helper directly in
  a temporary directory outside the workspace, with an empty environment so `NODE_OPTIONS` and `NODE_PATH` cannot
  inject startup code or modules. Source arrives on standard input. The helper parses text without importing or
  executing the project's code.
- **The helper uses `--expose-internals`** to reach Node's bundled Acorn parser and uses `node:module` to strip
  TypeScript types. That internal API can change. The helper checks its parser at startup, and a missing or
  incompatible parser leaves a `P003` gap. Node runs with `--permission` and read access granted to the helper file.
  Global module search paths, native add-ons and code generation from strings are disabled. The supervisor limits
  time, memory and output. These restrictions apply to parsing only. Test commands still run with your permissions.
- **`replay` runs the command that the receipt names.** It refuses a receipt that does not match its digest. But the
  digest only shows that a receipt is consistent, not who wrote it. Treat one from a stranger like a script from a
  stranger.
- **In CI, use the `pull_request` trigger, never `pull_request_target`.** The second one would run the code of a pull
  request with access to your secrets.
- **It is not a sandbox.** `doneness run` and `doneness guard` limit time, memory and output. They do not limit what a
  command may read, write or send. Use the sandbox of your agent; `author_args` in the
  [adapter settings](docs/adapters.md) is the place for it.
- **The limits cover a process group.** A process that moves to a session of its own, as daemons do, is neither measured
  nor stopped. It cannot hold up doneness, which stops listening to it soon after the rest has ended.
- **It never widens what an agent may do.** No default argument switches off a permission check. Whether an agent may
  run shell commands on its own is your decision, made in its adapter settings.
- **It does not use the network.** There is no network code in the package, and a test enforces that. The agents that
  `doneness run` starts do talk to their vendors.

## What leaves your machine

Nothing, unless you send it. Receipts are made to be shared: the path of the workspace becomes `.`, that of the home
directory becomes `~`, and doneness adds no host name and no environment variable. Nothing else is replaced. A receipt
quotes file names, the claim, the test command and the end of the test output, and those can hold other paths, for
example a temporary directory with your user name in it. Look through a receipt before you publish it. The raw logs
under `.doneness/` are not redacted at all.
