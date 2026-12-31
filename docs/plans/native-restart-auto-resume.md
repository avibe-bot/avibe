# Native Turn recovery after Avibe restarts

## Decision

A restart is not a new user request. Recover an accepted Turn on its existing
Deliveries, including its Runs and letters; do not enqueue its task again
([cron ownership](cron-coverage.md#restart-ownership)). Never run the last
command ourselves. A tool marked interrupted may already have had its effect.

## First boundary: the answer exists

Codex can write `task_complete` with a Turn id and a last answer before Avibe
receives `turn/completed`. Both a service restart and a killed controller left
this evidence even though Avibe recorded a failure. Read the native file off the
controller loop. Require the indexed thread's own identity and a successful
completion for exactly the native Turn bound at acceptance. An assistant item,
partial JSON, an error, an abort or another Turn's final is not sufficient.

Use the original Turn's delivery context, normal result dispatcher, existing
receipt and terminal writer. Wait for the transport and reconcile outstanding
steers first. The same Turn can finish once; neither a second recovery pass nor a
prior visible result may send a second answer. As with live delivery, an external
send with no local acknowledgement cannot be distinguished from a lost send.
Never ask the model to recover an answer. No new schema or state file is needed;
an older service retains its existing interruption policy.

This step does not infer a Claude Code final from assistant JSONL text, an
Antigravity final from ACP session metadata, or an OpenCode final from an idle
server. Those lack a proven independent association with the exact interrupted
Turn here. OpenCode's existing live poll owner remains responsible.

## Remaining seams

1. Reopen only the original conversation with the original Agent, folder, model
   and rights. Bound the open, allow Stop throughout, and release the queue on
   refusal. The accepted Turn stays in place, subject to the same restart limit
   as [Vibey](vibey-restart-auto-resume.md). No prompt for a final, a live owner,
   an uncertain identity, a Stop, a replacement or a cancellation.
2. Reconcile accepted but unanswered inputs; one immediate new user input can
   carry the interruption facts. Preserve explicit next-Turn ordering. Verify
   completed work and external effects separately from answer delivery.
3. Cover Codex continuation, then Antigravity, Claude Code and OpenCode, retaining
   OpenCode's poll-first recovery. Verify a refused or hung reopen and interruption
   of the recovery itself at each boundary.

## Regression contract

The existing restart-notice tests simulate a missing backend, not a completed
native Turn. Exercise actual startup recovery and the outbound dispatcher with a
synthetic indexed rollout: take an exact final once, including across a delayed
transport, a prior delivery and concurrent recovery. Keep interrupted behavior
for unrelated, malformed or nonterminal history. Exercise a delegated Run across
shutdown and startup: the sender must receive the answer rather than a failure.
