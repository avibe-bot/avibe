# Managed file selection (#7545)

Allow an active Computer Use Turn to select one regular file in a positively
identified macOS Open panel. The owner can add local folders or remove them in Computer Use
settings. Downloads and Movies are the defaults. The selection path has no dependency on full desktop control.

The Controller checks exact-window identity, the approved driver inventory, a
fresh observation, and descriptor-relative file admission. It holds the window
and global selection leases until the driver settles. A short-lived private
policy carries the admitted roots and config stamp. A replacement proxy may
rename the session at the driver. The policy uses that driver name, while
Controller lifecycle and audit keep the Avibe Session. Policy and audit I/O
run off the Controller event loop. The driver checks the policy
again before acting. Turn end, cancellation, and script connection invalidation
revoke the policy. An uncertain dispatch is never retried automatically.

The CLI reports a handoff. The SDK can confirm a handoff only after an
application-specific callback accepts a fresh observation of the original window.
The callback observation carries no input tokens. Each Controller attempt logs
its outcome and path digest locally. The owner handles login and publication.

Verify the Controller against a fake driver, including stale picker identity,
revocation, transport loss, and older snapshots. Exercise path and owner setting
boundaries in test-owned state. The companion driver change owns native picker
attribution, input, snapshots, and packaging. Combined acceptance uses the real
picker in a disposable Chrome for Testing profile.
