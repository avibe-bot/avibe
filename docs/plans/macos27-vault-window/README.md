# Candidate: admit macOS major 27 to the Vault window

The candidate changes only OS admission: 26 stays admitted, 27 is proposed, and other majors keep the browser hand-off. Both admitted majors still need the exact signed `webcredentials:sandbox.avibe.bot` association and the WebKit hooks. Do not ship from these logs alone.

## Which code and which machines?

The three sibling transcripts are from the `gh-v3.2.12rc1` probe, commit `9fa6a36faa4aa14722533ab80045738b3ccbad82`, on arm64 macOS **27.2.1 (26B131)**. Only the disposable root line has been redacted. Xcode 27.2 (27B52), SDK 27.2, Rust 1.97.1; the locked all-features probe built successfully and `nm` found no `avibe_desktop_lib` symbols. Ad-hoc binary SHA-256: `57524ef88598235bd32f597865f6f57614bff58c2df386f1c4bd7ff9b6dca1b2`. The active transcript is from a separate foreground run. Inactive passed; shipping passed as a **negative** control (no marker or native child). Neither a signed positive control nor a real credential was involved.

The Rust probe, Python runner, entitlements and desktop lockfile match master `62e79af938d63918e9edb448d9cd85c1a6d7c75e`. The integration does **not** match: #4940 lets an installed Workbench's sandbox subframe navigate without opening the same route as a top-level page or download. It also extracts the shell navigation rule and adds `DSMOKE-005` and its negative control. A green rc1 window probe does not cover that change.

The existing [hosted job](https://github.com/avibe-bot/avibe/actions/runs/47562304554/job/145806179612) actually ran on `xcode-27`, arm64 macOS **27.0.1 (26A434)**, image `20261123.0387.2`. That was an iOS job, not a Vault pass. Use the existing desktop-shell job on both Mac hosts: assert host major at runtime, print exact version/build, run the three window modes serially, check symbols, and require the shell smoke on the candidate. DSMOKE reaches setup under the shell navigation rule; it does not ask for a passkey. Neither the SDK version nor a successful run on a previous SHA substitutes for this gate.

## Composer caret on xcode-27

The composer caret probe is skipped on `xcode-27` only. On that runner's 27.0.1 (26A434) image the capture showed no placeholder text even before the click: the darkest value was 247, versus 103 on macos-26. The measurement is therefore invalid there. It does not show that the caret is broken, and the failure has nothing to do with this change. macos-26 keeps the gate, with unchanged thresholds. Follow-up: restore the step on `xcode-27` once its capture shows the placeholder. Until then, the caret on macOS 27 is unverified.

## What the active run did not prove

The Workbench-hidden/covered tests are distinct from another Avibe window **fully covering the card**. AppKit did not report the latter as hidden. The log explicitly says the test did not check the return interval in that case. On uncover, a previously live card can be live immediately; do not promise a fresh two-second delay. This is an existing documented exception in `desktop/README.md`, not a check that passed. No input protection has been strengthened or relaxed here. If product acceptance requires a delay for every full cover, this candidate is blocked on a separate fix and a positive test.

## Signed acceptance (manual, not authorized by this proposal)

1. #4853 is open. The `desktop-updater` environment allows branch `master` and tags `gh-v*`/`v*`, not this PR branch. No PR secrets, local re-signing or alternate environment. After owner-approved merge and green exact-master backstop, a separately authorized TEST RC on that exact commit can provide a Developer ID signed/notarized artifact. A manual master package is useful only if it actually carries the verified release identity, profile and entitlement. Fail closed on an ad-hoc artifact. No tag, installation or TestFlight is part of this change.
2. Reserve an **isolated test Mac or disposable OS account with a separate non-syncing test credential provider**, never the daily user's iCloud Keychain, Vault or profile. Obtain explicit approval for the foreground and installation; otherwise leave acceptance pending. Record artifact digest, commit, host build, signing verification and sandbox association, not credential identifiers, keys, PRF bytes or screen contents.
3. First cancel creation in the system sheet: no usable protected item. Then create a test-only protected item and confirm it can be locked. Cancel unlock: it stays locked and no pending action completes. Unlock with that same test passkey after relaunch and verify recovery by using only a harmless test item; changing the test credential must not unlock it. Check focus and the documented return interval after dismissing the sheet. Exercise browser hand-off on a non-admitted build with the same isolated fixture; confirm the in-app marker is absent and cancellation there also preserves state. Record outcomes only; remove the disposable account/fixture after owner approval.

Do not promote the PR or call the entire 27.x series or signed PRF verified on the basis of these two machine builds. If CI cannot establish the required native window and navigation results, keep the proposal in draft and the existing shipping allowlist unchanged.
