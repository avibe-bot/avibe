# Surface text pull implementation contract

Integration base: PR1a `c96cbdf1170e7fa692344017da90ff7a0bbb749a`.
Original red-test base: `59c24c2d4854a737ddbac4eec0237eb80767e2e4`.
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


## Security prerequisites (local follow-up)

Continue from reviewed pull head `349a751e96edba6eb39fd1802bfaf7bab3d03156`.
The orchestrator approved the existing Controller UDS kernel peer seam, not a
new listener. Extract strict UID/PID/executable identity while preserving the
legacy caller compatibility gate; share the #6810 PID classifier with TCP.
Controller management checks it before body/mutation and performs redemption
inside the admitted call. Client provenance never conveys process authority.

Persist credential policy/generation in the existing manifest without migration
changes. Capabilities remain runtime facts. Reject legacy/malformed credentials
with 401; preserve actual storage failure as 503. Check existing binding and
epoch retirement ledgers to survive old reset writers and restored config.

The adapter A/B choice stays open. The common policy seam receives original
loopback endpoints plus caller classification. Production adapter and Controller
relay/direct admission both remain refused; test policies alone allow sockets.

Security matrix first ran on unchanged production head: 42 failed, 1 passed.
The passing case covered the existing fixed storage failure. Two additional
old-reset regressions failed before adding the binding tombstone check (one
revival, one incorrect 503). Exact evidence and review inventory remain in the
scratch ERRORS.md. No push/PR/live action, PR1a migration edit or change to the
reserved-Delivery revocation policy is authorized.

The reset matrix also binds credentials to the existing installation identity:
old reset versions delete it even when they know no Surface epoch. An isolated
regression failed before this change, and the real hermetic reset pipeline now
covers registration both before and after pairing with the Surface hook disabled.
A real-socket capability regression also failed before preserving the runtime
manifest's additional capabilities in text-ready receipts.

Verification before fresh security review: relevant broad suites 490 passed,
8 platform skips; after the installation-identity change, Surface/IPC/process/
reset suites 240 passed, 8 platform skips. The final ready-capability change is
covered by a subsequent complete Surface run. No remote CI or push was run.

Final complete Surface suite: **95 passed in 26.28s** (`security-surface-final.txt`).
Changed-Python Ruff and diff whitespace checks passed. Fresh security review pending.

Fresh security review at `52a03dd3ea` found one P2: the Controller context
omitted the independent UI PID from process roots. Both runtime PID paths now
participate in the shared classifier. Two focused regressions failed before the
fix, including actual sibling Controller/UI processes plus an unrelated Owner
process, with no mocked PID/ancestry. The review's P3 EOF blank line is removed;
verification now includes committed base-to-head whitespace checking. The
findings/dispositions and exact-head follow-up are recorded in ERRORS.md.

The pull follow-up at `349a751e96` and security follow-up at `7586378470`
both received independent clean reviews. The four implementation commits are
replayed onto the integration base above, retaining migration 0158, the lazy UI
imports, and master local-caller behavior with the shared PID classifier.
The original clean head is preserved at
`refs/backup/surface-v1-text-poll-pre-rebase-75863784`. Integration validation
and the new full-diff exact-head review are recorded in the external ERRORS.md.
Production peer policy remains deny-only; no push or live operation is authorized.
