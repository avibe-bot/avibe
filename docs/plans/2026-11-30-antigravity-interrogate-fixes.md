# Antigravity: make reported outcomes match actual execution

One PR; baseline `4fe1bd9a6`, branch base `b01479b1c`. Deliver the fourteen owner-approved acceptance items below in that single PR. Items 12–14 supplement the initial eleven; item 14 establishes a policy decision mismatch, not an observed end-to-end bypass. Preserve other backends’ behavior unless the existing generic owner must select eligible providers or resolve the canonical executable. Do not redesign the UI, introduce speculative recovery paths, or change credential ownership. No real account tests.

## Acceptance contract

| ID | Observable invariant and contrast to verify |
|---|---|
| 1 | An explicit settings connection test uses the saved Antigravity auth mode, project and endpoint even while disabled; it neither enables the backend nor silently tests personal OAuth. An invalid configured key and a valid unrelated OAuth login must fail the selected test. |
| 2 | Explicitly resuming a session with a scope-default native agent binds the same destination the next ordinary turn uses; the selected source history survives. Do not make unrelated subagents inherit the parent transcript. |
| 3 | No steer write or accepted receipt after the predecessor’s terminal response has been read, even while earlier output is being delivered. Preserve genuine live handoff and its existing receipt semantics. |
| 4 | On transport EOF deliver already-read partial output in order before reporting one recoverable failure. Preserve deliberate teardown and existing cancellation ownership; no sleeps or retries as ordering fixes. |
| 5 | Owner decision: when Enterprise web sign-in falls back to the terminal, explicitly say Avibe cannot verify the terminal account type and the saved connection method has not changed. No refresh-to-complete promise, automatic adoption, or credential replacement on fallback, refresh, or cancel. Preserve supported web sign-in. Check both prior personal OAuth and prior API-key configurations. Truthful fallback is the accepted outcome, not Enterprise identity verification. |
| 6 | A connection test that discovers a different live catalog gives the user those model choices in the current panel and allows a successful retry without reloading. Keep account-cache isolation: never persist an unscoped OAuth catalog to achieve this. |
| 7 | Given the same native-agent definition, scope-default and explicit prefix agree on effective model/effort under the established precedence. Preserve explicit overrides and existing session isolation. |
| 8 | The native resume picker lists only eligible providers before imposing its limit: a disabled Antigravity peer receives no list request and cannot evict one of 25 eligible Discord rows. |
| 9 | An empty Antigravity CLI setting uses the catalog default `agy`, consistently in detection, doctor, lifecycle and fingerprint. Preserve explicit custom paths; do not create a second default-name registry. |
| 10 | A completed read-tool row shows the readable location and bounded text supplied via standard ACP fields, once; preserve existing raw output and diff rendering without duplicates. |
| 11 | A verified Antigravity Agent Platform connection gets truthful onboarding copy in both locales, with no Claude-specific claim. Keep Claude’s unchecked external-auth state distinct. |
| 12 | Raw child stderr is not copied into user-visible errors, failure records or normal application logs. Keep actionable process status/exit code. Cover the affected path with an inert test marker, not real credentials; prefer not forwarding arbitrary text to maintaining a credential regex list. |
| 13 | When a follow-up prompt is written and rejected before handoff is confirmed, the original running work cannot outlive Avibe's ownership unnoticed. Use existing prompt ownership/cancellation semantics; do not resend ambiguous input. Observe the original prompt, not just whether the reusable process is alive. Preserve ordinary successful handoff and one logical terminal result. |
| 14 | For an identifiable native tool permission request, an explicit denial by the existing shared tool policy is not converted into approval by the ACP adapter. Preserve normal allowed requests and existing malformed/stale request handling. Do not duplicate a policy table, weaken native hooks, or infer identities from display titles. Validate decision mapping with inert fixtures only, without performing a prohibited tool action. |

## Evidence and stop conditions

Extend existing tests at the owning boundaries with minimal fixtures. Demonstrate the intended baseline failure and fixed result, grouping cases only when they exercise one owner. Existing ACP/Antigravity suite, affected route/auth setup scenarios, real UI component tests, changed-file Ruff, UI build and any required desktop build are the local gates. Record what is not proven by a fake peer. Preserve local and production state, no unrelated changes, no migration or new persistence without an explicit decision. The orchestrator reviews the whole local diff before any push/PR. External exact-head review and CI follow in the one PR. Login-related merge is owner-held.
