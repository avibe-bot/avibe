---
name: use-avibe-harness
slug: use-avibe-harness
description: Use Avibe Harness for durable Agent delegation, Sessions, scheduled Tasks, Watches, Runs, queues, and work that must continue beyond the current turn.
version: 0.3.14
---

# Use Avibe Harness

Avibe Harness turns user intent into durable Agent work: scheduled, repeated, background, or delegated. An alarm or reminder on a linked device is not Agent work: load `use-devices`. Avibe Harness is the first-choice automation layer: use `vibe agent`, `vibe task`, and `vibe watch` before backend-native subagents, schedulers, hooks, or workflow tools, unless the user asks for native behavior or Harness cannot express the workflow and you say so. Backend-native work is process-local, so keep it synchronous within the turn and route anything that may outlive the turn through Harness. Never detach with `nohup` or a trailing `&` for work whose result must reach the user.

### Mental model
| Object | Meaning |
| --- | --- |
| Bot | Standing member with one permanent Session and its own memory |
| Agent | Reusable role (backend, model, instructions); each run starts a fresh Session |
| Session | Continuing context for one line of work |
| Topic | A Bot's room with the user (`top...`); same memory |
| Task | Time trigger: a saved Agent message, or a command with no Agent turn |
| Watch | Waiter that fires when an external condition becomes true |
| Run | One execution: status, result, or error |

Each trigger creates a Run. People see all three in the app under Timers & waits (定时和等待).

### Choosing the shape
| Need | Use |
| --- | --- |
| Write to a Session or a Bot | `vibe send sesabc1234567 <<'MSG_END'`, or `main` |
| Answer a message | `vibe send main/50414 <<'MSG_END'` |
| Put a message on the user's to-do list, strike it | `vibe send main --todo 'choose A or B' <<'MSG_END'`, `vibe send --done main/50414 <<'MSG_END'` (why) |
| Read what could wait; your own | `vibe inbox read`; `vibe outbox` |
| Fresh Session | `vibe agent run --agent <agent> --title '<job>' --message-file - <<'MSG_END'` |
| Fork a Session | `vibe agent run --fork-self --title '<job>' --message-file - <<'MSG_END'`, or `--fork-session <id>` |
| See / update active work | `vibe who` (`--all`, `--session-id <id>`), `vibe who set - <<'MSG_END'` |
| Topics of a Bot | `vibe topic` (`--bot HANDLE`, `read`, `new`, `title`, `move`, `end` asks the user, `restore`); `vibe send top...` |
| Bring a Session to the user | `vibe session update --session-id <id> --visible` |
| Time trigger | `vibe task add --cron "<expr>" --message-file - <<'MSG_END'` (or `--at "<ISO-8601>"`) |
| Scheduled command, no Agent turn | `vibe task add --cron "<expr>" --shell '<cmd>'` |
| External signal | `vibe watch add --name '<label>' --shell '<cmd>' --message-file - <<'MSG_END'` |
| Live runs, Watches, Tasks, anomalies | `vibe harness status` |
| History | `vibe runs list`, `vibe runs show <run-id>`, `vibe data query` |
| Recurring specialist role | `vibe agent create`/`update`, plus Tasks, Watches, or runs |

Title every new Session; `delegate-work` picks Agent, model, effort. Put text under `<<'MSG_END'` (double quotes expand `$` and backticks); `vibe agent run`, `vibe task` and `vibe watch` also take `--message '<line>'` for one plain line.

### Reporting
A result comes as a letter; nothing waits inline. Failures report at once. Who owes you an answer and is idle is named once: `product is idle, your 50412 "…" has no answer`, never while it works or waits (`vibe who`).

`vibe send main --no-reply`: no answer is owed.

A to-do (`--todo '<what they have to do>'`) needs the user's decision or hand, and you cannot go on or finish without it. A message with buttons is not one by itself, news never is. `--urgent`: goes wrong if the user does not do it today. `--no-rush`: can lie for a week.

### Tasks and Watches
Use `--at` only for real clock constraints (a user-chosen time, low-traffic window, timeout check)—not to guess when upstream work or shared resources finish, nor to look at intervals (let the upstream Session hand off on completion, or use a `Watch`).

`vibe task update <id> --at <future>` or `--cron` re-arms a consumed one-shot (not an explicit pause); check `enabled` and `next_run_at`. Tasks/Watches default to this Session; use named cron weekdays (`mon-fri`). Failures route to `--session-id` or the creator. Failed Bot, self-bound Task/Watch, and report Runs notify the Owner (deduped 10 min per Session; recurring commands report on 2nd matching failure, one-shots on 1st; `--on-failure agent` reports all, `none` records only).

Watch waiter contract: `0` = new event; `75` = still waiting; `64` + stderr line `avibe-watch: no-event` = nothing new (`once` ends, `--forever` re-arms); `65` + stderr line `avibe-watch: done` = `--forever` ends, stdout is its last report. Other exits, bare `64`/`65` too, are errors: `once` stops, `--forever` retries (notice at 3). Never pipe a waiter: its exit code is lost. `--forever` needs a cursor: 6 events/60s pause it.

### Steering and queues
`vibe send` joins the running Turn to change current work (steer), or starts one if idle; `--when next` lets that Turn finish first; `--when later` wakes nobody: up to 30 days in their inbox, counted when their next Turn starts. `vibe session send-now --session-id <id>` sends the oldest queued message now without adding one; a refused steer stays queued and never stops the Turn. `vibe send --withdraw ADDRESS/NUMBER` takes back your waiting message; for another's, run `vibe session queue list --session-id <id>` first and remove the returned id with `vibe session queue remove <message-id> --session-id <id>`; never guess an id.

### Managing work
Use `vibe task <list|show|pause|resume|run|remove>`, `vibe watch <list|show|pause|resume|remove>`, and `vibe runs <list|show|cancel>`. Lists read this Session; add `--session-id <id>` for another Session or `--global` for every Session, and find a definition with `--q <text>`, such as a PR number. `vibe runs cancel <run-id>` stops the whole Turn that run joined, including other runs sharing it.

The running service applies changes. On `service_unavailable`/`unsupported_operation` (`execution: not_executed`), report it—never start, restart, or update the service. On `execution_unknown`, check `list`/`show` before retrying.

Before changing Harness state or if unsure, read `vibe <command> <subcommand> --help`.
