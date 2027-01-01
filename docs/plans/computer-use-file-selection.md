# Managed file selection (#7545)

Allow an active Computer Use Turn to select one readable regular local file in
a positively identified macOS Open panel. The owner uses the existing Computer
Use switch. No per-use approval or folder settings are needed. Full desktop
control is independent.

The Controller checks exact-window identity, the approved driver inventory, a
fresh observation, and descriptor-relative file admission. It refuses symbolic
links, hard links, network mounts and Finder aliases that could redirect Open.
The driver can attach proof to an existing blocked observation or a readable
observation. Public callers see only a selector availability flag. The
Controller retires the old input authority before selection.

The Controller holds the original window and global selection leases until the
driver settles. The short-lived private lease binds the nonce to the driver
session, exact window, picker and file identity. It contains no file path.
File admission, lease and audit I/O share one worker separate from ordinary
Computer Use. A delayed file open releases the session and target leases after
Stop or an admission deadline. The Controller refuses new file selections
until that worker finishes and disposes of any late descriptor. Ordinary
observations remain available. A failed audit write blocks further selection until the audit can
be written again. Turn end, Stop, cancellation and script
connection invalidation revoke the nonce. After an uncertain dispatch the
Controller verifies revocation, then waits for proof that the native action
coordinator is idle or the old daemon generation is retired. At release, the
Controller verifies that the current proxy and driver generation are still
the ones supplying the proof. It never resends the uncertain operation.

The CLI reports a handoff. The SDK can confirm a handoff only after an
application-specific callback accepts a fresh observation of the original window.
The callback observation carries no input tokens. Each Controller attempt logs
its outcome and path digest in a rotating local log. A person can handle a
still-open panel with the existing notice and `waitForDialog` readback. The
owner handles login and publication.

Verify the Controller against a fake driver, including stale picker identity,
revocation, transport loss, and older snapshots. Exercise file boundaries
and both observation shapes in test-owned state. The companion change (#7563) owns native picker
attribution, input, snapshots, and packaging. Combined acceptance uses the real
picker in a disposable Chrome for Testing profile.
