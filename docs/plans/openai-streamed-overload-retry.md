# OpenAI streamed overload replay

## Background and goal

The engine hands a Responses stream to the gateway at first model output.
Ordinary recovery therefore cannot replay a later overload without duplicating
text or tool calls. The gateway can replace an attempt only while its output is private.
The change belongs to the shared Model Hub, not a Desktop or Agent adapter.

## Change contract

With automatic recovery enabled, the gateway buffers the first streamed
`openai_responses` body until the first nonempty text/refusal delta or client
call (including the opening tool item). Reasoning alone stays private. At that
boundary the gateway forwards the prefix and streams the rest of the same
attempt immediately. No subsequent failure can replay it. OpenCode holds the
whole attempt through settlement to avoid duplicating tool execution on retry.
Only a fully private body with an exact overload or transport failure (below)
permits a single replay.
The overload requires all of:

- an HTTP 200 stream with recognized model output;
- its classified failure is `server_error`, and its wire type/code candidates
  name only `server_error` (excluding the root `type:error` envelope selector);
- its bounded wire message, before display sanitization or whitespace folding,
  is exactly
  `Our servers are currently overloaded. Please try again later.`

This is protocol-based, including OpenAI-compatible custom Sources; it is not a
vendor-label or Desktop switch. Other errors and protocols keep their original
outcomes. OpenCode also waits for the terminal on success. No non-streaming request changes.

The failed body is discarded, and normal configured routing/recovery chooses
the next attempt. A ready backup proceeds immediately; a sole cooling Source
waits for its normal eligibility. This remains one pending inference request:
the original 120-second admission window and half-open ownership never reset.
An already admitted inference may finish beyond that window.

Only one **private stream replay** is allowed per gateway request. The next
resolved stream is forwarded normally, including its partial output if it
fails; it is not buffered/replayed again. Ordinary pre-output retries retain
their existing budget, so total upstream attempts need not be limited to two.
If no retry can be admitted, only the resolver's terminal error is delivered.

For an HTTP 200 Responses `error` event (`type:error`) with machine code
`upstream_http2_stream_error` or `upstream_stream_read_error`, the gateway instead
immediately resends the full request to the same eligible Source/model/identity.
The code may be at the root or under `error.code`. A `response.failed` event
with `response.error.code: upstream_stream_read_error` uses the same path;
a nonempty or malformed terminal output snapshot cannot prove that no hosted
execution took place. Conflicting codes or prose alone never grant replay.
A failure before the first output uses the same spool.
The first body must still be private, with no observed provider-hosted tool
call item or progress event; merely declaring a tool is not execution.
Stateful continuations and background work are not replayed. This is not a
Turn rerun and sets no shared cooldown. Stop cancels the wait. On success
only the replacement is delivered; a failed replacement is final.

The gateway logs one `Responses transport failure` line per matching stream:
`text_delivered=no` for a still-private spool, `unknown` when the gateway
cannot tell what reached the person's surface, `hosted_tool_seen`, `resent`,
and `resend_outcome` (`not_resent`, `succeeded`, `failed`, or `canceled`). A
write to Vibey is not a display receipt. No model text or request data is in
this line. Both kinds of replay share the same one-attempt allowance.

## Ownership and implementation

- `resolve_with_recovery` retains its `RecoveryRequest` while a gateway callback
  prepares the resolved response. A callback may return a settled retry outcome
  to resume that same loop; final completion clears progress once.
- The gateway owns the adopted handle and spool before any awaited operation.
  Spool I/O and cleanup run off the controller loop with cancellation-safe
  ownership. RAM is capped at 256 KiB; larger bodies spill to a temporary file.
  The complete replay buffer is capped at 128 MiB; exceeding it is a local
  delivery failure, never permission for another upstream request.
- Service settlement records the discarded overload as a failed fallback
  attempt and applies its normal Source cooldown, but does not project a final
  Turn failure. The actual upstream `stream_started` fact remains true. Hidden
  output from this discarded overload does not clear an existing recovery
  streak or emit a recovery-success event.
- Each upstream attempt is metered once. Only after settlement/metering and
  discard does the gateway clear its attempt-owned state. Cancellation while
  buffering, waiting, or sending the next body still owns cleanup.
- Only the final admitted producer supplies response headers. A pinned Vibey
  continuation is never replayed on another Source: existing `pin_unavailable`
  handback asks its caller to re-render portable content instead.
- A spool failure is a local delivery failure, not replay permission or evidence
  against the provider. Upstream usage is retained. If closing a still-live
  producer yields no protocol terminal, settlement records that local ending
  without fabricating an upstream outcome; admission and transport are released.

## Known by design

- OpenCode alone waits for the initial stream to end before seeing text or
  client calls. A discarded attempt cannot expose a tool to that caller.
- Provider-side hosted tools may already have run, and the provider may bill
  both attempts. This does not provide exactly-once upstream execution.
- Each spool uses at most 128 MiB of temporary storage. A full/unreadable
  temporary disk or a response exceeding that cap ends the request locally;
  temporary files are closed on every owned exit.
- No route/config/credential changes, schema migrations, deployment, service
  restart, or live upstream experiment is included.

## Validation

The owner-boundary tests use real loopback HTTP, the production engine client,
and the gateway; all credentials and state are synthetic and test-owned.

- `MH-RETRY-OVERLOAD-001`: exact root/nested error matrix, custom and OpenAI
  Sources, retry success/failure, lossless nonmatches, distinct usage and
  provenance, real Vibey fallback origin and pin handback, other protocols.
- `MH-RETRY-OVERLOAD-002`: OpenCode withholding output, disk rollover, disconnect during
  buffering/recovery wait, local spool write/read failures, and the size cap.
- `MH-RETRY-OVERLOAD-003`: earlier pre-output refusal and streamed overload share
  one recovery clock and failure streak; expired admission exposes no discarded
  bytes and an overload cannot announce recovery merely by producing hidden text.

`MH-RETRY-HTTP2-001` also gates the upstream on downstream delivery of text
or a tool start and checks that a subsequent error never repeats the request.
Adjacent recovery, inference-wait, L3, and Vibey consumer tests are also run.
Exact-head Codex review and CI remain delivery gates.
