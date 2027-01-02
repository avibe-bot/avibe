# Pinned Cua Driver Patches

Avibe consumes the MIT-licensed `cua-driver-rs-v0.31.0` source at commit
`5272e492d61b96caf08e3bf434d91126c1f3dccc`. The release binary is not used
for this variant. The package workflow downloads the pinned source archive,
verifies its SHA-256, applies the patch recorded in `sources.json`, builds the
requested macOS target, and records the resulting provenance.

## Passive macOS dialog evidence

The macOS patch chain applies `0004-macos-dialog-evidence.patch` after the
shared native desktop foundation. It adds bounded, read-only dialog
correlation to degraded window observations, related existing background
refusals, and PID-scoped current-screen window queries. Positive results
carry the content-free `blocked_by_dialog` contract. They supply no action
target, image, or input token. The existing managed tool inventory and both
platforms' released snapshots keep their original bytes. The ordered patch
chain, including the dialog patch digest, is part of native build provenance.

The native AppKit fixture acceptance is opt-in and requires an isolated GUI
session with existing grants. No fixture requests real system authorization.

## Managed tool policies

macOS uses `policy-macos.yaml`: the delivered 29-tool roster followed by
`invoke_menu`. Windows keeps the byte-identical `policy.yaml` and its existing
29-tool snapshot. `sources.json` names the macOS policy at the top level and the
Windows policy under `driver.windows`; preparation checks each against its own
snapshot. Both desktop bundles retain the runtime resource name
`computer-use/policy.yaml`, selected from the platform-specific source.

Adding the macOS command does not change the definitions of the original
29 tools or expand any previously approved snapshot's tool set. Snapshot
approval remains digest-specific, including released 28-tool versions.

The release verifier keeps current prepared/packaged provenance pinned to the
current manifest. When verifying a historical macOS driver-schema-2 or Windows
inner-signed schema-5 / non-inner-signed schema-4 sidecar whose profile
differs, it requires the requested release tag to resolve locally to the
caller's exact source commit and compares the complete profile with that
commit's source manifest. These two Git reads disable lazy fetching and object
replacement for their own subprocesses. Missing local history refuses without fetching.
This verifier-only compatibility path does not admit old profiles during
preparation or recording, and does not bypass signature or asset-hash checks.
Windows inner-signed schema-5 retains its complete patch-order/chain and
installed-payload checks, and older non-inner-signed schema-4 records retain
their original patched-driver validation.

## `avibe-macos-invoke-menu-v4`

Patch: `patches/0001-macos-raw-single-click.patch`

This patch adds the opt-in `click.click_mode` selector:

- omitted or `"auto"` preserves the existing AX-first `count=1` behavior;
- `"raw"` is accepted only for an exact `pid` and `window_id`, window pixel
  coordinates, background left-click delivery, `action` `press` or `click`,
  `count=1`, no modifiers, and no element or portable target;
- `"raw"` bypasses the macOS pixel-path AX hit-test/`AXPress` optimization and
  uses the existing routed CGEvent path;
- unknown values and invalid combinations return structured
  `invalid_arguments`.

The patch also changes macOS `launch_app` for an already-running application: it
sends `kAEReopenApplication` (`aevt/rapp`) while preserving `activates=false`;
cold launches and explicit new-instance launches continue to send
`kAEOpenApplication` (`aevt/oapp`). Bundle-ID and name lookup share this event
selection. The URL handoff path remains unchanged.

The patch also adds the test-owned AppKit hollow-AX target and its ignored
background acceptance harness. The target reports AX presses separately from
native `mouseDown`/`mouseUp` delivery, so the acceptance can prove one raw
mouse pair and unchanged default behavior without relying on the tool result
alone.

For embedded serve mode, the patch also makes parent-liveness shutdown
terminal: stdin EOF removes only the socket bound by that process, removes its
PID file, aborts accepted connection tasks, and drops the Tokio runtime without
waiting for non-cancellable platform work. After that cleanup,
`std::process::exit(0)` terminates the helper even when the macOS cursor
overlay owns the main AppKit run loop. Its shutdown diagnostic is best-effort
because parent death also closes the shell-owned stderr pipe. The terminal path
leaves process globals intact because abandoned tasks may still reference them
until process exit. Explicit daemon shutdown keeps the existing graceful drain
and global teardown. The default process test keeps the cursor overlay disabled
so ordinary `cargo test` runs remain hermetic; the overlay-enabled macOS variant
is ignored and reserved for an explicit logged-in GUI acceptance run.

The C1 addition bounds AX window resolution and retains structured diagnostic
facts for exact current-Space windows. A known visible dialog whose ownership
cannot be resolved reports `app_dialog_unresolved`; unknown or off-Space cases
retain `off_space_or_ax_unresolved`. Recovery is observation-only and grants no
input authorization: it does not install action ownership, enable click/type,
retry an actuator, or escalate to foreground or pixels. The existing input
admission remains authoritative.

The delivered C1 variant changed only `get_window_state.description` in the
managed macOS metadata. This variant preserves all 29 delivered definitions,
including `right_click`, and adds the full `invoke_menu` definition on macOS.
The snapshot is captured from the canonical SDK inventory with desktop
preparation and cursor disabled, and no registered host tools. The built helper's
`dump-docs` is checked against all 30 allowed descriptions, input schemas, and
three emitted annotation hints. It does not expose output schemas, capabilities,
risk, or open-world hints; those fields come from the full canonical inventory.
Full native MCP transport capture and live AX/dialog acceptance remain deferred.
An ad-hoc arm64 metadata artifact is not signed/notarized Desktop acceptance.
Windows native security acceptance remains the existing Windows CI responsibility.

### One-call application menus on macOS

`invoke_menu` resolves an exact PID/window and a live application-menu path
inside one call. It retains upstream foreground preparation and restoration
attempts. The resolver excludes the menu bar's first native child by object
identity regardless of its title, and refuses extras/status menu ancestry,
foreign or incomplete ownership, ambiguous matches and unreadable enabled state.
Every intermediate node needs positive submenu proof before navigation; an
ordinary command with extra path segments is not invoked. Exact target readiness
and current menu-bar identity are rechecked after the reads and immediately
before each semantic action. There is no pixel/key fallback or automatic replay.

On macOS only, the new command joins the existing desktop-action coordinator and
desktop-input authorization adapter, including the existing self-PID admission.
Its canonical risk metadata is R1 with active enforcement. Windows authorization,
coordinator membership, policy and full tool definitions remain unchanged.
The current macOS policy does not alter old 28/29-tool snapshots or grant the new
command to previously released helpers.

This is not a whole-driver cancellation fix: cancelling a waiter may release the
existing coordinator while its blocking native worker continues. Cross-process
AX reads and actions are not atomic. Restoration is attempted, not verified;
partial navigation or preparation may already have effects when a later check
fails. The caller must observe the target again to verify the command's outcome.
No restrictions are added to existing key/input tools or ordinary value controls,
and the archived multi-call/context-menu scheme is not part of this patch.

The upstream investigation found no consumable maintainer-accepted contract
with these semantics. The relevant discussions are:

- [PR #3922](https://github.com/trycua/cua/pull/3922)
- [PR #3539](https://github.com/trycua/cua/pull/3539)
- [PR #4632](https://github.com/trycua/cua/pull/4632)
- [PR #4208](https://github.com/trycua/cua/pull/4208)
- [Issue #4350](https://github.com/trycua/cua/issues/4350)
- [Issue #2874](https://github.com/trycua/cua/issues/2874)

The exact patch SHA-256, source archive SHA-256, tool snapshot SHA-256,
contract, and upgrade plan are duplicated in `sources.json`. The reopen hunk is
tracked by upstream PR #6198 and is removed after a release containing that
contract; the raw-click and parent-liveness hunks have independent upgrade
conditions. The release
provenance uses schema 2 and includes those hashes plus the prepared binary
hash and post-signing packaged hash.

When an upstream release includes the running-app `rapp` launch contract,
remove only that hunk. Keep the raw-click and parent-liveness hunks until their
corresponding upstream contracts are released. Otherwise, rebase the single
patch onto the next pinned source commit, rerun the fixture and lifecycle
acceptance, refresh the source and snapshot hashes, and review the Avibe
forwarding admission again.

## macOS desktop control foundation

Patch: `patches/0003-macos-desktop-control.patch`, applied after `0001` on
macOS only. The package records and verifies both files and their hashes in
order. The base patch and the released policy/snapshot digests retain their
previous meaning. This patch does not expose either desktop tool in any
shipped managed policy.

The driver takes one visible WindowServer inventory with all layers and stores
display geometry, input focus and a screenshot per active display. Desktop
input uses single-use, session-owned frames. The driver checks a current
WindowServer inventory against the observed target and verifies the focused
window for keys. Coordinates are local to one image and converted using that
display's own geometry. The checked input path no longer blocks system
consent, credential, Avibe, Settings, password, or browser surfaces, and it
does not stop while secure input is active. Capture admission blanks Avibe's
own windows — the desktop app and the Vault, and in a browser the local
Workbench (including its Vault and Show pages), the addresses this Avibe is
reached on, and every `*.avibe.bot` / `*.avibe.tech` page — from the screenshots
sent to the model. Blanking a browser page is best effort (a page whose URL
cannot be identified in time is shown); every other window on screen is
captured, except windows macOS cannot attribute to an app, which are left out
of the image.
Window capture and event delivery are separate system operations; the result
does not claim that dispatch verified the intended UI effect. macOS
scene/capture failures use `desktop_scene_unavailable`, while
`desktop_unavailable` remains the Windows locked-or-unavailable-desktop refusal.
Desktop drag requests map and verify both `from` and `to` across displays
(allowing bare desktop at `to` only when both observed and live stacks agree),
audit both endpoints, recheck live policy across drag steps, and release the
mouse button via a pre-allocated release event and RAII drop guard once
`mouseDown` has been posted. The window-scoped drag tool is unchanged.

The future host integration must provide a managed ceiling listing both
tools and the absolute `AVIBE_MAC_DESKTOP_CONTROL_POLICY` path. The file must
be owner-private and contain `enabled`, `revision`, `protected_local_ports`
and canonical `protected_origins`. Only the controller supplies these
values. It must rotate `revision` when opt-in or origin protection changes,
remove or replace the file to revoke access, and use the actual Workbench,
Show and Vault endpoints. The driver appends an owner-private
`desktop-input-audit.jsonl` alongside it before dispatch and refuses when an
audit record cannot be written. The audit contains session, time, action,
window title and pointer position, without typed text, URLs or screenshots.

`prepare-cua-driver.py --test-macos-desktop-control` verifies the archive and
ordered patches and runs the noninteractive native tests in a temporary
home. The suite does not launch apps or synthesize input. Enablement, GUI
delivery, display layouts and Chrome/Safari accessibility still need a
disposable macOS GUI session that already has the required permissions.

`0004-macos-dialog-evidence.patch` supplies passive detection of exact-window
blockers. `0006-macos-dialog-continuation.patch` uses that evidence to check for
dismissal on the original Space. Its private read returns only a clearance
status and the window it was asked about: the daemon and the proxy refuse an
observation that names no window. A hidden old window still counts as open,
except a sheet the driver saw on its parent while it was open, once that parent is
visible and carries no sheet: Chrome keeps its closed panel that way. The driver's own cursor window
never counts as a dialog. The
script Controller owns the wait and must take a fresh observation of the original
window afterward. Both patches apply only to macOS.

`0008-macos-desktop-hit-test.patch` follows `0006` on macOS only. AppKit's
`windowNumberAtPoint:belowWindowWithWindowNumber:` resolves each pointer
recipient, not the first covering rectangle. Keep the complete capture stack:
a shaped window can pass a click through at one point and take it at another.
The live recipient must exist with identical metadata in the observed frame,
and each observed cover at that point must still be unchanged and above it.
A new intercepting window or dialog, a moved, resized, raised or closed window
that changes the target, or a popup caught after the first read or cursor move
refuses with `desktop_target_changed`. The frame records no historical hit
mask: a pre-existing shaped window can change that mask before the first
input check without changing WindowServer metadata. Only a negative-layer
hit outside the live inventory can count as bare desktop for a drag end.
An unknown hit fails closed. Both immediate reads and subsequent guards must
agree on the audited window IDs. An initial mismatch stops before audit or
input; a later change stops the next guarded press but cannot undo an audit,
cursor movement or earlier press. Observation and event delivery are not atomic.

Foreground delivery is the unpatched driver's own `delivery_mode:
"foreground"` rung, and window activation is its `bring_to_front` tool. Both
are forwarded unchanged since #3050; neither is an implicit fallback for this
patch, whose raw selector stays background-only.

## Whole-desktop typing (macOS and Windows)

`0009-macos-desktop-typing.patch` follows `0008` on macOS. Windows includes
this behavior in `0007-windows-desktop-control.patch`. Both accept 1–500
Unicode scalars per `type` action. The full scene and target checks remain
before and after the audit and before the first key. Each subsequent macOS
piece or Windows key rechecks frame expiry, live policy and Accessibility
(macOS) or token/desktop availability (Windows), then only the visible focused
window. macOS checks Screen Recording at dispatch entry and before capture,
not between pieces. On macOS, observation and typing use synchronous
system-wide AX focus, rejecting explicit WindowServer disagreement even
without an AppKit event loop. The focused window's PID,
window ID, layer, app name and bundle ID (macOS) or process image (Windows)
must still match. Windows also rechecks target integrity. A changed document
title or resized editor alone no longer interrupts typing.

For every app, macOS packs whole Core Foundation grapheme clusters into
pieces of up to 16 UTF-16 code units, reusing one event source for Unicode
text. A single 17–20-unit cluster gets its own piece. Only a cluster beyond
CGEvent's 20-unit limit splits at scalar boundaries into pieces of at most
16 units. Each Return is a separate piece.

Focus checks and posting are not atomic. If focus moves to another window
of the same app (same PID) during a post, that window can receive at most
one in-flight piece before the next check stops typing: normally up to 16
UTF-16 units, or one intact 17–20-unit cluster. A newly focused app with a
different PID receives zero characters: `SLEventPostToPid` and its
`CGEvent::post_to_pid` fallback both target the verified PID.

An interrupted `type` reports `characters_sent` alongside `dispatched: null`
in the fresh frame's `refusal`, or in the driver error when there is no fresh
frame. `desktop_input_failed` also carries the count for typing. It measures
the dispatched input prefix in Unicode scalars, not verified document edits:
CR and LF each send Return, while CRLF sends one Return and counts as two.
On macOS only successfully posted pieces count, so skipping `characters_sent`
scalars of the original input leaves the exact unsent suffix.
Pre-dispatch refusals and other actions omit the field. No automatic retry,
tool snapshot, policy or profile marker change is involved.

## Windows desktop control

Patch: `patches/0007-windows-desktop-control.patch`, applied after `0001` and
`0002` on Windows only. The Windows manifest and build provenance record all
three patches and their digests in order (`0001` → `0002` → `0007`). The base
Windows policy (`policy.yaml`) and 31-tool snapshot
(`tools-windows-v0.31.0.json`) remain byte-identical; this patch does not expose
either desktop tool in the default managed policy.

Registration of `get_avibe_desktop_state` and `avibe_desktop_input` requires
embedded mode (`CUA_DRIVER_EMBEDDED=1`), a managed ceiling listing both tools
(`desktop-control/policy-windows.yaml`), and an absolute
`AVIBE_WINDOWS_DESKTOP_CONTROL_POLICY` path. All ordinary-user /
Medium-integrity / UIPI guarantees from `0002` stay intact: elevated, UIAccess,
above-Medium, or unreadable driver tokens refuse as
`administrator_runtime_refused`; locked or unavailable desktops refuse as
`desktop_unavailable`; and elevated or higher-integrity target windows refuse as
`protected_window` (`reason: "administrator"` or `"higher_integrity"`).

Observations enumerate active monitors (`EnumDisplayMonitors` /
`GetMonitorInfoW`) and visible non-cloaked top-level windows in canonical Win32
Z-order (`EnumWindows` / `DwmGetWindowAttribute(DWMWA_CLOAKED)`), map image
pixels across negative origins and mixed DPI scales, and blank Avibe's own
native windows (`avibe-desktop.exe`, `avibe.exe`, `avibe-vault.exe`, embedded
host PID, driver PID) plus best-effort UIA-identified Avibe browser pages
(`*.avibe.bot`, `*.avibe.tech`, loopback on `protected_local_ports`, and
`protected_origins`) before PNG encoding. Input actions support `click`,
`double_click`, `right_click`, `move`, `drag` (with an RAII `MouseButtonGuard`
that guarantees button-up cleanup across normal exit, mid-drag policy
revocation, input failure, and panic), `key`, `hotkey`, and `type`. Policy and
adjacent `desktop-input-audit.jsonl` files are opened with
`FILE_FLAG_OPEN_REPARSE_POINT` and verified for regular-file attributes,
current-user SID ownership, and a non-null owner-only DACL.

The Windows host selects this pair only for schema 1 with `session-display-v1`
and `win-desktop-control-v1`. The Runtime publishes the private policy only
when enabled; the bound config stamp uses the volume serial, file index, size,
last-write and creation FILETIMEs. Drag uses 1–200 steps (default 20) over
0–10000 ms (default 500). Only its destination can be bare desktop, and only
when both observed and live attribution agree. Shell backgrounds are not
ordinary targets. Both endpoints are audited without window titles; a bare
destination retains its position with null window identity.

Hosted `windows-driver` CI compiles and runs all 13 existing ordinary-user
security tests, 13 Windows desktop-control native tests, and 7 Windows
window-capture isolation tests (33 total) under the disposable ordinary-user
account and verifies the hosted `mcp-wire` exact tool contract against
`desktop-control/tools-windows-v0.31.0.json`. Interactive multi-monitor
capture, live browser UIA URL reading, and live drag delivery remain Phase 2
interactive GUI acceptance items.

## Windows window-only capture

Patch: `patches/0010-windows-window-capture.patch`, applied after `0001`,
`0002`, and `0007` on Windows only. The Windows manifest and build provenance
record all four patches and their digests in order (`0001` → `0002` → `0007` →
`0010`). Neither Windows tool snapshot, neither managed policy, nor the macOS
patch chain changes.

A Windows window screenshot (`get_window_state` and `zoom`) shows that window
only or returns no picture with an explicit unavailable reason. Window-scoped
capture uses only window-owned backends (`Windows.Graphics.Capture` and
`PrintWindow` with `PW_RENDERFULLCONTENT` and DWM extended-frame cropping) and
refuses screen-region capture. When neither backend can produce a usable frame
for the requested window, `get_window_state` omits the image and sets
`screenshot_error` while keeping any accessibility tree elements, and `zoom`
returns an error. The unavailable reason names whole-desktop observation and
its display pixel coordinates only when live Full Desktop Control admission is
enabled; when disabled or unavailable, it states that window-isolated capture
is unavailable and screen-region capture is refused, and that any returned
accessibility elements remain usable.

## Windows security and literal-launch supplement (not yet packaged)

Patch: `patches/0002-windows-security-boundary.patch`

Apply this supplement only to the pinned source **after the complete manifest-pinned
0001 patch**. Production `sources.json`, the Windows tool snapshot, and
preparation now select the ordered 0001 → 0002 chain; macOS preparation still
selects 0001 alone. The hosted Windows source-test step explicitly applies both
patches, records source/patch/test-binary hashes, and requires all 13 selected
native tests with JUnit no-skip/count evidence. Passing those fixtures is not
signed-installer or interactive GUI acceptance.

The supplement refuses elevated, above-Medium, UIAccess, or unreadable driver
tokens at startup/readmission, removes elevation workarounds, and makes protected
or unverifiable target refusals explicit. Windows `launch_app` accepts only an
absolute local fixed-drive `.exe` path, optional string-array arguments, and
`start_minimized` (besides existing internal session metadata). It creates a new
process directly, never attaches to an existing process or follows a shell,
association, name, AUMID, or derived-token fallback.

A single ordinary file open resolves the final OS path spelling, checks disk,
non-directory, `.exe`, and fixed-drive properties, then closes the file. The
exact final spelling is launched. An OS-final component ending in an ASCII
period or space is refused rather than stripping its verbatim prefix and
potentially launching a different existing path. This is a check of the final
string only, not an input dot/dotdot restriction or ancestor walk. Same-user
executable replacement is not a security boundary: there are no file-ID locks,
ancestor handles, reparse bans, lowercase identity transforms, or
case-sensitive-directory restrictions.

The target receives `CreateEnvironmentBlock` for the ordinary token with caller
inheritance disabled, an executable-parent cwd, no inherited handles, and
explicit target-only Job breakaway. Driver/helpers remain contained by their
owning shell. Application-internal handoff is not adopted: the response retains
the original created PID and reports whether it is still running. Ordinary app
metadata remains the existing `list_apps` responsibility; launch performs no
additional installed-app scan.

### Windows refusal transport

The Windows action wrapper normalizes the platform's known security refusals
before the common daemon output-schema gate. Text-only actuator errors previously
reached that gate without an error identity and received `tool_invocation_failed`.
The supplement now carries `protected_window`, `unverified_window`,
`desktop_unavailable`, or `administrator_runtime_refused` as structured codes,
retaining existing parameters and supplying a message. An elevated target and a
non-elevated higher-integrity target share `protected_window`, with distinct
`reason` values; an unavailable desktop does not acquire an invented cause.
Existing explicit error identities and successful results are not replaced.
This is diagnostic normalization, not a new admission check, retry, foreground
fallback, or claim about whether earlier action preparation ran.

The Python proxy retains code/parameters and emits the same bounded, sanitized
text in `message` and the existing `detail` field. The latter preserves existing
JavaScript SDK behavior without changing its error classes. Observation and
attachment permissions, target admission, launch ownership and default-off
behavior are unchanged.

The source-build PR runner additionally creates real elevated and ordinary EDIT
fixtures under its existing disposable account setup. It exercises the built
driver daemon, embedded MCP proxy, Python server and JavaScript SDK, checks the
exact protected-window code/parameters/message, and independently reads both
editors: the protected target must receive no input while the ordinary control
must contain the requested text. The shell state and loopback HTTP adapter are
test-owned; this is not shell readiness or signed-installer acceptance. Locked
desktop behavior remains outside that hosted proof. Packaging with an externally
provided binary keeps its existing metadata-only runner path.

This changes the Windows driver build input: the supplement SHA, both manifest
patch entries, and the snapshot provenance must move together. Tool definitions
and output schemas are unchanged; native MCP `tools/list` capture remains the
verification boundary. The source archive remains pinned; the complete macOS 0001 hash is recorded
in the ordered manifest chain. The Windows snapshot binds unchanged 0002 because
C1 changes no Windows tool metadata. A released Windows binary must be rebuilt from this chain;
Python-only updating does not repair a text-only refusal from an older driver.

### Known-by-design shared-source scope

The supplement changes three core source files: `protocol.rs`, `tool.rs`, and
new `windows_launch_ownership_tests.rs`. Their ownership additions are Windows
cfg-only. `ToolResult` carries a serde-skipped internal original process handle;
there is no JSON/wire/caller evidence field. Registration reads both PID and
creation FILETIME from that original handle, requires fresh fingerprint equality,
and retains the handle across the await and ownership mark. Missing, failed,
exited, or mismatched evidence cannot grant ownership. Existing fingerprint
reproof is retained; Windows termination additionally checks PID and creation
time on the same handle used for termination. There is no PID-only fallback.
Mac/Linux registration paths and the ownership ledger shape are unchanged.

Expected Windows tool-metadata differences from 0001 are `hotkey.description`,
`list_apps.description`, and `launch_app` description/schema descriptions plus
`idempotent=false`. Packaging must derive its snapshot from actual patched MCP
`tools/list`; `dump-docs` alone is insufficient. Refresh packaging provenance and
perform native/signed acceptance in the separate integration before activation.

## macOS managed file picker

`0011-macos-select-file.patch` adds the private `select_file` tool to the
macOS `mac-file-picker-v1` profile. The macOS desktop v2 policy and snapshot
stay frozen so old shells and Runtimes can still negotiate that pair. The
Controller alone publishes the short-lived selection lease next to the
full-desktop policy. The nonce binds the driver-visible session, original
PID/window, exact picker, file identity and expiration. It does not store a
pathname or a folder list. The full-desktop toggle does not grant file selection.

The supported automated path is an AppKit remote Open panel whose client AX
sheet leads to an Apple-signed service and whose selected AX file reference
matches the admitted regular file identity. Missing ancestry, unusable AX
rows, and unsupported picker views keep the manual continuation. A script
should activate the original window before opening the picker; the driver
checks live system AX focus and WindowServer foreground ownership and never
activates an unknown input target. It resolves the Go To chord in the current
keyboard layout on the AppKit main queue, using a bounded read before posting
the paired events. The picker must be in the supported list view. The opening directory need
not contain a regular file; the exact single selection and enabled Open are
proved at commit. Readable original observations keep their ordinary elements,
screenshot and action admission, with separate passive picker evidence. The driver's
successful result verifies the handoff and clearance. App-specific readback
confirms receipt separately. An ambiguous `AXPress` is never repeated. After
revoking a lost-reply lease, the Controller may check the same daemon's actual
desktop mutex via its private, output-free settlement query, even if the
original driver session has retired. This does not revive the session; a
cancelled waiter cannot release a still-running worker or its cleanup.

The patch also fixes the shared #5844 clearance check to read the dictionary
value of `kCGSessionOnConsoleKey` from `CGSession.h`. The macro expands to
`kCGSSessionOnConsoleKey`, and the dictionary must explicitly identify the
active console and a completed login. The native gate includes tests for
missing, malformed, and locked session flags.

For a non-GUI contract check against a local helper, run
`node desktop/cua-driver/fixtures/select-file.mjs --settlement-only DRIVER SCRATCH_PARENT`.
It exercises real daemon and proxy settlement for a retired session and verifies
that ordinary calls, near matches and the older profile remain refused.

For an already authorized isolated macOS GUI session, run
`node desktop/cua-driver/fixtures/select-file.mjs --isolated-gui DRIVER CHROME_FOR_TESTING SCRATCH_PARENT FILE_PARENT`.
The parents are test-owned workspace locations on a local filesystem. The
fixture creates and removes its own files, daemon state, and Chrome for Testing
profile, enables both mock keychain flags, starts with a directory containing
only subfolders, checks lease and picker identity refusals before input, and
reads back the original HTML input after the genuine native picker closes.
The driver accepts readable regular local files with no-follow component
traversal and matching inode/device; hardlinks, network volumes and Finder aliases
are refused. File visibility, names and shared directory modes impose no
additional authorization rules.

## Whole-desktop observation stability and macOS console lock checks

- `0012-macos-desktop-observe-stability.patch` (applied after `0011` on macOS)
  eliminates false `desktop_target_changed` failures on `get_avibe_desktop_state`
  caused by macOS 26 WindowServer spawning or resizing `StatusIndicator` windows
  (`bundle_id: None`, `layer >= 25`) during `SCScreenshotManager::capture_image`,
  by menu-bar status windows (`layer == 25`, already excluded by
  `set_include_menu_bar(false)`), and by title-only updates (including Avibe's
  own blanked windows), while preserving all display, focus, geometry, stacking,
  and `still_eligible` capture-blanking invariants. It also checks
  `dialog_evidence::on_unlocked_console()` on desktop capture and input dispatch
  (returning `desktop_unavailable` when locked) and retries transient mid-capture
  changes up to 3 times inside `DesktopControl::observe` (reporting
  `desktop_scene_unavailable`, never `desktop_target_changed`, if retries
  exhaust).
- `0013-windows-desktop-observe-stability.patch` (applied after `0010` on
  Windows) ignores title-only window updates during desktop capture while
  preserving exact display, focus, window-geometry/Z-order, and `still_eligible`
  blanking invariants, and adds the same bounded 3-retry loop (re-checking the
  ordinary-user token and desktop policy on every attempt) to
  `DesktopControl::observe`.

