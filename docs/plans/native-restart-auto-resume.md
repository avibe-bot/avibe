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
UUID, later input, accepted steer, fork, incomplete file, synthetic error or
ambiguous response: retain the existing interruption path. Use the same
terminal dispatcher and Run handling as Codex, with no model call.

Check both service shutdown and loss, the exact outgoing frame, old receipts,
repeated prompts, a held final and a real error tail. Synthetic fixtures cannot
prove that an installed CLI preserves the supplied UUID: verify that on the
changed build before shipping. Older builds ignore this extra route field.

Do not infer an Antigravity final from ACP session metadata or an OpenCode
final from an idle server. OpenCode's existing live poll owner remains responsible.

## Second boundary: Codex stopped before it answered

Only the latest native Turn with its own start, input and explicit abort is
eligible. The terminal reader runs first. No completion, no proof of an abort,
a later start, a trailing answer fragment, a yielded process or a changed
binding are not permission to send. Use a bounded read; no search for another
conversation. Unpaired calls and interrupted outputs name the steps, not their
effects. Avibe executes none of the commands itself.

Keep the accepted logical Turn. Reconcile accepted steers before rotating the
runtime generation. Keep the initial Delivery and attached Runs: #6278 owns
claims **without** a Delivery, not these. No new scheduler admission. Ordinary
unknown starts keep their existing policy. A continuation never enters that
policy: even with its runtime ids cleared its original start remains accepted.
A third consecutive interruption without a committed response takes the
existing failure path. A live owner, Stop, replacement or cancellation wins.

* Record the stable Agent, model selection and effective model/effort, working
  folder and thread at native start. Older records without that proof retain
  the existing interruption behavior. No new conversation or fallback write.
* Record readiness when startup can first recover work, not at module import.
  A standalone cut fact belongs to Harness. With a new word it instead goes
  before that person's usual time, source and input-mode header, like the
  existing Stop fact. Never include the original prompt. Claim the first eligible
  plain immediate Web reservation in the same
  transaction as generation rotation. Only combine compatible message identities;
  keep explicit next, quotes, attachments and other rooms separate. A definitive
  pre-write failure releases the pending word. At the native write fence it
  becomes uncertain, not replayable. A successful native start accepts that
  steer atomically; otherwise it remains available as an unconfirmed input.
* Bound reopening at 30 seconds, not execution. Keep the ordinary runner as the
  Stop target. Refusal or timeout must settle and release the queue. A rollback
  can read the same Turn and Delivery states; no migration or new queue.

## Third boundary: Antigravity's ACP process stopped

The transcript contains completed tool activity, not a list of open calls or a
provable final. Record the first ACP evidence for the exact prompt generation,
not individual steps. Try to close eligibility on return before dispatching a
reply. Bound the wait for the optional write: failing to log a return must not
lose a finished answer. A recorded result independently bars a continuation.
There is no atomic boundary between a return at the pipe and a committed
receipt. Buffered writing alone is not a delivered final.

Reopen only the same conversation with matching launch authority. A live
reconciliation can rebind the same generation; preserve both its evidence
and its closed receipt. Clear them only when rotating generations.

Check the prior writer read-only. Record the resolved launch path and check
for the same executable name among marked survivors, including outside the
old group. For an interpreter, compare its script, not the interpreter alone.
A reused leader PID, an unreadable executable or an uncertain probe forbids
reopening. The ACP integration launches one program; no separately named
conversation-writing helper is known. This assumes another copy retains the
launch marker. An identifiable command or server may still be running, even
when macOS hides a protected command's environment. Do not signal commands
to prove a writer is gone or assume that their effects were rolled back.

A service shutdown leaves the Turn and its Runs for recovery, not a backend refresh.
Never resend a refused continuation. A fresh native generation must supply
its own evidence before it can continue again. Earlier builds' activity can
prove receipt, not the old writer's identity or the dispatch boundary. An
older reader of a new receipt takes its ordinary interruption path and can
still admit the next queued input.

The regression uses a synthetic ACP peer. Exercise shutdown and lost runtime,
with and without activity, buffered writing, a returned answer, a surviving
process and a resume refusal. Existing adapter resume tests begin with a new
user request and cannot catch replay of the original prompt, a second send after
refusal or an incorrect claim about a step. This cannot show whether a signed-in
program will finish the work.

## Remaining seams

1. Validate reopening on installed builds. Reopen only the original conversation with the original Agent, folder, model
   and rights. Bound the open, allow Stop throughout, and release the queue on
   refusal. The accepted Turn stays in place, subject to the same restart limit
   as [Vibey](vibey-restart-auto-resume.md). No prompt for a final, a live owner,
   an uncertain identity, a Stop, a replacement or a cancellation.
2. Reconcile accepted but unanswered inputs; one immediate new user input can
   carry the interruption facts. Preserve explicit next-Turn ordering. Verify
   completed work and external effects separately from answer delivery.
3. Cover Antigravity, Claude Code and OpenCode, retaining
   OpenCode's poll-first recovery. Verify a refused or hung reopen and interruption
   of the recovery itself at each boundary.

## Regression contract

The existing restart-notice tests simulate a missing backend, not a completed
native Turn. Exercise actual startup recovery and the outbound dispatcher with a
synthetic indexed rollout: take an exact final once, including across a delayed
transport, a prior delivery and concurrent recovery. Keep interrupted behavior
for unrelated, malformed or nonterminal history. Exercise a delegated Run across
shutdown and startup: the sender must receive the answer rather than a failure.
