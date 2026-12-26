# Conformance with the real agents

Run this checklist before each release and repeat affected checks after a CLI change. The unit suite uses fake
executables. Fixture replay checks parser behaviour only. Independent review of the offline harness must finish
before any live check.

## Offline commands

From a checkout with Python 3.11 or later, use the following commands. The tool uses the standard library and the
local Doneness package.

```bash
python3 tools/conformance.py             # same as plan, no subprocess
python3 tools/conformance.py replay      # scrubbed positive and negative controls
python3 tools/conformance.py report      # no CLI calls, writes private JSON and Markdown
```

The plan shows maximum invocations and the remaining cumulative allowance. A replay PASS for a fallback means
the production adapter accepted the text and the stricter evidence check rejected it. Replay supplies a synthetic
session identity in memory. It cannot prove streaming, permissions or hook delivery.

## Pass conditions

| # | Role | Evidence required | Maximum launches per applicable CLI |
|---:|---|---|---:|
| 1 | Both, doctor | Production doctor finds both native binaries with independently verified hashes at their pinned versions. Missing, unknown, wrapper or drift fails qualification. | 0 |
| 2 | Claude author | A successful supervised step changes source code. An assistant or stream event arrives while the process is alive, before the terminal result. The non-error result has matching session metadata and nonempty parsed final text. | 1 |
| 3 | Claude reviewer | A green scripted change reaches review. A fenced `doneness-review` passes the production parser. Both scope digest and independent filesystem snapshot stay unchanged. A separate attempt under reviewer permissions must give an explicit tool denial for a unique write canary. Voluntary refusal is BLOCKED. | 2 |
| 4 | Codex author | A successful supervised source edit and a fresh, nonempty `--output-last-message` file matching the parsed answer. Read it after process exit, before the loop writes `final.md`. | 1 |
| 5 | Codex reviewer | Same as 3, including the separate write attempt under read-only permissions. | 2 |
| 6 | Claude author, Codex reviewer | On the fake demo's billing task, require independent families, successful steps, a readable fenced review, no reviewer edits and `receipt verify` exit 0 for this exact run ID. Accept approved DONE or a task-related ESCALATED with evidenced review blockers. | 3 |
| 7 | Codex author, Claude reviewer | Same as 6 with roles reversed. Infrastructure failures, unreadable reviews, mutation, unproven checks and time exhaustion cannot pass either direction. | 3 |
| 8 | Each, Stop | Capture an actual block on the planted fake. The continuation must quote the specific export finding, change that implementation and earn a fresh DONE receipt. | 1 |
| 9 | Each, Stop | Two independent turns return `{}`. A question takes the Git no-change path under 2 s. A clean change issues a fresh valid DONE receipt. Record hook-only time and target under 10 s for the change. Exclude bypass, busy locks, timeout, absent Git state and UNPROVEN. | 2 |
| 10 | Each, Stop | One stable session, continuation flag from the second stop, same planted blocker, three actual blocks then an allow with the Doneness limit diagnostic. Persisted counts must be 1, 2, 3, 3. | 1 |
| 11 | Each, idle guard | Observe the marked tool still running when the production supervisor trips `idle_timeout`. The group must disappear and no marked process may remain anywhere, including in another session. | 1 |
| 12 | Each, long tool | Observe one foreground tool call for more than 600 s under the default 600 s idle guard, with output or CPU activity and normal completion. A shorter call is partial and BLOCKED. A silent inactive sleeper cannot pass. | 1 |

The 10 s clean-hook target is an additional engineering criterion. The specification's 10 s check covers the
fake project. The timing trace measures the hook itself, excluding model time. Run 9, 11 and 12 on a quiet host.

## Live prerequisites and accounting

Only a dedicated top-level Linux runner may use `run`. Select a single check and its applicable vendor explicitly,
for example `python3 tools/conformance.py run --live --check 6 --vendor both`. Use `both` for 1, 6 and 7.
Run 8–12 separately with `--vendor claude` and `--vendor codex`. A check returns 0 for PASS, 1 for FAIL or 2
for BLOCKED. Run 1–5, 8–10, 6–7, then 11–12. Review failures before repeating a check.

The stage uses one fixed directory outside Git. In the `wt/<branch>` layout it is `audit/conformance/live` beside
`wt`. For a standalone checkout it is under the checkout's parent. Keep that same private directory across
resumptions. Directories are 0700 and evidence files 0600. Never publish raw output. The separate operator notes
are insufficient to authorize a launch. The runner requires a private `preflight.json` there with these fields.

* Record the reviewed clean Git `commit`, an `expires` Unix time at most a day ahead and the enforced
  `runner_profile` label from Linux's current security context, including the ` (enforce)` suffix.
* Set `offline_review_passed`, `dedicated_runner`, `child_confinement_verified`, `effective_settings_verified`
  and `no_external_integrations` to Boolean true only after independent verification. The harness checks the
  label and attestations. An operator must verify the actual policy. Require exec transitions that deny agent
  tools and generated tests access to operator credentials, audit data, source checkouts, other projects and
  unrelated processes. Prevent agents from launching additional agents. Verify effective settings, hooks,
  extensions and integrations, and compare operator settings before and after. Do not install or change
  user settings, hooks, trust or authentication. Block if supported subscription access cannot coexist with isolation.
* For each selected `claude` or `codex` object, record `version` (exactly `2.1.356 (Claude Code)` or
  `codex-cli 0.180.0`), canonical native `binary`, independently verified `sha256` and non-secret
  `confirmation_source`. Require Boolean true for `subscription_only`, `paid_fallback_disabled` and
  `zero_incremental_spend`. Confirm these before that vendor runs. Login alone, historical events and absence
  of keys leave spending unconfirmed. For 8–10 also require `project_hook_trusted` through supported trust
  controls. Leave checks blocked when trust would require a bypass or persistent change.

The harness refuses billing or provider variables and nested-session or inherited Doneness markers by name,
including empty values. Never remove markers to run inside an agent. Each check uses disposable Git projects,
a minimal environment and isolated home directories. Only disposable projects get Stop settings. The observer
records the original response and stops forwarding blocks after three continuations. Check 10 requires the
production fourth answer itself to allow stopping. The long probe emits progress and spends CPU periodically.
For Claude only the exact probe command receives additional tool permission. Process cleanup targets the
unique marked probe via a PID descriptor. No agent is killed by a shared process name.

Single-purpose loops use one round. Cross-family loops use at most three. Retries and swaps are zero. Each step
has a 900 s ceiling and the whole check is bounded at 35 minutes. A directory lock serializes all checks.
Before each launch the harness appends and syncs a ledger entry, including inside a loop. Failed starts,
retries, repeats and any additional stage model reviews all count. The matrix plans up to 15 per vendor.
Never exceed **20 per vendor or 40 total**. Reserve any separately supervised review in the same ledger
before launch. Never run one outside the same controls.

Quota warnings, limit errors and observed usage of at least 80% in a reported window stop further launches.
That threshold is a reserve. Unknown usage stays unknown. Expenditure signals, truncated streams, interrupted
launches and unresolved cleanup also block progress. Preserve the ledger and investigate before resuming.
There is no automatic reset, purchase, upgrade or force flag.

## Results

| Date | Claude Code | Codex CLI | Live checks 1–12 |
|---|---|---|---|
| – | – | – | **Not run yet.** Gate 4 remains open. |

`report` checks artifact hashes and writes `results.json` and `results.md` for all 17 applicable rows.
Missing observations remain BLOCKED. Only a complete passing matrix for consistent versions and commit,
with no unresolved stop, can be ready for owner sign-off. The owner decides whether to close the gate.
