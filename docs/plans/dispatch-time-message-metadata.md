# Dispatch-Time Message Metadata

## Contract

User content, sender identity, and execution context have separate owners. Message
snapshots remain the source of truth for display, Memory, analysis, and training.
Delivery retains undecorated dispatch content for durable admission and recovery.
Backend adapters render one shared metadata format immediately before writing a
native input, after waiting for runtime readiness.

Everything Avibe says of an input stands in ONE LINE of facts above it (owner,
2026-12-27; `core/agent_input.py`), in this order:

```
[Topic top8w9dtxqmbt/6201 "Topic list", 2026-12-27 10:16 UTC+08:00, iphone_app, voice, 3 unread]
[Harness: message from main/10555, 2026-12-27 10:16 UTC+08:00, write back when done]
[Harness: message from main/10557, answers your 10499 "Which way?", 2026-12-27 10:18 UTC+08:00, write back if something is asked or still open]
[Harness: message from main/10556, answers your 10498 "Next, when it suits you…", 2026-12-27 10:20 UTC+08:00, no reply needed]
[Now: 2026-12-27 10:16 UTC+08:00, browser, from "Max" <u_123>]
```

A partner's room begins with `Topic`, an input no person typed with `Harness`,
any other with `Now` (`Input` where the time is switched off). `quotes …` is
always the last fact. A message named by its number brings its first words. Names
that somebody chose stand in quotes, so that none can pass for a fact. A merged
batch gives each letter its own piece (who, how late, what it asks), and the time
once: `[Harness: message from a/1, no reply needed; message from b/2, write back when done, <time>]`.
One that is taken back takes its piece along (`storage/carry_members.py`).

A line also says in which Project the topic stands (`in Project "avibe" (/path)`)
with its first input, and `now in Project …` or `now in no Project` with the next
input after a move, whoever writes it, and never again: the working directory
does not follow a move (`storage/topic_place.py`).

A sentence that explains a fact (voice, unread, late, no reply needed, write back
when done, how to name a topic) stands on a line of its own below it, and a
topic's title in the line, only while the model does not see it any more: once in
its last 100 steps, and again when its memory was condensed (`storage/in_sight.py`).
There is no counter: what was said is recorded with its input, and only inputs
that surely are in the memory count. Whatever must not be lost is therefore a
fact, never only a sentence. Only Vibey knows what its model sees; every other
backend gets them each time.

The time is the local wall-clock time at that native dispatch, including the UTC
offset. It is not the sender's timestamp or the admission timestamp. The
global time and identity switches apply when rendering. No formatted prefix is
written back into canonical content. Native transcripts and reconciliation
receipts may contain the actual rendered input. Inputs stored with the older,
separate lines (`[Now: ...]`, `[Source: ...]`, `[Input: ...]`, `[<name><id>]`)
keep them.

The line of an input no person typed begins with `[Harness: <source>`,
independent of both switches, so a model can never read a
Watch prompt, a Task, another Agent's message, or a callback as the user's own
words. The source comes from the dispatch provenance the scheduler records
(`task_trigger_kind` and the run's `source_kind`), never from the text; every id
and name in it is one sanitized line (every line break and control character
becomes a space), and a definition name is quoted. A person's input never carries
it, and one whose text begins with `[Harness:` always names the person in its
line, even with the identity switch off, so the marker cannot be forged. A merged batch of queued Harness inputs is labelled once when every Delivery
has the same source, else source by source in the batch's FIFO order, which is
the order of its `---`-separated bodies, so no body is attributed to another
Delivery's sender. Acceptance drops each Delivery's own snapshot, so the merged
Message keeps every merged Harness input's sender facts (`merged_harness_sources`)
and a restart that recovers the batch renders the same line. The sources are:

| Input | Line |
| --- | --- |
| Watch follow-up | `[Harness: Watch <watch id> "<name>", noted by you 12-26 09:35]`; below the note, what its command printed, under `[Printed by its command:]` |
| Scheduled Task message | `[Harness: Task <task id> "<name>", noted by you 12-26 09:35]`; the Session that wrote it, where it was another; neither where it was set at a terminal |
| Task on-failure Agent turn | `[Harness: Task <task id> "<name>" on-failure]` |
| Webhook | `[Harness: webhook <definition id> "<name>"]` |
| Numbered message from a Bot (`vibe send` / `vibe agent run`) | `[Harness: message from <handle>/<number>]` |
| Numbered message from a Session (`vibe send` / `vibe agent run`) | `[Harness: message from <session id>/<number>]` |
| Numbered answer to a prior message | `[Harness: message from <sender>/<number>, answers your <answered> "<first words>"]` |
| Numbered message outside an Agent shell | `[Harness: message <number> from the CLI]` |
| Failure notice for a numbered message | `[Harness: your message <number> "<first words>" to <target> did not complete]` |
| Unnumbered `vibe agent run` from an Agent shell | `[Harness: agent run <run id> from #<caller session>]` |
| Unnumbered `vibe agent run` outside an Agent shell | `[Harness: agent run <run id> from the CLI]` |
| Callback of a finished run | `[Harness: callback of run <run id> from #<run's session>]` |
| Vault request outcome | `[Harness: Vault request <request id>]` |
| `hook_send` run queued by a release before `vibe hook send` became an Agent run | `[Harness: hook send <run id>]` |
| No recoverable provenance | `[Harness: background input]` |

This line replaces the released `From: #<session>` line, which named only the
source Session of agent runs and callbacks. The Harness routing block of the
injected system prompt says what the line means.

A person's dictated input (its Message metadata says `input: "voice"`, which the
hold-to-talk surfaces set) says `voice` in its line, independent of both switches.
It is a fact of that input, so it is rendered with the input, never in the system
prompt.
Dictated and typed inputs never share a batch (the input mode is part of
`message_merge_identity`): a merged Message keeps its first Delivery's metadata,
and each input carries one mode, so a queue that alternates them starts one Turn
per run of the same mode.

A person's line also names the terminal, independent of display switches:
`iphone_app`, `mac_app`, `browser` or `im:<platform>`; an unknown one is not
named. A Web terminal other than the main window adds its `surface` (`mini`,
`notification_reply`, or `ask_vibey`); a type available only from the client's
hint adds `evidence=hint`. The service prefers
the current authenticated session's device registry kind. These are presentation
facts, never authorization or hardware attestation. Unknown older clients keep
working. No device name, identifier, version, address, or credential is included.
The resolved metadata survives the same admission/hydration/steering/recovery
path as voice, and queue batches preserve one source label per input. See
[input terminal provenance](input-terminal-source.md) for the boundary contract
and MESSAGE-DELIVERY-341 validation.

## Scope

- Keep metadata structured through normal starts, queued batches, and steering.
- Share rendering across Codex, Claude, and OpenCode, preserving exact native
  reconciliation evidence and original user text.
- Preserve released queued inputs without duplicating their legacy metadata.
- Assert raw Message and Memory content independently of rendered backend input.
- Preserve the existing schema, delivery ownership, and ambiguity policy.

## Validation

Focused handler, durable-delivery, and backend tests must prove that waiting does
not freeze the clock, every real input path receives configured metadata, and
canonical content stays unchanged. Test sender/source restoration, merged input,
configuration switches, native reconciliation, and released pending deliveries.
No developer runtime restart is required for these tests.

## Review Decisions

At head `20a7d050b`, the first findings-bearing review identified three independent
boundary gaps: cached display switches, incomplete released attachment-error
formats, and steering preparation failures after durable attempt admission.
Keep the existing model and close each gap at its owner: refresh the controller's
mtime-guarded config at the shared render boundary, recognize released wire titles
and empty-body formats without rewriting content, and settle pre-write failures
as definitive refusals through the existing batch fallback. Only errors after
entering the backend adapter retain the conservative unknown-outcome policy.

The second findings-bearing head, `d7635351c`, repeated the legacy-parser class:
one finding showed that a greedy optional identity match could consume the start
of the immutable user body when only a timestamp had actually been added. The
two-head circuit breaker was evaluated before another patch. Full inventory:
`20a7d050b` had three findings (config reload, legacy body formats, pre-write
steering settlement); `d7635351c` had one (legacy prefix-boundary selection).
The first and third classes remain resolved. The orchestrator decision is to retain the
data model and close the parser's finite protocol: test every released time/user
switch combination against bodies beginning with those same prefix shapes, and
accept a prefix candidate only when its remainder matches the immutable body.
This replaces greedy boundary selection; it does not weaken body validation or
expand historical rewriting. Native dispatch and persistence owners stay unchanged.
