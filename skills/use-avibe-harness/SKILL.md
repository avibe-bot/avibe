---
name: use-avibe-harness
slug: use-avibe-harness
description: Use Avibe Harness for durable Agent delegation, Sessions, scheduled Tasks, Watches, Runs, queues, and work that must continue beyond the current turn.
version: 0.3.11
---

# Use Avibe Harness

Avibe Harness turns user intent into durable Agent work: scheduled, repeated, background, or delegated. An alarm or reminder on a linked device is not Agent work: load `use-devices`. Avibe Harness is the first-choice automation layer: use `vibe agent`, `vibe task`, and `vibe watch` before backend-native subagents, schedulers, hooks, or workflow tools, unless the user asks for native behavior or Harness cannot express the workflow and you say so. Backend-native work is process-local, so keep it synchronous within the turn and route anything that may outlive the turn through Harness. Never detach with `nohup` or a trailing `&` for work whose result must reach the user.

### Mental model
| Object | Meaning |
| --- | --- |
| Bot | Standing member with one permanent Session and its own memory |
| Agent | Reusable role (backend, model, instructions); each run starts a fresh Session |
| Session | Continuing context for one line of work |
| Task | Time trigger: a saved Agent message, or a command with no Agent turn |
| Watch | Managed waiter that fires when an external condition becomes true |
| Run | One execution record: status, result, or error |

Tasks and Watches create future triggers, and every trigger creates a Run.

### Choosing the shape
| Need | Use |
| --- | --- |
| Talk with a Bot | `vibe agent run --bot <bot> --message-file - <<'MSG_END'` |
| Fresh Session | `vibe agent run --agent <agent> --title '<job>' --message-file - <<'MSG_END'` |
| Continue a Session | `vibe agent run --session-id <id> --message-file - <<'MSG_END'` |
| Fork this Session | `vibe agent run --fork-self --title '<job>' --message-file - <<'MSG_END'` |
| Fork another Session | `vibe agent run --fork-session <id> --title '<job>' --message-file - <<'MSG_END'` |
| See / update active work | `vibe who` (`--all`, `--session-id <id>`), `vibe who set - <<'MSG_END'` |
| Bring a Session to the user | `vibe session update --session-id <id> --visible` |
| Time trigger | `vibe task add --cron "<expr>" --message-file - <<'MSG_END'` (or `--at "<ISO-8601>"`) |
| Scheduled command, no Agent turn | `vibe task add --cron "<expr>" --shell '<cmd>'` |
| External signal | `vibe watch add --name '<label>' --shell '<cmd>' --message-file - <<'MSG_END'` |
| Live runs, Watches, Tasks, anomalies | `vibe harness status` |
| History | `vibe runs list`, `vibe runs show <run-id>`, `vibe data query` |
| Recurring specialist role | `vibe agent create`/`update`, plus Tasks, Watches, or runs |

Title every new Session; `choose-model` picks Agent, model, effort. Put text under `<<'MSG_END'` (double quotes expand `$` and backticks); use `--message '<line>'` only for plain single-line text.

### Reporting
Dispatch inputs name how to report. A silent dispatched Turn sends one read receipt with its last reply once nothing is queued (even if it armed a Task/Watch/delegate; repeat dispatches share one, quoting the later). Failures report immediately. `--sync` waits inline; inspect runs via `vibe runs show`.

`--no-reply` (existing `--session-id`/`--bot` only; invalid with `--sync` or new/forked Sessions) tags `[No reply needed.]`: opens no receipt, closes a reverse pair, keeps delivery. Callback flags are deprecated no-ops.

### Tasks and Watches
Use `--at` only for real clock constraints (such as a user-chosen time, explicit low-traffic window, or timeout check)—never to guess when upstream work or a shared resource will finish (have the upstream Session hand off on completion, or use a `Watch`).

`vibe task update <id> --at <future>` or `--cron` re-arms a consumed one-shot (not an explicit pause); check `enabled` and `next_run_at`. Tasks/Watches default to this Session; use named cron weekdays (`mon-fri`). Failures route to `--session-id` or the creator. Failed Bot, self-bound Task/Watch, and report Runs notify the Owner (deduped 10 min per Session; recurring commands report on 2nd matching failure, one-shots on 1st; `--on-failure agent` reports all, `none` records only).

Watch waiter contract: `0` = new event; `75` = still waiting; `64` + stderr line `avibe-watch: no-event` = nothing new (`once` ends, `--forever` re-arms); `65` + stderr line `avibe-watch: done` = `--forever` ends, stdout is its last report. Other exits, bare `64`/`65` too, are errors: `once` stops, `--forever` retries (notice at 3). Never pipe a waiter: its exit code is lost. `--forever` needs a cursor: 6 events/60s pause it.

### Steering and queues
`--session-id` and `--bot` join the running Turn (steer), or start one if idle; `--queue` waits for the running Turn instead. Steer to change current work; queue to let it finish first. `vibe session send-now --session-id <id>` sends the oldest queued message now without adding one; a refused steer stays queued and never stops the Turn. To drop an obsolete queued message, run `vibe session queue list --session-id <id>` first and remove the returned id with `vibe session queue remove <message-id> --session-id <id>`; never guess an id.

### Managing work
Use `vibe task <list|show|pause|resume|run|remove>`, `vibe watch <list|show|pause|resume|remove>`, and `vibe runs <list|show|cancel>`. Lists read this Session; add `--session-id <id>` for another Session or `--global` for every Session, and find a definition by text with `--q <text>`, such as a PR number. `vibe runs cancel <run-id>` stops the whole Turn that run joined, including other runs sharing it.

The running service applies changes. On `service_unavailable`/`unsupported_operation` (`execution: not_executed`), report it—never start, restart, or update the service. On `execution_unknown`, check `list`/`show` before retrying.

Before changing Harness state or if unsure, read `vibe <command> <subcommand> --help`.
