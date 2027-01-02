# Avibe desktop shell

A Tauri v2 shell that opens one window, makes sure an Avibe Runtime is serving
the local Workbench, and then hands the window to it. It is deliberately thin:
it hosts no product UI of its own beyond a bootstrap screen, and it owns no
product logic.

## What it does

1. A product build verifies and installs its embedded Runtime; an ordinary
   development build resolves an installed `vibe` executable. Both invoke
   `vibe desktop endpoint --json` through the selected interpreter. Python
   derives that versioned descriptor from the effective V2 UI binding, so Rust
   never duplicates config semantics.
2. Validates the target origin. Only the literal addresses `127.0.0.1` and
   `[::1]` over `http` are accepted, so the shell can never be pointed at a
   remote host. The hostname `localhost` is refused too: it names both addresses,
   and the shell navigates to exactly the one whose readiness probe answered. A
   refused origin is reported without being quoted back — it is unvalidated
   process output on its way to a WebView.
3. Probes `GET /ready`. Only the exact versioned `product: "avibe"` affirmative
   response means that the UI, service-lock owner, and Controller IPC are all
   ready; that Runtime is **adopted as-is**.

   One ready Runtime is replaced instead. On macOS a log-out or a WindowServer
   crash ends the shell and leaves its Runtime running in a login session that
   is over, where the Keychain and name resolution no longer work. `/ready`
   does not say which session a Runtime is in, so the descriptor from step 1
   does: the product build's CLI runs in the shell's process tree, and so in
   the user's current desktop session, and it adds `"replace_runtime": true`
   when the running Controller carries this app's Runtime id and either
   reports that its login session ended or runs in an audit session other than
   the desktop session's. On a launch or the user's Try again the shell then
   starts with `--hand-over` instead of adopting; that start stops the Runtime
   by its id and starts a new one in the current session, and the window shows
   the bootstrap page meanwhile. A recovery run adopts as before. A Runtime of
   another Avibe, such as a CLI install, is never replaced, and a comparison
   that cannot be made adopts. The decision is
   `service_outside_desktop_session` in `vibe/login_autostart.py`, the one
   `vibe autostart` acts on for a CLI install at each desktop login. A shell
   refuses a descriptor field it does not know, so the field is sent only to a
   desktop host asking about its own Runtime, whose shell and CLI ship in one
   bundle.
4. Otherwise runs the selected Runtime's `start --no-open-browser` command
   once, detached, with no shell interpreter involved. The shell already owns a
   window onto the Workbench; plain `vibe start` honours
   `config.ui.open_browser` and would leave the user with a second,
   browser-hosted view of the same Runtime.

   On macOS that start inherits the `PATH` of the user's login shell rather than
   launchd's minimal application `PATH`, so tools installed through nvm, npm, or
   Homebrew resolve exactly as they do in a terminal. The shell runs `$SHELL -l
   -i -c` once per start, reads only `PATH`, and keeps its own `PATH` when that
   shell fails or takes longer than 10 seconds. A private Runtime still puts its
   own `bin` directory first, but does not put bundled Node on the shared PATH:
   external npm must use the user's Node, not derive a global install prefix
   inside the immutable Runtime. Avibe-owned Node consumers use explicit private
   toolchain paths. Discovery and the lifecycle verbs do
   not consult the login shell, so adopting a running Runtime never waits on it.
   The lookup runs on a blocking thread before the launch-state lock is taken, so
   a concurrent Stop is not held for that budget. A successful lookup lets the
   shell finish its logout hooks within the remaining time; only a fallback
   (or a logout that itself hangs) ends the process group.
5. Observes readiness until the bound expires, then navigates. The
   window never leaves the bootstrap page before combined readiness succeeds.
   If the launcher it started exits non-zero, it gives up immediately instead of
   waiting out the timeout: nothing is coming, and the user is asked to update
   Avibe rather than watching a spinner for two minutes.

   A start whose service is updating its database is not a failed start.
   While `/ready` answers `database_migrating` (the live lock holder's own
   record says so), that time is given back to the bound, as the Python start
   does, up to the same 30-minute ceiling; the window keeps "Starting Avibe…"
   and, once the wait is long, says the database is being updated. The receipt
   wait below asks `/ready` for this every two seconds and once before its
   bound ends; it does not otherwise poll. At the ceiling the ordinary timeout
   failure is shown, and Try again waits on the same helper. A service that
   predates the answer keeps the plain bound.

   Bundled product builds use an opt-in `vibe start --desktop-receipt` mode.
   Python remains the owner of config, process startup, ownership, rollback, and
   the combined UI/Controller readiness predicate. It writes one bounded
   `@avibe-desktop-start:` JSON line after all failure-prone startup work has
   completed. The frame is version `1`, is at most 4096 UTF-8 bytes including
   its prefix and newline, and has `outcome: "ready"` or `outcome: "failed"`.
   A failed start before the endpoint origin is resolved emits no frame and
   keeps the existing nonzero exit behavior. External launchers,
   `AVIBE_DESKTOP_VIBE_PATH`, and `AVIBE_DESKTOP_ORIGIN` continue through the
   legacy startup path.

   The bundled shell accepts a ready frame only after validating its canonical
   loopback origin and then performs one final direct, redirect-free `/ready`
   probe against the exact endpoint. The probe still verifies the expected
   Runtime identity and usable Controller/UI state. A valid frame is an
   irreversible startup observation: later helper exit or ordinary stdout
   cleanup cannot revoke it, while a final probe contradiction still refuses
   navigation. Admission stops at that temporal acceptance boundary and does
   not wait for stdout EOF; malformed,
   oversized, duplicate, or contradictory protocol data in the read batch
   containing the first frame fails closed. Later bytes are outside that
   acceptance boundary. The dedicated reader uses ordinary blocking reads and
   sends a verdict over a bounded channel. Admission spends the remaining
   deadline and allows a short drain after helper exit. Current service/UI
   spawns redirect output to separate log sinks and close unrelated handles.
   A future descendant that incorrectly inherits receipt stdout could leave
   one idle reader thread blocked until it exits; admission, rollback and
   navigation remain unaffected. Both desktop CI platforms verify real stdout
   EOF after helper exit while the fixture Runtime children stay alive.

   Python's desktop readiness requests also bypass configured proxies and refuse
   redirects. Only the exact loopback `/ready` is required; LAN `/health` is
   not a desktop readiness gate. Each complete HTTP response, including its
   UTF-8 body (at most 1 KiB), is limited to the smaller of five seconds and
   the remaining startup deadline. The shell passes its validated
   `AVIBE_DESKTOP_READY_TIMEOUT_SECONDS` setting to the bundled CLI using
   `--desktop-ready-timeout`; Python shares that budget across startup and its
   readiness observations. The UI starts without waiting
   for service readiness so the existing startup
   parallelism remains. Optional install-generation cleanup runs after the
   receipt is flushed and cannot delay Workbench admission. This receipt removes
   duplicate Rust readiness polling; it does not promise a cold-start time
   reduction on Windows. Packaged Windows acceptance still needs the release
   artifact and manual launch checks.
   After a failed receipt is displayed, a still-running helper is retained to
   prevent overlapping starts. Once it exits, the first Try again starts a new
   attempt without displaying that old failure a second time.
6. After navigation, probes the same exact origin every two seconds. Three
   consecutive failures return the WebView to the bundled bootstrap and rerun
   adoption/startup; a transient miss does not replace the Workbench. That
   first automatic recovery opts into keeping an unresponsive live UI process
   (`AVIBE_DESKTOP_KEEP_UNRESPONSIVE_UI=1`) so a brief service/disk stall does
   not kill open pages, while Launch, Retry, terminal `vibe start`, and later
   escalated recoveries omit it so a permanently hung UI is stopped and
   replaced. If that first recovery times out or fails, the shell keeps polling
   `/ready` every 30 seconds in the background and reattaches automatically
   (restoring notifications, updater control, tray state, and the Workbench
   without spawning a second service or bringing any window forward) as soon as
   Avibe answers again. If the outage stays unanswered past 5 minutes, the
   passive loop escalates to a replacement recovery with growing backoff pauses
   (5m, 10m, 20m, 40m, capped at 60m) while continuing 30-second passive polls
   between attempts. An explicit user Stop never auto-reconnects. While
   detached and reconnecting, the shell records a live `shell-connection.json`
   marker beside `update-status.json` (retrying marker removal on monitor ticks
   if a clear fails while attached) and refuses detached Workbench IPC with
   `desktop_shell_reconnecting` so pages show a one-line reconnecting notice
   instead of silent inaction.

The Runtime outlives the shell. Closing the window never stops a Runtime,
whether the shell adopted it or started it.

See [Computer use on macOS](../docs/desktop-computer-use.md) for the native
toggle, required Privacy & Security grants, stop behavior, remote-channel
guidance, and macOS limitations.

### Native command boundaries

The three bootstrap commands are declared in `src-tauri/build.rs`, which makes
`tauri-build` generate `allow-bootstrap-status` / `allow-bootstrap-retry`
permissions. Without that declaration a Tauri v2 app command is callable from
any page in any window — including the Workbench and every Show Page inside it.

`src-tauri/capabilities/bootstrap.json` then grants those two permissions to
`local: true` pages in the `main` window and names **no** `remote` URL, so the
grant stops matching the moment the window navigates to the Runtime's http
origin. `ensure_shell_ui` in `src-tauri/src/lib.rs` rejects such a call a second
time regardless.

Tauri decides *local* versus *remote* with `is_local_url`, which counts any URL
relative to the configured `devUrl` as local. Port `1420` is therefore refused
as a Runtime origin outright — in release builds too, where the dev server does
not exist — so no `AVIBE_DESKTOP_ORIGIN` value can produce a Workbench page that
Tauri would classify as the shell's own.

These Runtime-management boundaries are asserted in
`src-tauri/tests/shell_boundaries.rs` and `runtime-host/src/origin.rs`.

On macOS, a separate `window-drag` capability grants only Tauri's
`start_dragging` and `internal_toggle_maximize` commands to the main window's
bootstrap and literal-loopback Workbench pages. The existing navigation policy
still admits only the active Runtime origin. Same-origin Show Pages can access
these two window commands through their parent; they are intentionally inside
this window-control boundary. No remote bootstrap, notification, updater, file,
or Runtime lifecycle permission is granted.

`main-window-focus` grants `focus_main_window` to the main window's loopback
Workbench pages, advertised by `__AVIBE_DESKTOP_FOCUS__`. The Workbench calls it
when a Protected Vault step it handed to the system browser has finished there
(`ui/src/lib/vaultHandoffReturn.ts`). The command takes no arguments, rechecks
that the caller is the Workbench, does nothing while the window is in front, and
only shows and focuses the main window. As with `window-drag`, a same-origin
Show Page can reach it through its parent; the shell itself therefore activates
the window at most once a minute, however often it is asked. Where the platform refuses a background activation (macOS 14 and later
may; Windows foreground rules), it asks for attention instead: a Dock bounce or
a taskbar flash. A Workbench on a remote instance has no grant and simply stays
where it is.

### The Vault sandbox window (macOS)

A protected Vault step ends in a top-level window of the Vault sandbox,
`https://sandbox.avibe.bot`, which finds its request through `window.opener`.
Every other request for a new window goes to the system browser, where that
link does not exist. On macOS the shell therefore opens this one window itself,
as a native child window of the main window. `src-tauri/src/macos_vault_window.rs`
answers WebKit's request before wry does and builds the window by hand; the
rules are stated at the top of that file. In short:

- **Only the sandbox origin.** A window is opened for a request to exactly
  `https://sandbox.avibe.bot` (that scheme and host, default port), or for the
  `about:blank` the Workbench reserves before it points the window there. Inside
  the window every navigation that leaves that origin is refused: by the
  opener, by the page, by a redirect, or as another window. Requests for any
  other address are untouched: web links open in the browser, the rest are
  dropped. The shell enforces the origin, not which sandbox release loads: as
  in a browser tab, an older retained release or the origin's root would load
  too. Pinning the release is the Workbench's check before it navigates.
- **Never the opener's pixels.** The Workbench origin also serves Show Pages,
  and an opener can draw in the blank page it reserved. The native window stays
  off screen until a sandbox document has committed in it. It then appears
  empty, and its content is revealed only by the first presentation update
  WebKit delivers after that commit; until then WebKit would still be
  displaying the previous page. The empty window stays until the sandbox's
  first paint. A window that has displayed no sandbox document 60 seconds
  after it was created is closed.
- **No input before the user has seen the card.** On macOS WebKit lets scripts
  open windows without a user gesture, which a browser would require. So a
  page of the Workbench origin can make the sandbox's real window, showing a
  real pending request, appear at a moment it chooses; it cannot put content
  of its own into that window. The sandbox arms its Confirm half a second
  after it builds the card, whether or not the card is on screen. So a
  displayed window does not yet take input. It takes clicks and keys only
  while Avibe is the active app and the window is visible, and that has held
  without a break for 0.75 seconds the first time the card is seen and 2
  seconds every later time, and never sooner than 2 seconds after the user
  last arrived: Avibe became the active app, or the main window came back from
  hidden, minimized or another Space. Each click and key is judged at the
  time it was made, by its own timestamp, not at the time the window is
  handed it: an event waits while the app's main thread is busy, and that
  wait must not count as time the user had the card. The card must also still
  be in view when the event is handed over. The time in view starts one turn
  of the main run loop after the card is made opaque, once that change has
  been committed to the window server. This holds through any stall of the
  app's main thread; it does not help against a device or system layer that
  stamps an event later than it happened, nor against a stall between the
  commit leaving the app and the user's eyes. Until then every key for the window,
  and every click on its content, is dropped where the window receives it;
  none is passed to what is underneath. Clicks on the title bar are delivered,
  so the window can be moved or closed. The card is on screen the whole time.
  When it is displayed it is put in front of Avibe's other windows and given
  the keyboard, and the shell never moves it or gives it the keyboard again,
  so nothing changes on screen when it starts to take input. Another Avibe
  window can be put in front of it later, by the user or by a page. There is
  no visual cue: a user who clicks too early clicks again, and keys typed in
  the two seconds after the user comes back to a card are dropped silently.
  In the seed-wallet window that can shorten a typed passphrase without
  notice; entering it twice catches that when a wallet is created, and
  comparing the address when one is imported.
- **Only for the Workbench the user is looking at.** A sandbox window comes on
  screen only if the web view that asked for it is the one in front of the
  user: still in the main window, not hidden, with no other web view of that
  window in front of it, the window visible, on the current Space and not
  minimized, and Avibe the active app. All of that is read afresh each time it
  matters, at the commit and for every click and key. The shell hides a Workbench's
  web view under its account screen and before it retires one, while the page
  keeps running; such a page is refused a window when it asks (`window.open`
  returns `null`), and a window it already has is closed. The same goes for a
  Workbench that is out of its window or behind another web view: a sandbox
  window exists only for a Workbench in its place. The Workbench page takes a
  `null` as "the app could not open the window" and moves its passkey steps
  to the browser until it reloads; every request it makes comes from a click
  on the page, so a hidden or covered Workbench has no path to one. Being told that a web view was hidden or shown only ever closes
  windows; the shell does not take it as word of how long the Workbench has
  been in front of the user, and does not assume: the first
  window a Workbench asks for when it has none counts as an arrival, from the
  moment it is asked for. In practice Confirm takes clicks no sooner than two
  seconds after the step's window was asked for (after the Approve click), and
  approving a second request after the first card closed waits two seconds
  from that click as well. Only one sandbox window is on screen over the main window at a time.
  A window that may not appear when its sandbox document is ready is closed,
  never shown later. Its size is
  clamped to between 360 x 400 and 900 x 1000 points. The app's Workbenches
  can hold at most four windows between them, hidden ones included. The title bar shows the
  host and ignores the page's title, but it is not proof of what a window is:
  the Workbench can open other native windows with any title.
- **What the input rule does not cover.** A second card navigated into the
  same visible window (the sandbox's own arming applies, as in a browser). A
  present user who confirms without reading. A card displayed while nobody is
  at the Mac is live when they return: "present" means active app and visible
  window, not eyes. A card fully covered by another Avibe window and brought
  forward again may be live at once: in the probe AppKit did not report a
  fully covered card as hidden. The main window merely raised
  from behind another Avibe window is not an arrival; the first 0.75 seconds
  cover a card shown then. A window counts as visible when any part of it
  shows, so a card mostly covered by another Avibe window and brought forward
  again is live at once; only its first click, made while it is not the key
  window, is not delivered. Menu commands and system input panels (Paste, the emoji picker,
  dictation) still reach a key window; none can confirm. Computer Use and
  other accessibility-driven actions do not pass the window's event entry, as
  in a browser. Drag and drop onto the window is neither click nor key.
- **Nothing of the shell inside it.** The window has an empty
  `WKUserContentController`: no init script, no marker, no `ipc` message
  handler, and closing it removes nothing from the main window. It has default
  `WKPreferences` of its own, with element fullscreen, picture in picture and
  video presentation modes off, and it is refused camera and microphone.
  WebKit copies the main webview's custom URL schemes (`ipc`, `tauri`) into the
  window and offers no way to remove them, so each scheme handler is guarded: a
  request from the window fails before wry's handler runs. Tauri never learns
  the window exists, so it has no label, no capability, and no page Tauri could
  take for the shell's own or the Workbench's.
- **Opener, data and lifetime.** The window keeps the opener link and the
  opener's website data store, including the disposable store of a remote
  instance. `window.close()` closes it; the user closing it destroys the page,
  which the opener sees as a closed popup. Reloading the Workbench, or closing
  or destroying the main window, closes it. So does the Workbench's web view
  leaving its place: being hidden, being closed (with or without being hidden
  first), or another web view being created in front of it. Every web view
  the shell builds tells the module when it is hidden, shown, or moved into or
  out of a window; the module then reads every Workbench again and, for one
  that is no longer in place, closes its sandbox windows and destroys their
  pages before it returns. (It reads nothing only if its own registry is in
  use at that instant, which no known path reaches; the reads at
  `window.open`, at the commit, at the reveal and for every click and key do
  not depend on it.) The shell erases a retired Workbench's data store after
  hiding its web view. By then that Workbench's sandbox windows are closed
  and WebKit has been asked to end their pages, and a hidden Workbench is
  refused any new window. That is not those pages having stopped: a page's
  own process hears of it a moment later (it has been seen writing up to a
  quarter of a second after) and one last write can land in the store during
  the erase or after it; and the Workbench's own page, and the sandbox frame
  inside it, live through the erase, as the retirement was designed. So the
  erase is not the guarantee. The guarantee is that a retired instance's
  disposable (not persistent) data is destroyed as a whole: whatever is in
  the store is in memory only, the app releases the store when it closes the
  web view in the same retirement, and the next instance or account gets a
  store of its own. (When WebKit's storage process then drops what the store
  held cannot be observed from the app.) A web view moved or
  resized over a Workbench without being created or shown there is not
  announced; the reads above still keep a window from appearing or taking
  input. A sandbox window becomes the key window when its content is
  revealed, and the main window is key again when it closes.
- **Every Workbench web view.** The support is installed on the web view the
  app starts with and on each replacement: after the user switches instance,
  or connects to another computer, the Workbench runs in a replacement web
  view inside the same window, with a data store of its own. The account
  screen is not an opener: its requests for a window go to wry as before (web
  links open in the browser, the rest are dropped) and its page gets no
  marker.

The passkey prompt, the review and the cryptography stay in sandbox code. None
of the shell's own code handles the passkey result. WebKit's passkey code does
run in the app's process, so the result, including the PRF output, crosses that
process as it crosses a browser's; the app, like a browser, is trusted to run
the sandbox unmodified.

The Workbench learns that passkey steps can stay in the app from
`window.__AVIBE_DESKTOP_VAULT_PASSKEY__`, which the same code defines on the
top-level document only when all of this holds: the hooks above are installed
on that webview; the system's macOS major version is
listed in `PROBED_MACOS` (26 and 27, not a minimum version); and the running
app's own code signature carries
`com.apple.developer.associated-domains` with
`webcredentials:sandbox.avibe.bot`, read from the process with `SecTask`. A
development or ad-hoc build, or one signed without that entitlement, installs
nothing and behaves exactly as before. Windows and Linux do not compile the
module.

Three rules rest on WebKit methods outside its public API: the presentation
update, destroying a page at once, and turning off the picture-in-picture
features. Each is checked to exist before anything is installed; if one is
missing there is no window and no marker. That a method exists says nothing
about what it does. The same goes for AppKit telling a view that it was
hidden, shown or moved to a window, which the shell relies on to close a
Workbench's cards at once. Their behaviour is checked only by the probe, on the macOS
versions CI runs it on, which is why the marker is limited to those versions
(`PROBED_MACOS` in the module). When CI moves to a new macOS, add it there.
macOS 15 has passkey PRF and would be the natural floor, but it is not on the
list: run once on a hosted macOS 15 runner, the probe passed every step up to
the pixel check and then could not read the sandbox page back from the window.
Until that is understood, macOS 15 to 25 keep the browser hand-off.

The pure rules are unit-tested in the module. The behavior is checked with
real WebKit windows by `src-tauri/examples/vault_window_probe.rs`, which CI runs
on the macOS 26 and 27 hosts. The probe plays the Workbench and the sandbox from two loopback
origins with a disposable data store. It reads back what a window's own views
draw to check that an opener's page is never displayed, and it delivers clicks
and keys to the window through the application's own event dispatch to check
that none reaches a card before the interval is over. Each event carries a
name the page logs back, and the probe records when it handed each one over,
so where a card leaves and returns the check is on when an event was handed
to the window, not on when the page got round to logging it. It compiles the
module's source file into itself, so the library exports nothing for it, and
enters one step below the signature check, which no test executable can pass.
For the same reason it must not use anything of the library: that would put a
second copy of the module and of its Objective-C classes into the process.
CI fails if the probe's binary contains any symbol of the library.
When it fails it prints the last requests for a window and every sandbox
window that closed, with the rule that closed it, and each stretch of a second
or more in which the app's main thread did not answer. Hosted runners have
blocked that thread for about five seconds inside WebKit while a web view or
its process was being set up; such a stretch is said and is not counted as the
shell holding a card back, and a card held back without one still fails. Its reserve deadline is 15
seconds (the shell's is 60), so that a slow moment on a runner does not close
a window a case is still waiting for; the cases that test the deadline wait
that long.
It has three runs: with the app active (windows appear); with the app not
active (a sandbox window is closed instead, and nothing takes the keyboard, so
this is the run for a desktop in use); and through the shell's own install on
the unsigned executable (no marker, no window). Locally:

```sh
cargo build -p avibe-desktop --example vault_window_probe
python3 src-tauri/tests/run_cookie_probe.py target/debug/examples/vault_window_probe \
  --root-env AVIBE_VAULT_WINDOW_PROBE_ROOT --timeout 240 --log /tmp/vault-window-probe.log
```

Add `--set AVIBE_VAULT_WINDOW_PROBE_FOCUS=1` for the active run, which takes
the keyboard, or `--set AVIBE_VAULT_WINDOW_PROBE_SHIPPING=1` for the third.

The two calls that connect the module to a Workbench's web view (`install`
after it is built, `opener_navigated` when its page starts loading) are in
`build_main_window` and `build_main_child` and have no automated check of
their own. Without the first there is no marker and the browser hand-off
stays; without the second a sandbox window stays open across a Workbench
reload. The probe makes its replacement web views itself, with the same two
calls, and retires one with the same sequence as `instance_store::retire`
(hide, erase the data store, read its cookies back, close); it does not link
the library, so the sequence is written out in the probe. For a retired
store it checks the guarantee above, not an empty store after the erase: the
store is not persistent; the card's page gives no sign of life later than two
seconds after the hide; after the web view is closed, weak references to the
store, the web view and the card's web view all read nil within a bound; and
the next web view has a different store with nothing in it for the card's
origin. A late write found after the erase is counted and printed.

Only a signed build can show the rest: the shell's install passing its own
admission; the real origin and how long its first paint takes; the passkey
sheet from this window and passkey PRF from the sandbox iframe; focus with a
real system sheet on screen, including the two-second wait after the sheet
closes; a release build; and the association being fetched after first launch.

When a protected Vault passkey failure switches a Desktop Workbench page to
the browser, the Workbench reports one `vault_desktop_passkey_handoff` event
to the same instance's UI server. For a local Desktop instance, read it with

```sh
rg 'vault_desktop_passkey_handoff ' ~/.avibe/logs/vibe_ui.log
```

The event contains three enum fields (`operation`, `stage`, `code`), with
unknown codes recorded as `other`. It carries no user data.

Native Desktop requests to `https://avibe.bot` and HTTPS subdomains use the
system's explicit HTTPS proxy on macOS and Windows, honoring bypass rules.
Other destinations, including loopback, use direct connections. The proxy
receives only the CONNECT authority before Desktop validates the site's TLS
certificate. If the proxy TCP connection fails within the three-second dial
budget, Desktop tries the site directly. Once connected, a failed tunnel,
TLS handshake or request ends the attempt. When the resolver cannot select an
explicit HTTPS proxy, including automatic proxy scripts or unsupported settings,
Desktop uses the original direct route.

Desktop account sign-in requests a credential from native
AuthenticationServices for `webcredentials:avibe.bot`. Protected Vault uses
WebAuthn in its WKWebView sandbox for `webcredentials:sandbox.avibe.bot` and
needs the passkey's PRF extension. A saved account credential can work while
the system has no eligible Vault credential or does not return the PRF
output. A passkey saved with the 1Password browser extension may reach the
browser and WKWebView through different provider paths. Apple and WebKit
document PRF support. That alone does not establish how a particular
provider handles PRF requests from a WKWebView child.

| Event fields | What they identify |
| --- | --- |
| `window_open` with `authorization_popup_blocked` or `setup_popup_blocked` | A requested child window did not open. The sandbox can handle a blocked setup window inline, in which case the Workbench may only see a later `reply` timeout. |
| `present` with `authorization_window_closed` | A reserved window remained open but sandbox pairing did not finish. |
| `dispatch` | The Workbench failed before posting the request. |
| `reply` with `passkey_prf_unavailable` | The sandbox required PRF output and did not receive it. |
| `reply` with `passkey_cancelled` | The sandbox received a generic WebAuthn refusal or cancellation. Unavailable credentials, a site association problem and user cancellation can produce the same code. |
| `reply` with `sandbox_request_timeout` | The Workbench posted the request but did not receive a terminal reply before its deadline. |

An explicit `passkey_prf_unavailable` switches to the browser on the first
failure with a message about this passkey. After a generic refusal the
Workbench first asks the app, which asks macOS without showing anything
(`src-tauri/src/passkey_question.rs`): a request for a passkey with a made-up
id, only among those at hand on this Mac.

| macOS answers | Meaning | The Workbench |
| --- | --- | --- |
| `AuthorizationError` 1001 with a sentence of its own | It lets the app use the site's passkeys; that one is not here | Respects one cancel; offers the browser after a second in a row |
| 1004 | It has not confirmed the app for the site, as right after an update without a network | Says so at once and stays in the app |
| Anything else, or nothing in 15 seconds | Not known; the app's log names the error | Stays in the app |

An app without this question keeps the retry and handoff behavior it had.

See [1Password's browser passkey guide](https://support.1password.com/save-use-passkeys/),
[Apple's PRF request input](https://developer.apple.com/documentation/authenticationservices/aspasskeyassertioncredentialextensioninput-swift.struct/prf),
[WebKit's PRF support](https://webkit.org/blog/15865/webkit-features-in-safari-18-0/),
and [WebAuthn error definitions](https://www.w3.org/TR/webauthn-3/#sctn-defined-errors).
For replacement web views, also: the marker and the window on a Workbench after
a real instance switch, and back on the local instance afterwards; a remote
instance (a card from a remote HTTPS Workbench, the passkey sheet, and passkey
PRF from the sandbox frame there); the shell's own `instance_store::retire`
with a card up; signing out with a card up; and the account screen opened
while a card is up.
## Standalone App windows

Files, Terminal, Editor, Preview, Show Page and Library share the native
`app_windows` owner. Activation reuses the canonical window (or a surviving
duplicate) and delivers new launch metadata without navigating its document.
An explicit new-window request creates an independent window. File paths and
working directories travel as bounded metadata, never in a native URL or shell
command. The bodies remain the existing Workbench Apps.

Ordinary clicks on the current instance's `/show/<session>/…` and `/p/<share>/…`
links open native Show windows. The local Runtime's verified public address also
counts as current. Private Show links preserve the subpage, query and fragment;
clicking another landing in the same Show updates the existing window. Shared
links load their original URL and admission policy, navigating the reused window
to that URL. Command-click on macOS and Ctrl-click on Windows retain browser
behavior; macOS Ctrl-click retains its context menu. Other instances and ordinary
external links keep opening in the browser.

This behavior covers anchors in the top-level desktop Workbench and owner App
documents. Direct `window.open` calls, explicit browser actions and links inside
embedded Show content retain the browser path, because the URL-only native popup
callback cannot establish ordinary-click intent. Shared pages receive no owner
App launch protocol. Cross-origin admission redirects hand the original sharing
URL to the browser so its own login flow can continue.

On macOS, **Install as App** saves a Show launcher by its title in
`~/Applications/Avibe Shows`. If that name is taken, a new launcher uses
` 2`, ` 3`, and so on before `.app`. Avibe removes the old identifier suffix
when it refreshes an idle launcher and the title-only name is free.

The version-1 `avibe-app://launch` navigation protocol is advertised only on
supported Runtime and App documents. It gives children no shell IPC capability.
The owner derives authority from the actual published A5 Runtime and its source
document, and checks that receipt around deferred work. Payload origins and
page markers cannot select a Runtime. Account, candidate and retired documents
cannot launch Apps. Legacy `open_app_window({request})` callers retain their
existing request shape. Concurrent requests capture their current source before
waiting for the existing App/A5 serialization, then revalidate it after waiting;
lock contention alone does not retire a document. App completion wakes the
existing pending deep-link owner after releasing its locks. Show fallback
deposit also releases its guard and commits its exact delivery before waking
a successor.

Initial scripts publish `__AVIBE_APP_LAUNCH__` before the body mounts. Repeated
launches update the same snapshot before `avibe:app-launch`; results use
`avibe:app-launch-result`. `opened` includes an owned window whose OS focus or
show request was refused. `fallback` permits Workbench presentation only after
the native result is absent; `stale` never replays into a successor document.
Show deep links enter this same owner after normal readiness and A5 guard
admission. They do not navigate a retained Workbench. A genuine native failure
can deposit a terminal Show fallback snapshot into the exact surviving main
document, with native callback confirmation of that deposit. UI consumption
and its document-lifetime request deduplication are separate evidence.

Remote Apps use individual disposable stores, projecting only the current
Runtime's same-origin session cookies before navigation. Native completion and
cookie erasure precede directory release. A failed close retains its cleanup
receipt and blocks parent Runtime retirement; it never silently reuses that
store. The finite instance-chain fixture substitutes incognito stores for the
product's local default store, prohibits process activation before the event
loop starts, and keeps physical main/App windows hidden from creation. Physical
show, unminimize and focus effects are suppressed; child WebView role changes
remain real. Parented popup construction is excluded before parent attachment.
The fixture can verify native admission, metadata, projection and retirement,
but does not prove production default-store isolation, installed acceptance,
popup presentation, window visibility, minimization or OS foreground behavior.

When a remote instance ends the app's sign-in (signed out from its list of
devices, or run out), its page asks for the instance's `/auth/login`. That leads
to avibe.bot, which the Workbench view never shows, so the shell refuses it and
asks the instance itself. Only its refusal counts; while it gives no answer it is
asked again. Then the windows opened from that Workbench close, the instance list
covers it and it is destroyed, and the instance is opened again as if chosen from
the list, at the page it was on. Nothing stands behind the list meanwhile; going
back, or a failed opening, puts this computer's Workbench there. Text typed in the
old page and not saved yet is handed from its store to the new one's, for the same
instance and account only. The new sign-in shows the instance the old session's
cookie, as a browser would, so that an owner's sign-out of it can still end the
account's sign-in. Only avibe.bot's own answer signs the account out here; that
leads to the app's sign-in, and the typed text goes too. An instance that refuses
the new sign-in within a minute is not opened a second time by itself; the list
offers Retry.

## Product packages

The consumer DMG/NSIS build is self-contained. It embeds target-specific
CPython, the Avibe wheel and locked Python dependencies, Node, and npm. A new
user does **not** install Python, `uv`, Node, or npm. Codex, Claude Code, and
OpenCode are intentionally not part of the application payload: Avibe detects
an existing installation first and otherwise installs the selected backend into
its private application-data directory when the user clicks Install.

Agents inherit a PATH led by the Runtime's dedicated `bin` directory. It provides
`vibe` (`vibe.cmd` on Windows), which runs the bundled Python with `-I -B -m vibe`.
The entry point is generated when building the bundle, covered by its manifest,
and works after relocation, including installation paths containing spaces.
The private Python and Node directories are not added to the shared PATH, so
external tools keep the user's interpreter selection. Avibe's backend installer,
Show Runtime, and computer-use helpers select bundled Node explicitly; the backend
installer uses an isolated mutable prefix. This keeps an external npm global
install from adding packages to the immutable Runtime and triggering a repair on
the next launch. Build-machine Python console scripts are removed.

On macOS, once the bundled Runtime is ready, Desktop creates `~/.local/bin/vibe`
if the user has no existing command. It uses the same `current-runtime.json`
pointer as an explicit CLI take-over, so a new terminal runs the active version
across updates. Desktop leaves shell configuration files untouched. If your
terminal cannot find `vibe`, run this command to append the directory for the
current shell. To retain it, add the same line to your shell's startup file.

```sh
export PATH="$PATH:$HOME/.local/bin"
```

Settings → Diagnostics and `vibe doctor` show the same command when the
Desktop launcher exists and its directory is missing from PATH. If an older
Desktop uninstall leaves a stale launcher, run `rm ~/.local/bin/vibe` or
reinstall Desktop.

On Windows, once the bundled Runtime is ready, Desktop creates
`%LOCALAPPDATA%\Microsoft\WindowsApps\vibe.cmd` by the same rules. Windows keeps that
folder for every user and has it on his PATH, so a new PowerShell or cmd window finds
`vibe`, and Desktop never writes a PATH. Nothing is created if the folder is missing, or if
a terminal already finds another `vibe`. Uninstalling removes the file only if Desktop
wrote it. If Desktop was deleted without its uninstaller, the command says so and names
both ways on: reinstall, or delete the file.

**Agent login-shell limitation:** a user profile that prepends a new global CLI
directory or replaces PATH can override the bundled `vibe`. Profiles that
preserve its precedence continue to use the private Runtime. If a profile overrides it,
put `$AVIBE_DESKTOP_RUNTIME_ROOT/bin` first after your PATH changes when that
variable is set. Codex's caller-context `BASH_ENV` injection does not run in zsh
and is not a fallback for this case.

Windows NSIS installation eagerly prepares the embedded Runtime after copying
the app, including during silent `/UPDATE` transactions. The installed executable's
`--prepare-runtime` mode verifies and extracts the archive before any GUI or
single-instance initialization, into the same `%LOCALAPPDATA%\bot.avibe.desktop\runtime`
tree used by the shell. Preparation failure fails installation; unattended
installations return a nonzero exit without a dialog so the updater can report
failure and roll back the app.

First launch retains the lazy integrity and repair fallback for legacy installs,
interrupted installations, and missing or damaged Runtime slots. macOS DMG,
non-NSIS, and development paths remain lazy. Whenever preparation is necessary,
the bootstrap page says that it is preparing the Runtime and that first-time
preparation can take a few minutes. Installs
are versioned and content-addressed, so application updates never replace files
used by a running Runtime. The extracted tree is hashed before its slot is
published. A later launch reuses it after checking its file set, sizes, and
read permissions from metadata alone, so it does not re-read the whole tree
before the first health probe; the full hash is repeated on a background thread
while the Runtime starts. A slot that fails either check is repaired from the
immutable archive (the metadata check repairs it before this launch, the
background hash before the next one); a second integrity failure is rejected.
The Controller owns the archive identity that the UI forwards
through `/ready`; `vibe start` replaces a mismatched desktop-managed Controller
before it can reuse the service. After a successor proves that identity, the
shell removes superseded private Runtime trees; reopening an older app reinstalls
its own immutable payload for rollback. User state stays under `~/.avibe` and
is not part of the application or private Runtime.

A newer program can lie over the sealed one without changing this tree: see
[program layer](../docs/plans/program-layer.md). Its loader and the root public
keys it accepts are in `program-layer/`, and the bundle's bytecode, signatures
and tree hash cover them.

`desktop-self-contained-package` builds per-target artifacts for:

- Apple silicon macOS (`aarch64-apple-darwin`);
- Intel macOS (`x86_64-apple-darwin`);
- Windows x64 (`x86_64-pc-windows-msvc`).

Windows tag builds are Certum Authenticode-signed since #3273; earlier Windows
releases were unsigned. Up to and including 3.2.10 only the outer NSIS installer
is signed. From `gh-v3.2.11rc1` and `v3.2.11` on, `avibe-desktop.exe` and
`computer-use\cua-driver.exe` are signed before bundling, then the installer:
three Authenticode signatures per tag, separate from the updater's Minisign
signature. Upstream executables in `runtime.zip` keep their original bytes, and
manual (`workflow_dispatch`) Windows builds stay unsigned. The job graph and
release acceptance are in `docs/plans/certum-windows-rc-signing.md`.
Windows ARM64 stays outside the current product gate.

### macOS signing and notarization

Every macOS tag build (`gh-vX.Y.ZrcN` TEST and `vX.Y.Z` stable) is Developer ID
signed and notarized, and fails rather than publish an ad-hoc app. The
`desktop-updater` Environment holds the Apple set: `APPLE_CERTIFICATE` (base64
`.p12`), `APPLE_CERTIFICATE_PASSWORD`, `APPLE_SIGNING_IDENTITY`, `APPLE_TEAM_ID`,
`APPLE_API_KEY`, `APPLE_API_ISSUER`, `APPLE_API_PRIVATE_KEY` (the raw `.p8`
App Store Connect key), and `APPLE_PROVISIONING_PROFILE` (base64 of the app's
Developer ID provisioning profile, on one line). `scripts/macos_signing.py`
owns every step. Tauri seals
the bundle ad hoc and never receives Apple credentials, so it cannot sign or
notarize on its own.

1. **Credentials.** The identity goes into a temporary runner keychain and the
   notary key and the provisioning profile into `0600` files; all are deleted
   when the job ends. A tag build with a missing or partial set fails before
   anything is built. A manual build accepts the complete set or none of it, so
   no Developer ID app is ever signed without the profile. `APPLE_TEAM_ID` must
   equal the pinned Team, and the profile must fit the imported identity (see
   **Provisioning profile**).
2. **Runtime.** `build-runtime-bundle.py` signs every Mach-O of the private
   Runtime with the hardened runtime and a secure timestamp after compiling its
   bytecode, and before the startup probe, `runtime.zip`, its manifest, and the
   tree hash. The notary service opens nested archives, so one unsigned binary
   there rejects the whole app. Libraries carry no entitlements. Python and Node
   are signed with fixed identifiers and the entitlements in `entitlements/`,
   each of which records the evidence for every key it holds. An executable
   without a reviewed identity fails the build. Signatures are embedded in each
   file, so first-launch extraction is unchanged: the archive and tree hashes
   simply cover the signed bytes.
3. **App.** The Cua Driver helper is signed, the profile is copied to
   `Avibe.app/Contents/embedded.provisionprofile`, and Avibe.app is signed with
   `entitlements/app-developer-id.plist`; the signer then checks the exact
   entitlements and that the embedded profile is byte-identical to the input
   and lists the certificate the app is actually signed with. The app is
   notarized with `notarytool` through the API key, and its ticket is stapled.
   The launch smoke test, the DMG, and the updater archive all use this final
   app. Before launching a signed app, the smoke test checks that the runner
   kills an ad-hoc program claiming the app's restricted entitlements without
   a profile, as a user's Mac does, and fails otherwise; only then does a
   launch that survives show that macOS accepted the embedded profile. The
   `desktop-shell` pull request job runs the same check
   (`scripts/check-restricted-entitlement-refusal.sh`) on the same hosted
   image without credentials, so an image that stops refusing fails there
   first. A notary request that times out, loses its connection, or meets a 5xx
   is tried up to three times; once the upload has an id, the retry waits on
   that submission rather than submitting again. A verdict such as `Invalid`
   fails at once.
4. **DMG.** The image is signed, notarized, and stapled, then checked the way a
   download is: `stapler validate`, `spctl -a -t open --context
   context:primary-signature`, `spctl -a -t exec` on the app, and both code
   identities on the app inside the mounted image.

**Code identity. These identifiers and the Team must never change.** macOS binds
Accessibility and Screen Recording grants, and Keychain item approvals, to each
program's designated requirement (DR). Signed releases keep them across updates
only while the identifier and Team stay the same; changing either drops every
user's grants. The signer compares each DR exactly with:

```text
designated => identifier "<identifier>" and anchor apple generic and certificate 1[field.1.2.840.113635.100.6.2.6] /* exists */ and certificate leaf[field.1.2.840.113635.100.6.1.13] /* exists */ and certificate leaf[subject.OU] = "68B2SQ6YK3"
```

| Code | Identifier |
| --- | --- |
| Avibe.app | `bot.avibe.desktop` |
| Cua Driver helper | `bot.avibe.desktop.cua-driver` |
| Runtime Python | `bot.avibe.desktop.runtime.python` |
| Runtime Node | `bot.avibe.desktop.runtime.node` |

Ad-hoc builds had a per-build DR, so macOS treats the first signed build as a new
program: users grant Computer Use permissions and Keychain access once more, and
later signed updates keep them.

**Provisioning profile.** WKWebView offers passkeys (WebAuthn) only for a site
the app is associated with, through the `webcredentials:` associated domains
`sandbox.avibe.bot` (the Protected Vault) and `avibe.bot` (the account).
`com.apple.developer.associated-domains` is a restricted entitlement: macOS
kills, at launch, an app that claims it without an embedded provisioning
profile authorizing it. The profile is a Developer ID (direct distribution)
profile for `68B2SQ6YK3.bot.avibe.desktop` with the Associated Domains
capability, and it lists the Developer ID Application certificates allowed to
sign the app. Before signing, the signer refuses a profile that is for another
Team or application identifier, is not a macOS Developer ID profile for all
devices, does not allow every restricted entitlement the app claims, has
expired (it warns 30 days before), or does not list the certificate of the
signing identity in use (compared by fingerprint). **A new signing certificate
needs a new profile listing it, updated in `APPLE_PROVISIONING_PROFILE` in the
same change**, or every signed build fails. The profile does not change the
code identity below: the designated requirement depends only on the identifier
and the certificate chain. Each host's `apple-app-site-association` file must
also name `68B2SQ6YK3.bot.avibe.desktop` for macOS to associate the app.

**Entitlements.** Only the Developer ID app signature claims the restricted
keys: `entitlements/app-developer-id.plist` is `src-tauri/Entitlements.plist`
plus `com.apple.developer.associated-domains`,
`com.apple.application-identifier`, and `com.apple.developer.team-identifier`.
Every build without the profile (a manual build without credentials, the cache
warm-up, a local `tauri build`) keeps the entitlements Tauri seals the bundle
with, `src-tauri/Entitlements.plist`, which must never hold a restricted key.
That file keeps only microphone input.
Node needs a code-generation exception (`allow-jit` on Apple silicon,
`allow-unsigned-executable-memory` on Intel, whose V8 does not use `MAP_JIT`) and
`disable-library-validation`, because the Show Runtime and npm-installed Agent
backends load native addons this Team did not sign. Python on Intel needs
`allow-unsigned-executable-memory`: its libffi builds ctypes and cffi callbacks
in writable executable memory without `MAP_JIT`, and without the entitlement the
first callback hangs. Python on Apple silicon and the helper need none. GitHub's
macOS runners enforce neither library validation nor the JIT restriction, so CI
proves signing and notarization but not that entitlements are sufficient. Whether
they refuse a restricted entitlement no profile authorizes is a separate
question, which that control answers in pull request CI and on every signed
build. Check
an entitlement change on a Mac with System Integrity Protection enabled, for
example by running the release-signed `python` and `node` from an extracted
`runtime.zip` in a scratch directory, the Intel ones under Rosetta
(`arch -x86_64`). An ad-hoc re-signed copy is no substitute: it needs
`disable-library-validation` to load the Team-signed tree, and that changes what
the hardened runtime allows.

**Manual builds** (`workflow_dispatch`) sign and notarize the same way when the
complete set is configured. With none of it, the app is ad-hoc signed, the
Runtime keeps its upstream signatures, and the DMG is unsigned. The
target-qualified `.SIGNATURE` metadata file records what was produced:

| Build | `.SIGNATURE` layers |
| --- | --- |
| Signed (every tag build) | `runtime-developer-id-signed`, `app-developer-id-notarized-stapled`, `dmg-developer-id-notarized-stapled` |
| Manual without credentials | `runtime-unsigned`, `app-adhoc`, `dmg-unsigned-unnotarized` |
| Windows tag, Certum outer-only (#3273 to 3.2.10) | `installer-certum-authenticode-timestamped` |
| Windows tag from 3.2.11 | `installer-certum-authenticode-timestamped`, `shell-certum-authenticode-timestamped`, `driver-certum-authenticode-timestamped` |
| Windows manual, or a tag before #3273 | `installer-unsigned` |

### Initial test distribution

`Desktop Release (Stage 2)` calls the existing `desktop-self-contained-package` workflow
for canonical `gh-vX.Y.ZrcN` tags after the core release stage. For example,
`gh-v3.1.2rc1` builds the tag's exact commit, stamps desktop version
`3.1.2-rc.1`, and bundles Avibe `3.1.2rc1`. Official stable `vX.Y.Z` releases
use the same desktop builder only when the G2 stable signing gate below is
enabled. The core release and PyPI publication no longer wait for desktop
packaging; Stage 2 attaches the verified installers to the same GitHub Release.

The macOS app and DMG are Developer ID signed, notarized, and stapled as
described above; Windows is signed as in the policy above. Each raw
DMG/EXE download has a target-qualified `.SHA256SUMS`, `.SIGNATURE`,
`.SOURCE.json`, and `.runtime-manifest.json` alongside it. `SIGNATURE` describes
the verified layer; it is not a cryptographic signature. Updater-enabled builds
also include `.SHA256SUMS.sig`, which authenticates the checksums for these files.
Hashes and source
metadata are checked before upload and downloaded desktop bytes are checked
again before publication. New macOS `.SOURCE.json` records use schema 3, which
requires the signed macOS layers; every macOS record includes the pinned Cua
Driver source archive, patch, tool snapshot, prepared binary, packaged binary,
and code-signing provenance. The verifier still accepts already published
schema-1 and schema-2 records, with their ad-hoc macOS layers, as legacy input.
Windows records up to 3.2.10 use schema 4 or earlier (schema 4: pinned,
repository-built Cua Driver with identical prepared and packaged hashes). From
3.2.11 they must use schema 5, which also records the signed driver read back
from the installer and `installed_sha256` for both signed PEs; the verifier
keeps the existing rules for earlier tags and accepts only schema 5 on the new
line. Release CLIs from 3.2.7 and 3.2.8 cannot verify schema 5; installed apps
are unaffected, since the updater trusts only its Minisign-signed update
manifest and installer hash.
A failed desktop build or check leaves the desktop set incomplete; the updater
filters that release out until all target metadata and payloads are present.
Existing asset bytes cannot be overwritten; a changed build requires a new rc.
Stage 2 may attach missing assets to the same in-flight release, but operators
must not use it to retrofit an unrelated published tag.

The manual workflow remains available for artifact-only builds: select a source
ref and SemVer version in Actions. It signs and notarizes when the complete
Apple set is configured and stays ad-hoc when none of it is. Actions artifacts
are retained for 14 days; automatic update metadata is disabled unless the G2 signing gate below is configured.

See [Desktop TEST installation](../docs/desktop-test-installation.md) for
architecture selection, hash and Gatekeeper checks, SmartScreen approval,
signed and manual upgrades that preserve `~/.avibe`, and removal.
Python, Avibe, Node, and npm are bundled; no separate installation is required.

Release operators need the existing `OPENAI_API_KEY` for AI notes, Actions
permissions to read runtime sources and write GitHub Releases, and all three
hosted native runners, plus the complete Apple set in `desktop-updater`; a tag
build without it fails. Windows signing credentials are not prerequisites. Do
not create a tag or dispatch a release without owner
authorization. Start with a new rc on the approved source; wait for all runtime,
package, and desktop builds plus the sole `release_ai` finalizer. A rerun may
reuse identical bytes in a draft, but native rebuilds are not guaranteed to be
byte-reproducible: use a new rc if immutable asset comparison fails.

### Uninstalling a product package

Choose **Uninstall Avibe…** from the first application menu before removing the
application. Avibe asks for confirmation, gracefully stops a private Runtime
that it owns, deletes the private Runtime and Avibe-managed backend installs
under the operating system's application-data directory, and then quits. On
macOS it removes only the standalone `vibe` carrying Desktop’s ownership marker,
preserving replacement launchers. A take-over uses
its original backup for restoration. It never deletes `~/.avibe`, so projects, sessions, credentials, and settings
remain available to a later installation. External backend installations are
also untouched. After the confirmation completes, delete the macOS application
or continue with the Windows system uninstaller.

## Development prerequisites

- Rust stable (`rustup toolchain install stable`), with `rustfmt` and `clippy`
- Node.js `^20.19.0 || >=22.12.0`
- macOS: Xcode Command Line Tools. Windows: MSVC build tools + WebView2
  (preinstalled on Windows 11). Both provide the system WebView; there is
  nothing to install for the WebView itself.
- An installed Avibe Runtime (`uv tool install avibe-os`) is needed only for
  ordinary development builds that do not enable `bundled-runtime`. It must implement
  `vibe desktop endpoint --json`, `GET /ready`, and
  `vibe start --no-open-browser`; an older one produces a localized retryable
  update failure.

## Commands

Run everything from `desktop/`.

| Command | What it does |
| --- | --- |
| `npm ci` | Install the bootstrap UI dependencies |
| `npm run tauri dev` | Run the shell against the Vite dev server on port 1420 |
| `npm run build` | Type-check and build the bootstrap UI into `dist/` |
| `npm run test:i18n` | Verify English/Chinese bootstrap key and placeholder parity |
| `npm run dev` | Serve the bootstrap UI alone in a browser (no shell, no IPC) |
| `cargo test --workspace` | Run every Rust test |
| `cargo test -p avibe-runtime-host` | Run the runtime logic tests without compiling Tauri |
| `cargo fmt --all` | Format |
| `cargo clippy --workspace --all-targets -- -D warnings` | Lint |
| `cargo build --workspace` | Compile the shell binary |
| `npm run tauri build` | Produce a bundled application |
| `python scripts/build-runtime-bundle.py --target aarch64-apple-darwin` | Stage a verified private Runtime for this target |
| `npm run tauri -- build --bundles app --features bundled-runtime` | Produce a self-contained macOS application bundle |
| `sh scripts/create-macos-dmg.sh target/release/bundle/macos/Avibe.app target/release/bundle/dmg/Avibe.dmg` | Wrap the app in a headless-safe DMG |

`cargo` steps depend on `dist/` existing, because `tauri::generate_context!`
embeds the frontend at compile time. Run `npm run build` first in a fresh
checkout — `npm run tauri dev` and `npm run tauri build` handle this themselves.

## Native links and window frame

Packaged installations register `avibe://` for native, single-window navigation:

| Link | Existing Workbench destination |
| --- | --- |
| `avibe://session/<id>` | `/chat/<id>` |
| `avibe://show/<id>` | `/apps/show/<id>` |
| `avibe://settings` | `/settings/general` |
| `avibe://settings/computer-use` | `/settings/computer-use` |
| `avibe://vaults/request/<id>` | `/vaults?request_id=<id>` |

IDs use literal ASCII letters, digits, `.`, `_`, and `-`, up to 128 bytes;
complete `.` and `..` are not IDs. Other schemes, URL syntax, and extra segments
are silently dropped. A link received during startup waits for readiness; a
failed bootstrap discards it. Links never select a different Runtime origin or
grant the Workbench native commands. IM/browser links remain HTTPS.

The main window remembers its native position, size, and maximized state in the
window-state plugin's app configuration store. Restore happens before showing
the window; bootstrap and Runtime navigation only change its content. Open from
the tray preserves the last shown frame, with off-screen recovery against the
current display work areas: a frame keeps its place, even across displays, while
a 24×24pt part of its title bar drag area is on screen, and otherwise moves just
far enough onto the display it overlaps most, or the nearest. Fullscreen, Spaces,
visibility, and routes are not restored. An absent or corrupt store uses the
centered 1200×800 default.

On macOS the main window uses an overlay title bar with a hidden title. The
traffic lights use Tauri's `(12, 16)` inset. With the pinned Tao implementation,
an isolated AppKit measurement at 2× scale places the 14pt controls at top 7pt,
centered in the existing 28px top row, at both default and minimum window sizes.
The configured y value is a title-bar container inset, not the button center.
The complete chat toolbar sits
beside them, with the same 1080px content width and responsive gutters as the web
toolbar, transcript and composer. Back, title editing, agent/model/effort selection,
Visualize and sharing keep their existing handlers and state. There is no extra
empty title strip above the toolbar. Home and chat use the same sidebar divider
and clearance, with matching 16px top and left insets around the logo.

Tauri's built-in `data-tauri-drag-region` handler owns window gestures. The
toolbar's outer padding and inner blank space are direct-target drag regions;
child controls, menus and popups keep their normal mouse input. Native window
background dragging is disabled, so the transcript cannot move the window.
Setup retains its language switcher and marks its existing header's empty space.
DOM regions cover traffic-light clearance on the sidebar, Setup, Settings,
ordinary Workbench pages and bootstrap. Settings hides the retained chat toolbar.
No native hit-test overlay, WebKit message handler or custom mouse listener is
installed. Double-click follows the bundled Tauri implementation (toggle maximize),
not a locally emulated macOS double-click preference.

The shell publishes `--shell-titlebar-inset: 28px` and
`__AVIBE_DESKTOP_DRAG__` before page scripts run. The native sidebar and chat
use that clearance for the window toolbar. The native frame stays
transparent even when an adopted Runtime serves older UI without drag metadata;
pages that predate drag regions need a Runtime UI update to provide those gestures.
The metadata declarations remain for older shells, but the current Workbench
activates native drag attributes from the shell capability marker alone.
Windows, Linux and ordinary browsers retain their existing layout and do not
activate the macOS drag regions.

Links that ask for a new browsing context (`target="_blank"` or
`window.open`) open in the system browser when they are `http(s)`; anything
else is dropped, and the page never gets a second webview. WKWebView first
offers a `target="_blank"` click to the navigation policy, which only lets the
window itself stay on the shell and Runtime origins, so on macOS the shell
answers that step natively (`src/macos_new_context.rs`): a request whose
WebKit `targetFrame` is nil and whose destination is `http(s)` is allowed on to
the `on_new_window` handler. The decision reads WebKit's own navigation action,
so it holds for links in frames and under page handlers, injects nothing into
the page, and delegates ordinary in-window navigation to the Runtime policy.

In Mac chat, the attachment eye displays static HTML in a sandboxed child
frame. The native Workbench accepts that frame's exact `about:srcdoc`
location. The download button saves the attachment to Downloads under its
server-suggested name and shows the saved name in a toast. A duplicate gets a
number before its extension. The shell stages the file privately until WebKit
finishes and the file has the macOS quarantine attribute.

For manual acceptance, use a packaged test install with isolated app config and
a fake loopback Runtime: set a non-default frame, quit/relaunch, hide/Open, and
deliver a link both before and after readiness. Check the destination and frame,
not just process startup. Development `tauri dev` does not register the scheme.

## Environment overrides

All optional; the defaults are what ships.

| Variable | Default | Purpose |
| --- | --- | --- |
| `AVIBE_DESKTOP_ORIGIN` | Python descriptor | Development/test override for another local Runtime. Still validated as loopback, and port `1420` is reserved for the shell's own UI. The override is adopt-only: the shell re-probes it on retry but never starts the default `vibe` against a different origin. |
| `AVIBE_DESKTOP_VIBE_PATH` | — | Absolute path to a `vibe` executable. Useful because a GUI process launched from Finder or Explorer inherits a minimal `PATH` that usually excludes `~/.local/bin`. |
| `UV_TOOL_BIN_DIR` | uv default | Standard uv override for the directory containing installed tool executables. The shell checks it after inherited `PATH`. |
| `AVIBE_DESKTOP_READY_TIMEOUT_SECONDS` | `120` | How long a starting Runtime has to answer. Accepted range 1–600; anything else is ignored. |

The shell also sets `AVIBE_DESKTOP_SHELL=1` on the Runtime it starts. That is an
output, not an input.

Development Runtime discovery is ordered and shell-free: the explicit desktop override,
inherited `PATH`, `UV_TOOL_BIN_DIR`, the uv default under `~/.local/bin`,
then platform fallbacks (`~/bin`, `~/.cargo/bin`, `/opt/homebrew/bin`,
`/usr/local/bin`, or `%APPDATA%\Python\Scripts`). The Windows executable name
is `vibe.exe`.
If no executable is found, the bootstrap offers the fixed Avibe installation
guide in the system browser; the WebView cannot provide or alter that URL.
Product packages do not use this resolver: they verify, install, and directly
launch their embedded Runtime. That Runtime receives
`AVIBE_DESKTOP_MANAGED_RUNTIME=1`, so package checks and in-place `uv`/`pip`
upgrades are disabled; updates are delivered by replacing the signed desktop
application while user data remains untouched. For a host-started install the
managed Runtime's `/api/version` reports `install` from download to relaunch.
A second update request during that install gets `409 update_in_progress`;
it does not queue another installer. Requests actually started through the
Runtime still use their own `remote_request` receipts.

The packaged Runtime also receives immutable Node/npm paths and a separate
app-private backend root. Backend installation invokes npm as
`node <npm-cli.js>` without a shell or global prefix. Backend releases update
independently from the desktop application and the selected executable is
persisted as an absolute path.

## Layout

```
desktop/
├── index.html, src/           Bootstrap UI (vanilla TS + Vite)
├── runtime-host/              Runtime discovery, launch, readiness — no Tauri dependency
│   ├── src/origin.rs          Loopback origin validation
│   ├── src/health.rs          Exact `/ready` probing
│   ├── src/launcher.rs        Descriptor query plus detached, shell-free startup
│   ├── src/private_runtime.rs Verified, atomic private Runtime installation
│   ├── src/bootstrap.rs       The state machine
│   └── src/status.rs          The status contract shared with the UI
└── src-tauri/                 Window, IPC commands, capability boundary
```

The split is the reason the logic is testable: `avibe-runtime-host` depends on
no Tauri crate, so its tests compile in seconds and run on any platform, and the
`src-tauri` crate stays thin enough to be checked by inspection.

`runtime-host/tests/bootstrap.rs` drives a real `RuntimeHost` through fake
collaborators under `tokio`'s virtual clock, so the 120-second production wait
is exercised in microseconds. Launcher tests execute a fake installed CLI and
assert the descriptor schema, byte bound, direct argv, and literal-loopback
validation.

## Regenerating icons

Icons derive from the product logo. Regenerate from `desktop/`:

```sh
npx tauri icon ../ui/public/logo.png
```

`tauri icon` writes a full set including Android, iOS, and Windows Store assets.
Only the five files listed under `bundle.icon` in `src-tauri/tauri.conf.json`
are used — delete the rest rather than committing them.

The bootstrap screen shows `src-tauri/icons/128x128.png` directly, so the mark in
the window and the mark in the Dock are the same file and cannot drift apart.
Vite fingerprints it into `dist/assets/`; nothing depends on the icon path at
runtime.

## Notifications

The native tray's Notifications toggle is on by default and persists across
app restarts. While the main window is unfocused or hidden, the shell consumes
the existing Workbench SSE stream for pending Vault approvals and qualifying
terminal background runs. The connection belongs to the shell, not the WebView;
SSE reconnection is independent of the readiness monitor. Outcome text comes
only from the native locale catalog. A run banner's title names its source
(`Project · Session`, the IM channel, or the task/watch name) from the run
detail; those Runtime labels pass one sanitizer (`RunDetail::source`) that
strips control, bidi, and zero-width formatting characters and bounds length,
and the SSE payload itself is never shown. The Workbench on the local Runtime
origin may read and set the persisted preference through
`desktop_notifications_state` and `desktop_notifications_set_enabled`. Those
commands do not show, schedule, or deliver OS notifications. The SSE connection,
native catalog, and `tauri-plugin-notification` remain shell-owned. OS
notification permissions and Do Not Disturb remain OS-managed.
v1 uses OS-default notification activation; explicit cross-platform show/focus
and session deep-link targets require follow-up work. See
`../docs/plans/desktop-notifications-sse.md` for the frozen contract.

On macOS, Agent result messages with quick replies can offer those choices and
a text reply directly in the notification. Once macOS accepts that answerable
notification, it also serves as the success notice for the same Runtime,
Session, and turn. A filtered or failed answerable post preserves the ordinary
completion notice. Other turns, independent tasks, failures, and Vault requests
keep their existing notifications. See
`../docs/plans/desktop-answer-completion-dedup.md` for correlation and acceptance.

An Agent running inside an installed Desktop package can inspect notification
outcomes without looking at the screen:

```sh
vibe desktop notifications --limit 100
```

The JSON includes recent `delivered`, `suppressed`, and `coalesced` decisions
from a bounded, rotating shell-owned log, plus the notifications that the signed
macOS app currently has in Notification Center. Decision records contain only a
bounded source identifier, a stable reason, and a title category; they never
contain notification bodies, message previews, commands, output, quick replies,
or user-authored labels. The native snapshot includes title and subtitle so
localized copy such as `New reply` / `新回复` can be verified, but omits body and
`userInfo`.

The standalone CLI does not query macOS notification storage. It writes one
short-lived UUID-bound request in the Desktop app-data directory, and the signed
Desktop process answers it through `UNUserNotificationCenter`. A missing or old
Desktop reports the native snapshot as unavailable while preserving any readable
decision log. No Full Disk Access or additional system permission is required.

The same shell-owned connection keeps the app icon badge (the macOS Dock and
supported Linux docks) equal to the Runtime's Avibe inbox `unread_total`.
Connections and unread-relevant SSE events (`inbox.unread.changed`,
`inbox.session.updated`, `notifications.preferences.updated`, `bots.changed`,
`mail.updated`, `mail.friends.updated`, `authorization.changed`,
`workbench.events.bridge.status` reconnects, and non-`agent_activity`
`session.activity`) schedule a
`GET /api/inbox?platform=avibe&limit=1&counts_only=1` read coalesced to at most
one per second; all other SSE frames (heartbeats, background run updates,
streaming activity, or unknown future event types) coalesce into a slower
30-second fallback read so the badge still self-heals without polling every
second during agent churn, and a failed read keeps the current badge until the
next refresh. The badge is state, not an interruption, so neither the Notifications toggle nor
window focus gates it. Zero clears it, and so does giving up the connection
(stopping, quitting, or losing the Runtime). The badge works without the WebView
because WebKit suspends page timers while the window is in the background. That
is also why the Workbench's own `navigator.setAppBadge` call, which only browsers
and PWAs implement, is not relied on here. Windows has no badge count in Tauri;
a taskbar overlay icon is follow-up work.

## Desktop pet

The pet is a small always-on-top window that shows one session: its latest
exchange, live activity, and a composer. It is off by default.

- **Tray.** "Show Pet" turns it on and off. "Pet Shortcut" picks the summon
  shortcut from three presets: `Control+Alt+Space` (the default),
  `Control+Shift+Space` and `Alt+Shift+Space`. A preset the OS refuses (often
  because another app holds it) is shown in that submenu instead of failing
  silently. On macOS the default can collide with "Select next source in Input
  menu"; pick another preset if it does.
- **Summoning.** The shortcut registers only while the pet is on, and only its
  press wakes the pet, with the composer focused. The tray switch and the
  Workbench's "Show in pet" bring it forward without focusing input. Closing
  the window only hides it.
- **Lifecycle.** The window exists exactly when the pet is on and the shell
  has handed the Workbench to a ready Runtime. It loads `/pet` from that
  Runtime's origin and is destroyed when the Runtime stops, is lost, or
  changes origin. It may navigate only to `/pet` on that origin and never
  opens a second window.
- **`pet.json`** sits next to `notifications.json` in the app's local data
  directory: `{ "version": 1, "enabled", "shortcut", "anchor": { "x", "y",
  "monitor" }, "binding" }`, every field but `version` optional. `anchor` is
  where the user last dragged the pet, in points (on Windows and Linux, at the
  primary display's scale), and is clamped back onto a connected display on
  the next start. `binding` is the shown session id. A file the shell cannot read, or with another `version`, keeps the pet
  off for that run and is never overwritten by a drag or a binding; turning
  the pet on from the tray replaces it.

The page reaches the shell through five commands, declared in `build.rs`:
`pet_ready`, `pet_set_expanded`, `pet_bind`, `pet_unbind` and `pet_open`.
`capabilities/pet.json` grants them, plus `start_dragging`, to the `pet`
window for literal-loopback pages only; each command also checks that its
caller is the pet window on its own `/pet` page. `capabilities/main-pet-bind.json`
grants only `pet_bind` to the Workbench, for "Show in pet", which the shell
offers through the top-level `__AVIBE_DESKTOP_PET__` marker. The shell talks
back with two DOM events, `avibe:pet-summon` and `avibe:pet-bound`, so the
pet has no event permission. `ui/src/pet/petBridge.ts` is the page contract.

## Ask Vibey (macOS Services)

The macOS Service "Ask Vibey" (zh-Hans 「问 Vibey」) receives only the content
selected for that Service invocation. The provider does not read the general
clipboard, monitor selection, or accept paths from a page.

- **Where it goes:** the main window comes to the front and opens the main Bot
  conversation (`ses_main`) of the instance the window shows. The selection
  goes into that composer and is never sent.
- **Formatting:** text is quoted, a link stays bare, and files become composer
  attachments within the composer's 100 MiB per-file limit.
- **Order:** each share is appended on its own line.
- **Not connected yet:** while no Workbench is current (sign-in, account page,
  unreachable, switching), shares wait in memory in order and one notice says
  so.
- **No Vibey conversation:** if the instance can't open Vibey's conversation,
  a notice says nothing was added.
- **Delivery channel:** fenced `eval` into the shown Workbench document
  (`src-tauri/src/compose.rs` ↔ `ui/src/desktop/desktopComposeReceiver.ts`).
  - Every call is fenced to the current Runtime origin and to the identity of
    the receiver that document installed.
  - It adds no Tauri command or capability.
- **Files:** they follow `selection::ordinary_open` (no final symlink,
  ordinary files only). At delivery each file must still be the file that was
  selected.
- **Menu title and localizations:** the title comes from
  `src-tauri/macos/{en,zh-Hans}.lproj/ServicesMenu.strings`.
  `CFBundleLocalizations` is `[en, zh-Hans]`, so English systems keep English
  system UI strings.

## Microphone

Workbench voice input records through `getUserMedia` inside the WebView. On
macOS, wry grants the WebKit-level media request, but the OS still gates the
microphone on two bundle facts: `src-tauri/Info.plist` (merged by Tauri into the
generated one) declares `NSMicrophoneUsageDescription`, and the hardened-runtime
entitlements grant `com.apple.security.device.audio-input`. Without the usage
description macOS denies access with no prompt; without the entitlement a
Developer ID–signed build is denied the same way. The first recording shows the
standard macOS prompt; a later denial is changed in System Settings → Privacy &
Security → Microphone. `tests/notarization_preflight.rs` pins both facts.

## Local network

The direct path to another computer's instance dials it on the same network.
macOS (15 and later) asks for Local Network access the first time, and shows
`NSLocalNetworkUsageDescription`: `src-tauri/Info.plist` has the English
sentence, `src-tauri/macos/{en,zh-Hans}.lproj/InfoPlist.strings` both
localizations. They are the iPhone App's sentences
(`ios/Avibe/Resources/InfoPlist.xcstrings`), and
`tests/notarization_preflight.rs` holds them equal. A denial is changed in
System Settings → Privacy & Security → Local Network. The app works either
way: without the access a same-network path is not found and the instance is
reached as before. The direct core cannot yet tell a denial from a peer that
is not reachable, so the app does not say which it is.

## CI

`.github/workflows/desktop-shell.yml` runs on macOS and Windows whenever
`desktop/**` or the two central bootstrap locale sections change: `npm ci`,
`npm run test:i18n`, `npm run build`, `cargo fmt --check`,
`cargo clippy -D warnings`, `cargo test`, `cargo build`, and on macOS the
Vault sandbox window probe. It does not bundle or sign. `.github/workflows/desktop-package.yml` builds architecture-specific,
self-contained DMG and NSIS artifacts, both manually and as the reusable TEST
build unit for `.github/workflows/release_ai.yml`. Its signing policy is
described above. Release builds restore the Rust dependency cache and the
prepared Cua Driver but never save caches; the master warm-up is the sole
release-cache writer. It builds every target without signing or uploading, and
caches only third-party Cargo output: the Rust cache key binds `Cargo.lock`,
rustc, Apple SDK, and target, while first-party crates, version stamping,
private Runtime, packaging, signing, notarization, and verification are rebuilt.
Restore is exact-key only; a miss is safe but visible and rebuilds from source.
PR shell jobs are restore-only, and post-warm-up maintenance deletes superseded
target entries and retired PR caches within the 10 GB repository budget. A
failed push or scheduled warm-up gets one automatic retry; a release still
proceeds correctly on a miss. A restored Cua Driver is kept only when its
provenance names the pinned inputs and it passes the checks a fresh build
passes. Native packaging and a real installation on each supported architecture
remain separate acceptance gates from unit/contract tests.

For a TEST RC, the release resolver selects Apple silicon macOS and Windows;
Intel macOS is deliberately not built by the RC. Stable releases still require
all three targets and their complete signed asset sets. The unsigned master
warm-up is also the early Intel signal: pushes changing `desktop/**` (excluding
Markdown), `uv.lock`, or release helpers, plus the existing scheduled warm-up,
build Intel on master. This catches Intel compile, SDK, launch-smoke, and DMG
regressions before stable, but Intel-specific Developer ID signing,
notarization, stapling, Gatekeeper, and updater-signature failures still first
appear on a stable release. `.github/workflows/desktop-cache-keepalive.yml` is
the retention mechanism: it performs lookup-only reads on master pushes and on a
five-day schedule. Its warnings explicitly tell the operator to run the next
warm-up when an entry is missing, unreadable, or not refreshed; it does not
silently dispatch a build.

A separate manual workflow, `.github/workflows/desktop-signpath-test.yml`, runs
the SignPath TEST-signing integration test with `signpath_test=true` and a
prerelease version. Its jobs are outside the reusable packaging workflow, so
their token permissions cannot block ordinary releases during GitHub's startup
validation. It builds the Windows NSIS installer on GitHub-hosted runners, and
SignPath signs the outer installer PE with its test certificate.
`desktop/scripts/signpath_test_signing.py`
then verifies the signed installer without relying on SignPath: it checks the
pinned certificate, requires a `Valid` Authenticode result under ephemeral trust,
confirms that only the signature was added, and runs two negative controls. The
executables inside the installer are not signed, and the run publishes only
short-lived test artifacts. Only the sign job binds the `signpath-test`
environment. Before using the new entry point, the test policy's build-definition
allowlist must be migrated to its new workflow path; this is separate from
unblocking ordinary releases. See `docs/plans/2026-11-04-signpath-test-signing.md`.

## Signed desktop updates (G2)

The native updater remains the sole update owner, while the Workbench version
badge is its user interface. In a desktop window the badge turns yellow when a
signed release is available and opens the Workbench popover. The native
**Check for Desktop Updates…** menu item and `avibe://updates` deep link open the
same popover when the Workbench is ready. A request made earlier is remembered
once and delivered when the Workbench reports that its listener and native update
state are ready. Only the original user action restores/focuses the window; the
readiness delivery does not poll or refocus. Older adopted Workbenches retain the
existing explicit entry but require the new readiness handshake for delayed
delivery. Startup checks only publish
the signed availability result and never open the legacy native installer dialog,
whether the Workbench is ready or whether unattended updates are enabled. The
popover owns explicit checking, download, replacement, and **Skip this version**.
Native state changes are pushed to the Workbench, including checks started by
the **Get Pre-release Updates** menu item. A previously skipped release remains
visible as available in the unified panel; the saved skip is still enforced by
the unattended installer. If a newer Workbench runs under an older shell that
rejects `desktop_update_state`, the Workbench uses Runtime version reads and
the legacy `avibe://updates` route until the shell is upgraded. The tray/menu
shows checking, current, available, downloading, installing, disabled, and
error states.
The **Get Pre-release Updates** toggle (the `test` channel) persists beside the
private Runtime, defaults on for prerelease app versions and off for stable
versions, and never downgrades. On, it offers the newest of the stable and
pre-release releases; off, stable releases only. The Workbench version popover
shows the same setting as a switch through `desktop_update_prereleases_set`; a
shell without that command reports no `prereleases` state, and the Workbench
hides the switch. Python installations follow the Runtime's own
`update.prereleases` setting instead.

The provider discovers published releases of `avibe-bot/avibe` from the
`dl.avibe.bot` release index, which also lists each tag's peeled commit
([release download mirror](../docs/plans/release-download-mirror.md)). When the
index is unavailable it falls back to the GitHub API (up to 1,000 releases;
overflow is an error). It uses canonical `gh-vX.Y.ZrcN` for TEST and `vX.Y.Z`
for stable and selects the highest SemVer in the channel. Releases
without signed metadata cannot be installed automatically, including rc14. A
signed per-target `desktop-update-<target>.json` binds the repository, tag, peeled
source commit, desktop version, target, artifact URL, size, SHA-256, and Tauri
artifact signature. Both metadata and payload signatures are verified locally
with the build-pinned public key. `.SIGNATURE` is OS-signing status text only.
Metadata, signatures, and the payload come from the mirror first and GitHub
second, starting with the source that last worked. A connection that does not
open within 10 seconds, or delivers nothing for 30 seconds, hands over to the
next source, which resumes with `Range`. Neither source is trusted: the same
verification applies to every byte, wherever it came from.

macOS installs a signed `.app.tar.gz`; the DMG remains the first/manual install
format. The app is extracted on the installation filesystem, its bundle ID,
version, CPU architecture, and code seal are checked, then the old app is moved
aside and restored if replacement fails. A backup is retained if even restoration
fails. Unwritable installation locations fail before moving the old app; there
is no privileged destructive fallback. Windows downloads the signed NSIS EXE,
prepares a backup before exiting, and starts a native PowerShell supervisor which
waits for NSIS completion, checks the resulting version, and restores/relaunches
the previous install on failure. The supervisor retains recovery diagnostics and
backup bytes on failure. No update path deletes `~/.avibe`, private Runtime slots,
or managed/external Agent backends. A later ordinary app launch follows the
existing private Runtime lifecycle.

### Release operator configuration

No real signing key or public key is supplied by this change. Until configured,
TEST remains manual-only and the shell explicitly disables automatic updates.
The public key must come from the owner's separately generated Tauri signing key;
never use the disposable test-fixture key for a release.

1. Create the GitHub Environment **desktop-updater**, protect its signing access,
   and add `TAURI_SIGNING_PRIVATE_KEY` and
   `TAURI_SIGNING_PRIVATE_KEY_PASSWORD` (empty for an unencrypted key). These are
   Tauri/Minisign updater credentials, independent of Apple/Windows OS signing.
2. Set repository variable `DESKTOP_UPDATER_PUBLIC_KEY` to the single-line
   base64 Tauri public key, matching `desktop/updater/public-key.txt`. The
   variable is compiled into the app; CI, packaging and publication reject a
   mismatch. The pinned file is public and must be readable by the finalizer.
3. After native acceptance, set repository variables `DESKTOP_UPDATER_TEST`
   and/or `DESKTOP_UPDATER_STABLE` to exactly `true`. Absent/false TEST builds
   remain manual-only; absent/false stable does not add desktop artifacts to
   Python releases. Enabling either channel requires the complete signing pair;
   missing keys or any signature/source/asset mismatch aborts publication.
4. Cut a new owner-authorized tag. Signing happens after the final macOS app seal
   and Windows installer are produced. Every target signs its own manifest,
   verifies both signatures with the same Rust contract used by the shell, then
   uploads. `Desktop Release (Stage 2)` attaches the complete verified desktop
   set to the same tag after the core release stage; stable assets may therefore
   arrive after the Python finalizer publishes the release. The updater ignores
   a release until its target's complete signed metadata and payload are present.
   The mirror follows both stages and reconciles partial publication safely.
   Never retrofit rc14 or overwrite a published asset, and never rotate the
   public key without a planned bridge release signed by the currently trusted
   key.

Dependencies: shared `minisign-verify` 0.2.5 / `base64` 0.22 / `semver` 1, HTTPS
`reqwest`, and native archive/temporary-file support. The shell downloads and
verifies updates itself; no updater plugin is installed. The frontend needs no
updater JS permission or plugin: it opens the native owner through a fixed
navigation request.

### Residual native acceptance

Use disposable macOS arm64/x64 and Windows x64 installations with two newly
signed releases. Confirm startup checks without downloading; approve an upgrade;
verify the running app version, preserved sessions/settings/private Runtime,
backend versions, and relaunch. Repeat with corrupt payload/signature, mismatched
source/target/version, interrupted download, insufficient permissions/disk space,
installer cancellation/failure, and channel switching. Test Windows paths with
spaces and non-ASCII, and macOS app replacement in a writable Applications
folder. Run with the actual release key and actual OS-signing policy. Local
fixture tests and CI do not claim that this real installation acceptance ran.
For Windows inner signing, the first 3.2.11 stable release waits for an
installed published RC updating itself to a second published RC; the procedure
is in `docs/plans/certum-windows-rc-signing.md`.
