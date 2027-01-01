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

## Claude Code: bind the original input before accepting its answer

In two cuts after a successful SDK result but before Avibe consumed it, Claude
Code left a primary `end_turn` answer and Avibe recorded failure. In three
other cuts an assistant tail was an API error. The runtime receiver id does
not identify a JSONL user message. Assign a fresh UUID on the existing human
input frame and keep it in the accepted route. Never match by prompt text,
wall time, or the most recent assistant alone. Read a bounded project tail
off the loop. Require that exact user entry in the original session and
folder, a single primary chain, paired tools and a clean final. No matching
UUID, later input, accepted or unresolved steer, ambiguous fork, incomplete file,
synthetic error or ambiguous response: retain the existing interruption
path. Claude cannot reconcile a missing steer receipt on restart. End the
Turn so the unconfirmed input can leave the queue after its usual grace
period, without replaying it. Use the same terminal dispatcher and Run
handling as Codex, with no model call.

A tool that reported an error still closes its own call. It is not an API
failure and does not invalidate the answer Claude wrote next. Require one
matching result per call, including parallel calls. Accept results together
or on separate links of the same chain. Claude Code 2.1.358 also writes a
single response as consecutive calls with one result hanging from each.
Require the same request and assistant message, each result's parent and
source pointing to its own call, and the whole batch closed before following
the last result. Do not choose between competing answers. Check a successful
read, a missing file and two simultaneous reads against real finished files.

Check both service shutdown and loss, the exact outgoing frame, old receipts,
repeated prompts, a held final and a real error tail. Synthetic fixtures cannot
prove that an installed CLI preserves the supplied UUID: verify that on the
changed build before shipping. Older builds ignore this extra route field.

A recovered final uses the Turn's original speech snapshot, not today's
switches. A private closing slip must not become a chat answer. A person
who received nothing is asked about once, not once per startup. Exercise
that boundary through restart recovery as well as the live dispatcher:
the latter alone cannot catch a lost mark when rebuilding the context.
Keep the normal script-readable result and the existing Stop boundary.

Do not infer an Antigravity final from ACP session metadata or an OpenCode
final from an idle server. OpenCode's existing live poll owner remains responsible.

### OpenCode: from a lost poll to the same Turn

A saved conversation alone doesn't establish that its writer stopped. Keep
[owner mismatch handling](opencode-restart-owner-wait.md) and live poll recovery
first. Server death is not command death: a detached shell outlived its server
in a simulated crash. Require a managed stop that observed the exact wire
attempt on a descendant before signalling and confirmed the observed tree
exited. Keep only attempt IDs in the existing stop receipt. Missing evidence,
a surviving command, and older receipts do not qualify. Prepare a replacement's
cold directory outside startup and Session admission, then restore afresh
through the same transport and ownership gates. Only the exact accepted poll
can hand off to the shared restart receipt. Check native history in the
same directory, reject another writer, queued input or ambiguous answer, and
check again before writing. Carry the accepted selection and original Turn,
Delivery and Run. Give the cut fact its own native attempt. Never resubmit the
original request, create or fork a conversation, or run an old command. Stop,
a newer immediate input and the restart streak keep their usual priority.
When the evidence doesn't suffice use today's interruption path, not a new UI.

On macOS system shells can hide their environment. An active session alone
cannot identify an unmarked command: language servers and older helpers can
belong to the same generation. While polling a single active session, bind
only the exact running Bash call to a unique matching direct shell with its
own process group. Keep the wire attempt, call identity, PID and birth, not
its arguments. A managed tree stop must see the same live shell and confirm
exit. Check the call again against native history. Missing, stale or ambiguous
evidence keeps the old behavior. Test a hidden environment, stale helpers,
PID reuse, amended calls and surviving children; compare a real managed
restart before and after with the system shell in a disposable Mac guest.

Verify with a real poll and SQLite: a dead writer with a uniquely attributable
unfinished command must no longer fail immediately; the existing live and
mismatch tests never exercise this handoff. Change each proof independently,
including a second loss during dispatch. Compare installed managed restart
with controller-only loss mid-command; count effects and answers on the original
Run independently of native message count.

## Codex: continue the interrupted Turn

A stored final wins. Otherwise require the exact bound thread, latest native
Turn start, its input and a positive abort, not merely a missing process.
Never infer rollback from an abort. Reject a live owner, a yielded command,
ambiguous answer, missing identity, changed authority or uncertain dispatch.
Stop, cancellation, replacement and an intervening human message win over a
continuation. Explicit next-Turn inputs retain their place. Leave the existing
notice and free the queue if the original conversation cannot be reopened.

Rotate only the runtime generation. Use the existing durable dispatch claim
and recheck the original Agent, thread, model, folder, channel, source and
cancellation at the native write. Require a matching provider on read and
resume. An automatic reopen cannot fork, unarchive or rewrite the Session's
binding. A shutdown error or silent stream release must leave an accepted
Turn open for startup, not fail its Runs or drain queued work.
Do not replay an uncertain write. Keep the accepted Deliveries,
Run, letters and original speech marks, including anything already told. Bound
reopening, not execution. Count consecutive cuts as for Vibey. Older records
without a route stay on the interruption path; no new scheduler or migration.

The missing-runtime and completed-answer tests cannot catch a second native
input after an abort. Exercise real startup with an indexed interrupted rollout,
including repeated recovery, refusal, cancellation and a changed route. Verify
one effect separately from one answer with a real command across each of a
managed restart and controller loss.

## Antigravity: continue an unfinished ACP prompt

The existing session-resume path opens a conversation for another request. It
cannot tell whether the previous request got through or whether a reply was
already delivered. Do not submit the original prompt on restart.

- Use the accepted Turn and its original route. Require activity from this
  prompt in this conversation after the write, not just a scheduled coroutine,
  a catalog notification or activity from a previous prompt. Keep this witness
  only for that native generation. A returned prompt or recorded result rules
  out continuation; a late activity write cannot undo a return.
- Check that the previous ACP writer and any marked copy are gone. Neither a
  surviving command nor an absent one tells us whether it took effect. Send
  only the unknown-step interruption fact, once, never a command or new chat.
- Use the shared Stop, immediate input, queue, speech and restart budget rules.
  Revalidate the route and consume the write under the ACP write lock. Failure
  to reopen, stale evidence and older records without proof keep the notice.
  This does not add quota scheduling or infer a final from session metadata.
- Test the durable Turn through shutdown, rotation, another loss and fallback;
  test the ACP wire separately for wrong binding, a blocked write and refusal.
  Validate the real service with synthetic work on a managed restart and a
  killed controller. Count the effect at the command, not from a tool request.

## Claude Code: continue only after the original writer has exited

A controller loss can leave a Claude writer alive through the next service
start. It can finish the command, record the result and even write the answer.
Record its process identity with the primary input. A warm child of this
same service is not a leftover; keep the usual stale-runtime release. While
a previous service's writer is verified alive, keep the Turn open across
restarts. Recheck without signaling.
Expose the time the hold began in the running Session's turn state, not as a
chat message. Notify the queue on each transition, including a continuation
that does not end the Turn. Retry timed-out reads after 5, 30 and 120 seconds.
An unverifiable writer takes the existing path: look for the exact final,
otherwise interrupt and release queued work. Never continue that Turn.

A command can also own an Activity. When the service disconnects, its Activity
can end in the old service or be recovered by the next one. Neither path may
cancel a Run still owned by that accepted Claude Turn. The Turn delivers the
saved answer, continues, or fails the Run so its usual interruption notice
can appear. This does not change deliberate Stop or forced runtime refresh.

A deliberate Stop pins the original Turn and attempt. Verify the writer's
birth, launch marker and old controller's absence before signaling. Capture
only marked commands under this writer since this input, excluding earlier
servers and their children. Check inside a pidfd on Linux or an opened handle
on Windows. On macOS and on Linux when Python lacks either pidfd function or
either syscall returns ENOSYS, recheck immediately before the PID signal;
the check and signal are not atomic. No other pidfd error permits fallback.
Save command identities first; until all have exited,
a failed Stop cannot authorize a second writer. Test reuse on all
three paths, the writer exiting during Stop, and two concurrent presses.

Take the exact final first. Otherwise only an unambiguous unfinished
primary chain may authorize a single fenced continuation. Never infer this
from a missing final: an error, a later input, a possible answer or a damaged
chain all lack finals too. Preserve the route, queue, speech and restart rules
above. Older receipts still allow exact final recovery, not continuation.

Test truncated chains separately from final recovery, then exercise live,
unknown and recycled process identities, route changes, later input, Stop
and repeated dispatch loss. Check a managed cut with the real CLI.
Count the command's own effects separately from answers and Run settlement.

## Remaining seams

1. Reopen only the original conversation with the original Agent, folder, model
   and rights. Bound the open, allow Stop throughout, and release the queue on
   refusal. The accepted Turn stays in place, subject to the same restart limit
   as [Vibey](vibey-restart-auto-resume.md). No prompt for a final, a live owner,
   an uncertain identity, a Stop, a replacement or a cancellation.
2. Reconcile accepted but unanswered inputs. An immediate new human input
   supersedes continuation. Preserve explicit next-Turn ordering. Verify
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
