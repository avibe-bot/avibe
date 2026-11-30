# macOS Show application entries

## Behavior

The Desktop Show share panel offers **Install as App** for its authenticated
`/show/<session>/` surface on macOS, including instance viewers without management
access. The host supplies the route it actually opens; generic access and
management flags do not select an installation route. Installation
creates a local application entry bound to the native instance identity and
Show identity. Repeating installation is idempotent; deleting an entry does
not delete its Show. The installed state offers **Show in Finder**.

Each opening of the share panel reads the exact entry through the native
`desktop_show_status` command. It reuses installation admission and validates
the receipt, application key, host, bundle identifier and existing signature.
It returns only an installed boolean; absence is distinct from an unreadable,
invalid or mismatched record. Reading creates, repairs and removes nothing,
never launches Finder and never selects an instance. Closing, target changes and
unmounts invalidate pending UI reads, including when the exiting popover remains
mounted. An in-flight install/reveal continues to own its busy state until it
settles; its late result cannot overwrite a reopened panel's newer read.
An earlier read cannot overwrite a successful explicit installation.
Errors reuse the existing load-error/retry
presentation instead of claiming that an entry is missing.

New application basenames keep the existing character substitutions and
80-character cap, then reserve a UTF-8 byte budget for the complete stable-key
suffix so the full component is at most 255 bytes. Truncation keeps complete
Unicode scalars. The Show title, displayed bundle title and stable key are
unchanged; an existing receipt continues to select its recorded application
path even after the title changes.

Recipients opening a shared `/p/<share>/` URL retain the existing Safari
**Add to Dock** guidance and that exact URL. Their system entry is a Safari
web app, not an Avibe instance launcher. Native installation rejects shared
documents before creating files; old shared receipts are rejected before
instance selection. No link is published and no sharing permission changes.
Safari manifest identity, start URL and scope retain the original route, whose
existing online admission and revocation checks still apply.

The entry starts its Avibe host and delivers a nonsecret target key. Avibe
owns the independent Show window, menu bar and running application indicator.
Opening an existing target restores its window without replacing its document
or another Editor's draft. Installation does not modify the user's Dock.

The existing coordinator owns startup, instance selection and continuation.
Receiving a click is distinct from accepting it: an in-flight operation settles
before the latest waiting click can be accepted. The native Account document
owns protected departure, login continuation and consent. Recovery codes remain
visible until explicitly acknowledged; subsequent continuation targets only the
latest valid click. Failed exact-resource retirement blocks further delivery.

## Window retirement settlement

Every retirement entry point registers the exact AppWindow object before
waiting: confirmed user close, candidate discard, observed destruction,
invalidation and parent replacement. Registration is idempotent by object
identity; labels only locate the native handle and never identify a result.
An invalidation batch is registered synchronously under the registry lock.
Waiters clone the registered objects, release that lock, and join each object's
single cleanup owner. Parent replacement includes already-retiring objects
belonging to the exact parent/physical receipt.

The existing cleanup lock and cached result live with that object. A detached
task publishes the result even if a waiting caller is cancelled. Failed work
remains discoverable and is not retried. Success removes only that object's
record and matching live/document indices; an old completion cannot remove a
successor that reused its label. A destroyed or physical-only window without
an observed WebView cleanup remains a failure, not evidence of erased data.
User cancellation still starts no retirement. Store erasure, authentication
and process-exit policy are unchanged.

## Evidence and provenance

The implementation was validated at
`d64461be263eebac131ad23473604f5f37fba159`. The publication change carries that
product snapshot onto master, retaining unrelated master translations. Local
investigation history, machine paths, receipts, binaries and logs are excluded.
The checked-in fixtures create synthetic services and temporary state; they
do not require production accounts or certificates.

The PR follow-up applies Rust formatting and preserves literal colons in the
native target grammar, while HTTP metadata requests remain URL-encoded.
Identifiers containing percent signs, path separators or spaces remain rejected.
The colon consumer invokes the actual native install command from a trusted
Runtime WebView, runs the embedded Swift installer, checks its sealed entry and
receipt, then delivers that receipt's key to the native opening path. Only host
executable discovery points at an inert fixture bundle; no receipt is pre-seeded
and no Finder or foreground operation runs. This supplements, rather than
relabels, the earlier visible ordinary-ID acceptance.

On November 30, 2026, an isolated normal Desktop application with a synthetic
owner and private test Show completed this visible macOS path:

1. Use the actual share component and installer to create an entry from empty
   entry/receipt directories.
2. Observe Installed and use Show in Finder.
3. Exit only the test host, then open the generated entry through Finder.
4. Observe the correct instance and Show in an independent visible window.
5. Enter disposable text, reopen the same Finder entry, and verify the same
   host/window, foreground activation and retained input.

The test host, generated entry and synthetic service were cleaned up. Archived
window captures cover cold opening and retained input. The initial installed
panel was observed through accessibility and its generated receipt; its
temporary screenshot was not retained.

Fourteen native offscreen Show consumers passed at the validated snapshot,
including actual React/Monaco draft retention, bound login, recovery-code
protection, latest-click replacement, consent, cancellation and cleanup-failure
blocking. Queue and UI tests cover explicit listener readiness, one resend
after known non-delivery, and exact-token protected refusal. A dispatched
approval remains owned by its existing approver.

## Open limitations

The next authorized visible candidate acceptance should additionally install
from the share panel, close/reopen it, reload the page, and verify
**Installed / Show in Finder** without another install. Remove only that
test-owned entry, reopen the panel and verify **Install as App**. Check another
Show/current instance does not inherit the state and that read errors remain
errors. The offscreen real-component/installer tests cover these state changes;
they do not replace this candidate's visible Finder acceptance.

- Remote-to-local switching previously stopped safely after erasure completion
  when the retired remote store still read back nonempty. A bounded diagnostic
  did not establish the cause or close this issue. Cleanup protection remains.
- A direct native paired-password return test fails on both the validated
  snapshot and an earlier snapshot. Its cause remains undetermined; a passing
  actual AccountApp login follows a different consumer path.
- Synthetic owner verification does not establish real-account/provider login,
  revocation, or a production Controller/Runtime deployment.
- Native Shared/Limited identity continuation is outside this PR. Recipients
  use the existing Safari route. Synthetic server/browser checks cover its
  metadata and revocation; actual Safari Add to Dock, quit/cold launch and
  real-account authorization/revocation remain unverified.
- Dock clicking, minimized-window recovery, and signed distribution acceptance
  remain unverified. Generated entries use local ad-hoc seals; this is not
  Developer ID signing or notarization. No system safety settings were changed.

These are review/release decisions, not waived failures or claims of complete
feature acceptance. The independent iOS Home Screen entry is a separate change.
