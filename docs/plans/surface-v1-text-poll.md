# Surface text pull implementation contract

Base: PR1a `59c24c2d4854a737ddbac4eec0237eb80767e2e4`.
Frozen push model: `a89a3391026e48ba5adb7f097ed01888c0a69d38` (reference only).

The former server follower and client recovery shared observation ownership and
silently lost speech on reconnect. Replace that model with explicit frame reads
and a single recovery owner: the adapter. Reuse durable admission, Delivery,
SessionTurnManager, committed-message attribution and presentation projection.
No server observation lifecycle survives a frame response. Pagination references
are bounded opaque connection-local data, not attached observers.

Flow: caller STT -> authenticated input -> atomic request/Delivery reservation ->
ordinary dispatch -> committed Web result -> explicit authorized page -> client
revision/sentence deduplication -> caller TTS. Status is a pure read independent
of projection failure. Different Surface identities never merge materialized
input messages; only durable admission facts authorize a recipient.

Authoritative error matrix and red evidence live at
`~/.avibe/scratch/voice-surface/ERRORS.md`; the former contract is archived beside
it as `ERRORS-push-frozen.md`. Runnable contract: `docs/surface-text.md` and
`examples/surface_text.py`; synchronized scratch quickstart uses the same text.

Verification: write the matrix first; demonstrate unchanged-base failure; run
focused and broad admission/dispatch/Delivery/speech tests, changed-Python Ruff,
and diff check. Fresh read-only Claude review after implementation. Any finding
of hidden server observation, two recovery owners or reconnect baselines stops
this lane for orchestrator diagnosis before patching.

No push, PR, merge, install, live activation or device operation is authorized.
The five process/credential/capability/executable security gates are unchanged;
accepted durable work is not automatically retired by revocation.

## Local evidence

The unchanged-base matrix failed before production edits (28 cases; expanded
32-case replay also failed). Final focused suites: 42 passed. Relevant broad
suites: 928 passed, 43 existing environment skips, 37 subtests passed. Changed
Python Ruff and diff whitespace checks passed. Exact logs and the error table
are retained with the scratch contract. Fresh independent review is the next
gate; GitHub CI/Codex review and all security/live gates remain outstanding.

Fresh Claude review of `5495b1c717` found no blocking or model-breaker defect.
Three P3 findings were addressed: correlate unhashable frame types, preflight
Unicode wire bytes in the client, and remove the unused internal withheld flag.
Their new regressions failed before the fix; the final Surface suite passed
45 cases. All three dispositions and residual limitations are in ERRORS.md;
exact-head follow-up review is pending.
