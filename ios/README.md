# Avibe iOS shell

This directory contains the SwiftUI shell for Avibe's bundled mobile account
flow and Web Workbench. The app signs in through local React pages, discovers
the current account's permitted instances, loads the selected HTTPS origin in
a persistent `WKWebView`, and owns the platform boundaries that browser content
cannot own: navigation handoff, downloads, native dialogs, and microphone
permission.

Phase 0a deliberately keeps the Web composer. The shell and Web UI ship the
versioned `avibeNative` bridge together. The explicit
`keyboardResizesViewport` capability coordinates keyboard ownership so native
and Web resizing cannot both run.

## Current contract

- Bundle identifier: `bot.avibe.ios`
- Display name: `Avibe`
- Deployment target: iOS 17.4 (App Shortcuts limited to a later iOS need `AppShortcutsBuilder.buildLimitedAvailability`, iOS 17.4)
- The shell follows WebKit browser behavior except for the closed deviation
  list below. Origin-specific exceptions are not added for individual Web UI
  features.
- Configured instance and authentication origins stay in the primary WebView.
  Other primary-main-frame HTTP(S) navigation opens in
  `SFSafariViewController`.
- The primary runtime enables WebKit's interactive back gesture only when the
  immediate history item belongs to the selected instance origin. A
  back-forward traversal to authentication or another origin is rejected.
  Child windows retain their existing toolbar and do not enable this gesture.
- Subframes use WebKit's browser behavior for HTTP(S), `about:blank`,
  `about:srcdoc`, `blob:`, and `data:` navigation. A subframe cannot launch
  `mailto:`, `tel:`, or another external application scheme.
- Every ordinary `window.open` and `target="_blank"` target opens in a
  closable child WebView created with WebKit's supplied configuration,
  regardless of origin. This preserves `window.opener`; children apply the same
  rule recursively, and `window.close()` closes the matching child subtree.
  Each child shows its current host plus Done and Open in Safari controls; the
  latter opens the current HTTP(S) URL in the Safari app.
- Ordinary child-main-frame navigation stays in that child regardless of
  origin. Google, GitHub and Apple authorization remain intercepted, and external
  application schemes use the system.
- Microphone capture is granted only to the configured instance main frame.
  Authentication, external, and arbitrary subframes receive neither microphone
  access nor a native bridge.
- That main frame gets the microphone only when its page carries
  `<meta name="avibe-voice-consent" content="1">`: such a page asks each
  account before voice input sends speech to a third-party AI service, and the
  App adds no question of its own. A Workbench page without it (an instance
  older than that question) is refused with a native alert saying to update the
  instance. Any other page, such as a Show Page opened on its own under
  `/show/` or `/p/`, is refused without that alert.
- A cold start opens the account's last instance before asking avibe.bot
  (the session is checked behind it), but only while avibe.bot's last signed-in
  answer for that session is at most 14 days old. Past that, with no record of
  one, or with one dated in the future, nothing of an instance is loaded until
  avibe.bot has answered: the App asks first and then opens, and with no answer
  it stops at the instance list. The same holds for any open, for a page still
  open when the App returns to the foreground, for the Action Button's
  background take (past the limit it asks for the App instead), and for a Live
  Activity's requests (sent only to an address the session lists, within the
  limit). An App that keeps running renews the confirmation itself: from 7 days
  on, a return to the foreground reads the session quietly behind the open
  page. Reason: an instance address
  that leaves an account cannot become another account's for 30 days, so within
  14 days of a confirmation the address still leads to the instance avibe.bot
  listed. The limit trusts the phone's clock.
- The App records which instance addresses an account has opened. When
  avibe.bot has answered, signed in, twice at least a day apart without listing
  one of them, what that address left on the phone is removed: its site data in
  the account's WebKit store (localStorage, IndexedDB, Cache Storage, cookies of
  that host), its cached page, and this device's path choice for it. WebKit's
  own removal works per registrable domain (all of `avibe.bot`), so the App
  shows a page of its own at the address instead, without the network, and
  deletes that origin's storage from it. Other instances and the avibe.bot
  sign-in are untouched.
- On a cold start the App may show the instance's last page from its own
  cache (stored per store, account and origin, at most a day old). A cached page
  whose bytes carry `<meta name="avibe-cached-shell" content="1">` comes from a
  Web UI that keeps its shell while the instance cannot be reached, behind a
  replayable outcome; when the loaded page also sets
  `data-avibe-replayed-shell="1"` on its root element (it replays one, and is not
  at its setup fallback), the App uncovers it with the progress line while
  connecting. Any other cached page stays covered until the instance answers.
  When avibe.bot lists the instance offline, only such an uncovered page keeps
  the open (whether the answer comes before or after it is uncovered): it stays
  with the row 「实例不在线，显示的是上次的内容」 / "Instance offline. Showing your
  last content." offering Retry and Switch instance, and connects by itself
  when the instance answers it. A launch opens an instance listed offline only
  for such a page; otherwise the App shows the instance list, as before.
- Google, GitHub and Apple authorization are intercepted with an alert whose
  「去登录」 / "Go to sign-in" reads the session: the instance page asked
  avibe.bot to sign in, so the App's avibe.bot session has lapsed, and the
  read's `401` lands on the App's own sign-in screen, which offers the same
  provider natively (a session that still reads signed in shows the instance
  list). GitHub's are the `/login/oauth/` pages on `github.com` and Apple's
  `appleid.apple.com/auth/authorize`, each only when its `redirect_uri`
  returns to an authentication origin, that is avibe.bot's own sign-in.
  Sign-in for anything else (an MCP server an instance connects to) and the
  rest of those sites, including the device-code page an instance's Copilot
  sign-in opens, are an ordinary external site.
- Instance WebViews (primary and child) show no form accessory bar
  (previous / next / Done) above the keyboard: `FormAccessoryBar` gives
  WebKit's content view a runtime subclass whose `inputAccessoryView` is nil.
  This uses a private WebKit class, an App Review risk the owner accepted on
  2026-11-08 (`docs/plans/ios-app.md` section 5). Keyboard QuickType
  suggestions are unaffected. The bundled sign-in page keeps the default bar.
- A shake offers to undo typing only while the keyboard is up (`ShakeToUndo`).
- Coarse long-press-drag selection in primary-instance chat bubbles (`[data-message-bubble]`, `[data-own-bubble]`) can stop beside a CJK or full-width punctuation mark via an isolated-world script (`SelectionEndGuard`) fed touch points from `NativeHoldTouchObserver`.
- External application schemes from top-level browsing contexts use
  `UIApplication`.
- JavaScript alerts, confirmations, and prompts use native alerts. Their
  completion handlers are completed exactly once when the user responds or
  when the owning page, WebView, or content process goes away.
- Trusted instance HTTPS downloads, instance-origin `blob:` downloads, and
  instance-frame `data:` downloads use `WKDownload`, a unique temporary
  destination, and the system activity sheet. Other HTTP(S) download targets
  open in `SFSafariViewController`; all other download sources are rejected.
- Each phone account uses one persistent named `WKWebsiteDataStore`. The hidden
  account transport and runtime WebViews use that store at different lifecycle
  phases, so WebKit remains the only cookie owner and sessions survive app
  launches without native cookie snapshots. (The App's hidden instance
  client has a store of its own, in memory, and is given the instance's
  session cookie from this store; nothing is kept or written back:
  `InstanceSessionCopy`, under Talk to Main Bot.) Account transitions release the
  runtime primary and child WebViews plus the hidden transport before rotating.
  Every created identifier enters a persisted ownership ledger before WebKit
  creates the store. Launch and post-rotation sweeps remove only non-current
  ledger entries, retaining failed UUIDs for later retry and never enumerating
  or touching stores outside the app account owner's ledger. There is no legacy
  orphan migration because no released Avibe version created these mobile
  stores. Runtime primary WebViews, popup children, SwiftUI-dismantled
  controllers, and the hidden transport contribute weak release barriers.
  Rotation gives all barriers one shared one-second deadline. If any remain
  retained, the app activates the fresh store without deleting old stores in
  that rotation; their ledger entries are retried at the next launch or
  rotation.
- Primary and child WebViews are created through one factory and pinned to the
  container safe area at the leading and trailing edges. Vertically, the
  factory's `install` takes one extent for both edges, because a document
  reserves the safe areas itself only by declaring `viewport-fit=cover`, which
  covers every edge at once. The primary runtime WebView spans the container
  top and bottom, and the SwiftUI browser route lets that container reach the
  screen top and bottom, so the instance page draws behind the status bar and
  the Home indicator and reserves them through `env(safe-area-inset-*)`. Under
  the old-Web account fallback toolbar the container starts below the toolbar,
  so the page does too. A child window shows arbitrary origins under native
  chrome and spans the safe area, below its navigation bar. One shared native
  viewport owner consumes keyboard end-frame notifications for runtime, popup, and
  bundled onboarding WebViews. It moves the bottom constraint only for a
  docked frame that overlaps the safe-area bottom, measures the overlap from
  the resting edge so the WebView ends at the keyboard top, follows the system
  animation duration and curve, and returns to the resting edge when the
  notified frame leaves that bottom. Floating and undocked frames never move
  it. Geometry and app lifecycle callbacks recompute the constraint from the
  last frame, discarding that frame only when the window bounds changed.
- The shell never sets `contentInsetAdjustmentBehavior`: once an app sets it,
  WKWebView stops deriving it from each document's `viewport-fit`. WebKit
  therefore gives an ordinary document the automatic insets below the status
  bar and above the Home indicator with `env(safe-area-inset-*)` at 0, and
  gives a `viewport-fit=cover` document no inset and the real values through
  `env()`.
  The instance `ui/index.html` does not declare `viewport-fit`, and Safari and
  the Home Screen app keep that declaration. While an instance document holds
  the outer-scroll lock described below, the bridge script appends
  `viewport-fit=cover` to its viewport declaration, unless the document
  already declares `viewport-fit`, and restores the declaration on release.
  Only the Workbench AppShell requests that lock, and it reserves every
  safe-area edge through `env()`, so the locked document's headers, tab bar,
  composer, drawers, and dialogs pad the status bar and the Home indicator
  exactly once. The declaration
  lives in the shell's bridge script, so already-deployed instances receive it
  without a Web change. Authentication, consent, and other unlocked documents
  keep their own declaration and WebKit's automatic inset.
- The status bar text follows the effective theme of the surface under it, not
  the system appearance. SwiftUI's root hosting controller hands
  `childForStatusBarStyle` to its newest representable controller, as long as
  nothing in the app sets `preferredColorScheme`. Over a runtime that is
  `WebViewController`, which returns `.darkContent` for a light page,
  `.lightContent` for a dark page, and `.default` while the page's scheme is
  unknown or the load-failure view covers it. When Account covers the runtime,
  the bundled page's controller is newer and keeps `.default`, matching that
  page's system theme. The shell's bridge script reads the computed
  `color-scheme` of the element the primary document draws at the top of the
  viewport. That inherits the root's, which the Web stylesheet sets per
  theme, unless a layer that is dark in every theme, such as the image viewer
  or the search palette, declares `color-scheme: dark` itself. The script
  reports the result through the internal `appearance.colorSchemeChanged`
  signal described below. Deployed instances need no Web change for the
  theme; the dark-layer declarations arrive with the Web UI. Only native presentation follows the page: the status
  bar, the strip behind it, and the old-Web fallback toolbar. No WebView's
  appearance is overridden, so `prefers-color-scheme` stays the system's and a
  page that follows the system keeps following it. Before the first report,
  the opaque WebView draws the system background under a `.default` status
  bar. An instance reload keeps the last scheme until the new document reports
  its own, and a commit to another origin resets it.
- Outer scrolling uses WebKit defaults until an instance-origin Workbench
  document requests `viewport.setOuterScrollLocked({locked: true})` for its
  own WebView. Each WebView keeps independent lock state. The lock is released
  on AppShell teardown, `pagehide`, or that WebView's next main-frame
  navigation commit, and reacquired on `pageshow` when WebKit restores the
  Workbench from its page cache. The Web UI disables `useIosKeyboardInset`
  only when the bridge declares `keyboardResizesViewport: 1`. On a phone, that same capability lets
  the Workbench hide its fixed bottom tab bar and matching clearance only while
  a focused editor has caused a software-keyboard-sized viewport contraction.
  Home quick tasks reveal the complete shared composer after the native
  viewport settles. Hardware-keyboard focus and phone rotations rebase the
  keyboard-free geometry without hiding chrome; a known software keyboard stays
  active across rotation until the resized viewport recovers. Safari and
  installed Web apps keep their existing chrome behavior.
- `AppIcon.appiconset` contains one opaque 1024-by-1024 RGB icon with square
  corners and no alpha, built from the native 1024-pixel Vibey source with the
  same composition as the earlier 512-pixel Home Screen artwork.
- The user agent includes `AvibeiOS/<CFBundleShortVersionString>`.

The closed deviation list is:

1. Primary-main-frame HTTP(S) navigation outside the configured instance and
   authentication origins opens in `SFSafariViewController`.
2. Google, GitHub and Apple authorization endpoints for avibe.bot's sign-in
   are intercepted in instance WebViews. The App signs in with them natively
   (the system sign-in window, Apple's sheet), and Google also rejects
   embedded browsers.
3. Top-level external application schemes use `UIApplication`; subframes
   cancel them.
4. Microphone capture is automatically granted only to an instance-origin
   main frame.
5. Admitted downloads use `WKDownload` and the system activity sheet.
6. The origin-checked native bridge is available only to an instance main
   frame.
7. The primary runtime enables WebKit's interactive back gesture only for an
   immediate selected-instance history item and rejects cross-origin
   back-forward traversal.

## Native bridge v1

`NativeBridge.swift` injects `window.avibeNative` at document start. The Web UI
accesses it only through `ui/src/lib/native.ts`.

```ts
interface AvibeNative {
  contract: 1;
  platform: 'ios';
  shellVersion: string;
  capabilities: Record<string, number>;
  call<T>(method: string, params?: object): Promise<T>;
  on(event: string, handler: (payload: unknown) => void): () => void;
}
```

Each message is accepted only when `frameInfo.isMainFrame` is true and
`frameInfo.securityOrigin` exactly equals the configured instance origin.
Instance-origin child main frames receive the bridge because WebKit supplies
them the shared configuration; authentication and external child documents,
all subframes, and direct transport calls from those frames remain rejected.
The viewport method additionally requires the source to be a WebView managed
by the shared factory. Both the primary WebView and an instance-origin child
can therefore lock their own outer scroll state; an unknown WebView receives
`forbidden`. Before the bridge script posts a lock or release, it adds or
restores `viewport-fit=cover` in the calling document's viewport declaration,
as the current contract describes. Account-action registration requires the
source to be the selected-instance primary WebView; a child receives
`forbidden`.
The document-start bridge also reports the internal
`navigation.historyChanged` signal after `history.pushState` or
`history.replaceState`. It is not an advertised capability and carries no
history data. The trusted primary-main-frame handler uses it only to reread
WebKit's current and immediate back items; the controller rejects child
WebViews, and those native origin checks remain the gesture authority.
The same script reports the internal `appearance.colorSchemeChanged`
signal with `{scheme: "light" | "dark" | null}` when the computed
`color-scheme` at the top of the viewport changes. It rereads it, at most
once per frame, on root attribute mutations, body child insertions and
removals (the layers dialogs, viewers, and palettes portal in), stylesheet
loads, and `prefers-color-scheme` changes, and directly on document load and
a page-cache restore. A layer that declares its own scheme is therefore a
body-level layer. It is not an advertised capability either. Only the primary
WebView's report drives the status bar; a child receives `forbidden`.

The native bridge method surface is fixed:

| Capability | Method | Result |
| --- | --- | --- |
| `accountPresentation: 1` | `app.showAccount()` | `null`; covers the runtime with the bundled account page, closing child windows; the primary keeps its document for Account Back |
| `accountPresentation: 2` | `app.setAccountActionAvailable({available})` | `null`; primary Workbench display hint used to suppress or restore the old-Web native fallback |
| `app: 1` | `app.info()` | `{contract, platform, shellVersion, capabilities}` |
| `app: 1` | `app.openExternal({url})` | `{opened}` for `http`/`https` URLs with a host and `mailto`/`tel` URLs with a target |
| `showHomeScreen: 1` | `app.openShowInSafari({sessionId, url})` | `{opened}`; opens the server-authorized, credential-free HTTPS Show address in an in-app Safari view after isolated access reads |
| `appLock: 1` | `appLock.status()`, `appLock.setPolicy({policy})` | The contract in `ui/src/lib/appLockContract.ts`: `{policy, available, biometry, biometryState}`, and for a change `{ok, reason?, status}`. A change is saved only after one `.deviceOwnerAuthentication`; see App Lock below |
| `device: 1` | `device.describe()` | `{kind: "iphone_app", display_name, installation_id?, aliases, app_version, system_version}` for the selected instance's main frame only, else `forbidden`; the page sends it to that instance's `POST /api/devices/self` once per load. `display_name` is the model ("iPhone 16 Pro"; "iPhone" for one the App doesn't know yet); `installation_id` is HMAC-SHA256(push installation secret, `avibe-device:v1:` + instance id), 16 bytes hex, so it is new after a reinstall and can't be linked across instances; `aliases` are `{source: "health", id}` (only to the instance Health is paired with) and `{source: "schedule", id}`. Display and grouping only. `device.describe({health_binding: true})`, used by the page's report alone, also asks the paired instance for a one-use Health binding ticket (`POST /api/mobile/device/v1/binding-ticket`, at most 3 seconds, one every 30 seconds, only for a description with an installation id; after a 404, a 405 or an older tunnel's code-less 401 that instance is not asked again in this process) and adds it as `health_binding_ticket` only in front, on the current account, while Health is paired with this instance; otherwise, and on any failure, the property is left out. The ticket is kept nowhere, and no answer to that request changes the Health connection |
| `haptics: 1` | `haptics.impact({style})` | `null`; styles are `light`, `medium`, `heavy`, `soft`, or `rigid` |
| `haptics: 1` | `haptics.notify({type})` | `null`; types are `success`, `warning`, or `error` |
| `haptics: 1` | `haptics.selection()` | `null` |
| `keyboardResizesViewport: 1` | No method | Declares that UIKit shrinks this WebView to the docked keyboard frame and returns it to its resting edge (the screen bottom for the primary, the safe-area bottom for a child) when the keyboard leaves |
| `notifications: 1` | `notifications.reconcile({unreadSessions, asOf})` | `null`; from the selected-instance main frame. `unreadSessions` names at most 1000 distinct Session ids (each at most 200 characters) with unread messages in one whole unread map; `asOf` is a device time in milliseconds at or before that map's request. The App removes this instance's and account's delivered `session:<id>` notifications for ids not named and delivered by `asOf` (a future `asOf` counts as now), and from then on that runtime's zero badge retires nothing. Any other value is `invalid_argument` |
| `push: 1` | `push.status({vapidPublicKey?: string})` | `{state: "unavailable" | "off" | "on", revokeState: "active" | "absent" | "pending", endpoint?, keys?}`; read-only and scoped to the current account, bind generation, and instance origin. `state: "on"` and `keys` require a matching VAPID key; cleanup facts remain visible across VAPID rotation, and a pending revoke remains `off` with its concrete endpoint. |
| `push: 1` | `push.subscribe({vapidPublicKey, forceResubscribe?: boolean})` | `{endpoint, keys: {p256dh, auth}}`; `forceResubscribe` requests a concrete replacement even when one matching active registration exists; the Web UI submits this subscription through the existing instance API |
| `push: 1` | `push.unsubscribe()` | `{revoked: boolean, revoke: "confirmed" | "pending" | "not_needed"}`; native confirms the concrete registration revoke, reports no scoped target, or retains a pending revoke for recovery |
| `voice: 1` | `voice.permission()` | `{state: "granted" | "denied" | "prompt"}` without prompting |
| `voicePermissionRequest: 1` | `voice.requestPermission()` | `{state: "granted" | "denied" | "prompt"}`; instance document with the voice-consent marker only (same gate as `voice.captureStart`), takes no parameters. Asks with `AVAudioApplication.requestRecordPermission` only when undetermined, the App is active in front, and App Lock is not covering the page; concurrent calls coalesce onto one system question and all receive the answer. If iOS itself drops the system callback while permission remains undetermined, subsequent callers wait until the App restarts. |
| `voiceCapture: 2` | `voice.capturePrepare()`, `voice.captureStart({take})`, `voice.captureStop({take})`, `voice.captureKeepAwake({enabled})` | The in-App hold's microphone, instance document only (`NativeHoldCapture.swift`). Prepare sets the audio session's category and starts nothing; start activates it and answers `{sampleRate: 16000, activateMs, engineMs, haptics, inputPort}` once the input runs (`inputPort`: `built_in`, `bluetooth`, `wired`, or `other`), or fails `permission`, `busy` or with the step; `take` is 1–64 letters, digits, `-` or `_`. Audio arrives as `avibe:native:voice.capture` events `{take, pcm}` (base64 Int16 little-endian mono, the first at once, then about 100 ms each), and the take's end as `{take, ended: true, reason?}` after its last audio. The App ends a take itself when it goes to the background, its page goes, or the system interrupts or changes the input. Version 2 adds `voice.captureKeepAwake({enabled})` (`null`; requires a single boolean `enabled` key, else `invalid_argument`): suppresses the screen idle timer (`UIApplication.shared.isIdleTimerDisabled`) only while an adopted take owned by the calling WebView is running (enabling without one, or disabling from another WebView while another page's take runs, is a no-op), and always releases it on every take end and on `appWillResignActive` |
| `voiceHold: 4` | `voice.holdSurfaces({surfaces, holdMs?})`, `voice.holdAdopt({take})`, `voice.holdReject({take})` | The App recognises a hold itself (`recognised` at the hold threshold) and sends `{phase: "live", take, surface}` once the first real (non-zero, post-restart) audio buffer has arrived at or after recognition (or 300 ms of exact zeros without a configuration change on a Bluetooth input); the vibration fires in the same turn while the finger is still down (on a locked take with the finger lifted, the page gives the vibration and `cueMs` stays empty). When the output route is not Bluetooth, the session omits `.allowBluetooth` during the take (and restores it on deactivation) so it opens the built-in microphone directly without an HFP detour; an interruption before the first real audio while the finger is down or the take is adopted restarts the input once. Version 4 adds `{phase: "live"}` and delays the vibration until audio is live. The page names up to eight surfaces `{id, x, y, width, height, start?, startAfterMs?, prepare?}` (the WebView's own points) where a hold may record now, and its hold threshold `holdMs` (100–500, default 200; any other is `invalid_argument`); an empty list ends it. Only a consent-marked document (as for `voice.captureStart`) names a surface: another gets `failed` `consent`. Only the instance's own WebView is watched: a popup gets `failed` `unwatched`, and the page goes on recognising its holds itself. One WebView's list at a time, and its calls count in the order the page made them: a list overtaken by a later call, or by its document going, gets `failed` `superseded`. A passive recogniser sees each touch (it cancels and delays nothing). On a surface, at touch-down the App prepares the input off the main thread (session and engine, nothing started) and starts it at the later of "prepared" and `startAfterMs` (0 to 500 ms; 50 when the page names none), and only if the touch, asked on the main thread once every touch event that reached the App has been handled, is still down and within the slop: **a lift before the input starts never opens the microphone**, and a stalled main thread starts nothing (a hold made then records from when it is free). `start: "recognition"` (or `avibe-diagnostics://voice/hold-quiet?on=1`) starts it with recognition instead; `prepare: "start"` prepares nothing before the start; when other audio plays or the route is Bluetooth nothing is prepared before the hold is recognised. A list with any other key or value is `invalid_argument`, so a page sends the new keys only from version 3. At the threshold (10 pt slop), once it has handled every touch event that reached it (a lift it had not yet heard of ends the press as a tap, with no cue; the touch itself is asked, since UIKit does not report the lift of a press the page took for itself), it dispatches `avibe:native:voice.hold` `{phase: "recognised", take, surface}`. When the input cannot start for a take no page has taken, the page gets `{phase: "failed", take, surface, step}` instead of audio: the App is not following that press, and the page goes on recognising it itself. The take's audio waits in memory until the page calls `voice.holdAdopt` (answer `{sampleRate, timings}`; the same consent-marked document), then arrives as `voice.capture` events, what was recorded since touch-down first; the page ends it with `voice.captureStop`, and gets `{phase: "timings", take, timings}`. A press whose surface the page takes back is counted as a tap when its touch, asked, has lifted (the tap that focuses the composer: the page takes it back before the App learns of the lift). When the touch is already gone by then (on a phone, once the keyboard is up), it is counted with the most it can have lasted instead of its length (`lost`, and per threshold `c…`: it surely ended before the input could start). Only a press taken back under a finger still down is kept as `withdrawn`. The audio of a touch that ends as a tap or a scroll is dropped when the touch ends and never leaves the App's memory (a touch shorter than the threshold by its own timestamps is a tap, even if its end was handled late); so is a take the page rejects or does not adopt within 1 s of recognition (`end=unadopted` in its timings), or whose input has passed on 2 s of audio before the page adopted it (the input counts this itself, on the thread its audio arrives on, and stops there: the bound holds while the main thread is stalled), and one cut off by App Lock, the background, an Action Button take or a withdrawn surface. After recognition the finger's slides are the page's: it gives the cancel haptics and decides what a release does (the App is not told of moves on a surface whose page took the press for itself, so at recognition it also asks the touch where it is, and gives none to a finger past the slop). Each hold's timings (numbers only, with how long the touch took to reach the App and when the input was asked to start), and counts of the touches that were not holds by duration (25 ms steps), with how many had the microphone started (`open`) and how many would have with a `startAfterMs` of 50, 80, 100 and 120 ms (`w50`…), are kept for the next Action Button message's `capture_earlier`; the counts since installation also ride in each hold's `timings` event (`taps`, in the form every page reads; `tapsLost` for the taps of unknown length). `avibe-diagnostics://voice/hold-quiet?on=1` (TestFlight and development builds) only prepares the input at touch-down and starts it at recognition. Version 1 (TestFlight 50.1 only) could give a tap the cue when the lift reached the App late; the page names surfaces from version 2. Version 2 (51.1) started the input at touch-down with no look at the finger, so a tap opened the microphone for a moment |
| `viewport: 1` | `viewport.setOuterScrollLocked({locked})` | `null`; applies to the calling managed WebView |
| `direct: 1` | `direct.status()` | `{preferred: "tunnel" \| "direct", sequence, closure}`; read-only, takes no parameters, and describes the instance the calling WebView was made for. Offered only when the App has a direct transport; this shell has none, so the capability is absent and the call answers `unsupported` |
| `directPreference: 1` or `2` | `direct.preference()`, `direct.setPreference({mode})`, event `direct.preferenceChanged` | This device's path choice for the instance, per account: `{mode, reverted: {at, reason: "unreachable", from} \| null, pendingRelaunch}`. Version 1 takes `automatic` or `tunnel`; version 2 also `direct` (「仅直连和中继」), offered only when the path controller enforces it (`DirectOnlyControlling`). `from` is the mode the App set back to automatic (an entry stored before it existed reads `tunnel`); `pendingRelaunch` is true when `direct` takes effect only at the next launch. Offered only with a direct transport |
| `directMeasure: 1` | `direct.measure()` | Takes no parameters; the path controller measures the direct or relay path in use and the tunnel (`DirectPathMeasuring`) and the App answers `{measuredAt, basis: "warm-https-health", samples: 5, current, tunnel}`, each leg `{kind, scope, relayRegion, ok, medianMs, maxMs, error}` or `null`. A second call while one runs is refused `busy`; the App answers `failed` if the controller has not answered in 35 s. Nothing is stored or sent off the device. Offered only when the controller can measure |

After a validated notification tap, the native shell emits
`push.opened({url})` to the selected instance's primary WebView. The event
contains only a same-origin path, query, and fragment; invalid, unavailable,
or mismatched notification context opens the instance recovery surface.

With a direct transport, the shell emits
`direct.transportChanged({preferred, sequence, closure})` to every
instance-origin document of the runtime, the primary and instance-origin child
windows, when what new connections prefer changes or when it closed
connections because their path was lost (`closure` grows). `sequence` orders
the changes while the App process lives. This shell never emits it: see the
next section.

Covering the runtime instead of closing it did not change any capability
number: `app.showAccount()` keeps its parameters and `null` result, and no Web
UI decision depends on whether the runtime survives, so current and older Web
UI both return to the same document without feature detection. The return path
belongs to the bundled page, which ships with the shell and learns it from the
`#runtime-account` start fragment; `#account` keeps the instance-list Back.

Replies use `{ok: true, result}` or
`{ok: false, error: {code, message}}`. The compiled errors are
`invalid_request`, `invalid_argument`, `forbidden`, and `unsupported`.
Unknown methods never expand the native surface.

The production Supabase Auth origin is an explicit primary-navigation
allowlist entry. If Avibe Cloud moves to another Supabase project, update that
origin and its navigation test in the same change.

## App Shortcuts

`AppShortcuts.swift` holds the App's one `AppShortcutsProvider`. It offers
"Open Main Bot" (`zh-Hans`: "打开主伙伴") to Siri, Spotlight, the
Shortcuts app, and Settings > Action Button > Shortcut. Its intent,
`OpenMainBotIntent`, runs in the App's own process with the App in front
(`openAppWhenRun`, and `supportedModes` `.foreground(.immediate)` from
iOS 26). It hands `/chat/ses_main?from=notification` to
`AppModel.openSelectedInstance(path:)`, which opens the selected instance the
way a notification tap does: the instance opens again, and its page receives
the path through `push.opened` once it loads. A request that arrives before
the scene or the bootstrap is ready waits for them, and only the latest
waits. Signed out, with no instance selected, or with the selected instance
unavailable, the App stays on the screen it shows anyway, with no prompt.

The main Bot's conversation is the Web UI's `/chat/ses_main`; the Owner's
Workbench creates `ses_main` on first use. Only the Owner has Bots: for
anyone else the server answers 404, and `from=notification` makes the Web UI
open the Inbox instead of an error. The shortcut adds no entitlement,
capability, extension, or Info.plist key. Its title and Siri phrases are
localized in `Localizable.xcstrings` and `AppShortcuts.xcstrings`. Xcode
extracts the metadata the system reads into `Metadata.appintents` in the
App bundle, and an XCTest checks it there.

### Talk to Main Bot (background voice)

The provider also offers "Talk to Main Bot" (`zh-Hans`: "和主伙伴说话") from
iOS 18, which is why the deployment target is iOS 17.4
(`AppShortcutsBuilder.buildLimitedAvailability`). Its intent,
`SpeakToMainBotIntent`, is an `AudioRecordingIntent`: it runs in the App's
process (`supportedModes` `[.background, .foreground(.dynamic)]` from iOS 26),
and Apple requires a Live Activity for as long as it records. It is also a
`LiveActivityIntent`: only then may it start its island from the background.
A starting press tries the background first; if that is refused, Avibe comes forward
(below).
`UIBackgroundModes` declares `audio`, which Apple requires to keep recording
once the App is in the background (`AVAudioSession.Category.record`); the
other Info.plist addition is `NSSupportsLiveActivities`. The background audio mode is
used only while recording a take the user started (App Store guideline
2.5.4), with the system microphone indicator and our Live Activity showing:
the audio session is activated when a take starts recording and deactivated
on every way it ends (send, cancel, the cap, an interruption, a failure, an
account change), and Avibe plays no audio. The system asks
for Face ID first (`authenticationPolicy` `.requiresAuthentication`), because
the main Bot acts on the user's computer.

- A run with no take starts one; a run while one records stops it and sends
  it, so a second long press of the Action Button sends. The Live Activity's
  Send, Cancel, Retry, and Discard are `LiveActivityIntent`s that run in the
  App's process. A take ends by itself after five minutes, is discarded under
  0.6 seconds, and is sent as far as it got when the microphone is
  interrupted.
- Once recording has begun, `VoiceCaptureController` reads the selected
  instance's `GET /api/asr/status`; nothing is transcribed or sent unless
  `consent` is `granted`. A missing `consent` field is an Avibe from before
  the voice consent question: the take is discarded and the Live Activity
  asks to update Avibe. `null` or `declined` discards the take; in front the
  App opens the main Bot's conversation, where the Web UI asks, and in the
  background the island says so. An unreachable instance is not a no: it is
  asked again when the take is sent, and if still unreachable the take is
  kept on the phone, unsent, and sent again by itself (after 2, 5, 10, 20
  and 30 s, then every minute, and when Avibe comes to the front; each send
  asks again first), its island saying 还没发出去，连上你的 Avibe 后会自动发送。
  with Retry and Discard (in front, where no island is drawn, a banner says
  the line). A take that could not be turned into text waits for Retry
  instead.
- Takes that are not sent yet are kept in order (`VoiceCaptureOutbox`): in
  `Application Support/VoiceOutbox`, excluded from backup, each a record
  (`<sequence>-<id>.json`: where it goes, when it was spoken, its
  transcription id, its `capture_attempt` and `capture_timing`, its words
  once transcribed, and whether its POST was begun) next to its audio. A
  new press never discards one: the earlier take gives its island up and
  goes on being sent. They are sent oldest first, one at a time, each as
  its own message; a take that stops while an earlier one is on its way
  waits behind it. While a take is sent again it stays kept, so a press,
  Discard or Retry is never swallowed; one send of a take runs at a time,
  and a take given up meanwhile makes no more requests (only a POST already
  on its way cannot be taken back, and `capture_earlier` then says
  `sentAfterEnd`). The order survives the App being ended: the next launch
  reads the outbox, asking about voice input afresh; a take whose POST was
  begun is never posted again (audio no record points at, from a write
  the App did not live to finish, is removed then), and no POST is made
  unless that marker
  reached the disk first. An expired instance session destroys nothing: a
  take found signed out waits for Retry, and one being recorded when that
  is found is stopped at once and kept.
- A take is sent without the user asking only within ten minutes of the
  end of speaking (`automaticWindow`): the schedule above, and once more,
  silently, when Avibe comes to the front. Then its island goes, and a
  lasting notification says 没发出去 · 这条语音没能发出去，打开 Avibe 可以重试。
  (scheduled when the take is kept, so it shows whether or not the App runs
  then; removed once nothing is unsent). From then only Retry sends it, a
  relaunch included (a send nobody asked for that outlasts the window, a
  slow transcription say, posts nothing), and it no longer holds newer takes back; neither does
  one that could not be turned into text. When Avibe comes to the front
  and something is still unsent, one alert says 有一条 3 小时前的语音没能发出去。
  (or 有 3 条语音没能发出去，最早的是 3 小时前。) with 重试 / 全部重试, which sends
  all of them oldest first, and 放弃, which deletes them. An unsent take is
  deleted after 24 hours, and at once on a sign-out or account change; a
  voice consent "no" discards it. At most 20 are kept.
- A take sent more than a minute after it was spoken tells the main Bot so:
  its message begins with one line, （这条语音说于今天 08:44，刚刚才送达。） (another
  day: （这条语音说于 11 月 19 日 23:10，刚刚才送达。）; in the phone's local time and
  the App's language), then a line break and the words, and
  `metadata.spoken_at` carries the time (ISO 8601). The model sees a
  message's text and a few rendered header lines, not its metadata, so the
  line is what tells it the instruction was not given just now. No
  sign-in, no microphone permission, or Live Activities turned off bring the
  App to the main Bot's conversation before anything records. A later
  `403 voice_consent_required` stops the take and keeps nothing. The take's
  file lives in `Caches/VoiceCapture` (excluded from backup, the default
  protection class) until it is sent or discarded; leftovers are deleted at
  launch.
- The take is sent as `POST /api/asr/transcribe` (the whole AAC take), then
  `GET /api/sessions/main` and `POST /api/sessions/<id>/messages` with
  `metadata.input = "voice"`. The reply arrives as the instance's usual
  notification. A failure before the message `POST` keeps the take, and its
  text once transcribed, for Retry for ten minutes. Once the `POST` was made
  its outcome may be unknown, so a failure there is reported and never
  retried: an instruction is never sent twice. An ordinary submission clears
  the Session's composer draft, so an unsent draft is read first and put back
  after, unless one was written meanwhile.
- A Live Activity this process does not hold is a leftover of a take whose
  process is gone (killed, or ended by the system); its recording is lost. It
  is ended at launch, and by any press or island button that finds it, shown
  for a moment as 录音中断了，没有发出去. Such a press records nothing; the next
  one starts a new take. A listening or sending Live Activity also goes stale
  on its own 90 seconds past the five-minute cap, and a stale one is drawn as
  interrupted, so no timer runs on for a take nobody holds.
- A starting press makes exactly one background try: the island, then a
  mixable session (`.playAndRecord` with `.mixWithOthers` and
  `.duckOthers`) as the first and only activation, then the recorder. Two
  public projects record from the background on an iPhone 17 this way, each
  press a process the press launched (legato `spikes/ios-keyboard/FINDINGS.md`,
  oliv `ios/docs/TESTING.md`): iOS lets such a process start audio once; a
  second start in it, or a non-mixable first activation, is refused. The
  owner's 38.1 presses were all in a warm process after an exclusive try
  (`!int`, then `!pla`). If the try is refused and the intent can bring
  Avibe forward (iOS 26), its island goes at once and Avibe records in
  front as soon as it is active (`.record`); only then come a haptic and the
  line 正在录音，再长按一次操作按钮发送. A press that waits more than 30 s to come
  forward never records. A stop press (or the island's Send) runs in the
  background and sends without coming forward. The intent stays an
  `AudioRecordingIntent` and a `LiveActivityIntent` (without the latter the
  island is refused from the background).
- No word is lost to the instance's round trip: the instance is asked
  about voice input once recording has begun. Until it says yes the audio
  stays on the phone; a no, an older Avibe or voice input being unavailable
  stops the take and discards it unsent, said in the App (in front) or on
  the island. A stop before the answer waits for it. The message carries how
  it recorded (`0` in the background, `3` in front, with the refused
  background try), the press's process facts (`pid=`, `start=`, `age=`,
  `byPress=` and `cold` when this press launched the process within 2 s and
  it was never shown, `scene=`, `presses=` that started a take, `session=`,
  `launch=`, `prevEnd=`, and `bgTries=` background activations this process
  made before), whether another App was playing audio and where sound goes,
  in `metadata.capture_attempt`, for example
  `3 [background warm pid=812 start=1795104000 age=95.2 byPress=0 scene=1 presses=2 session=0 launch=background prevEnd=- otherAudio=0 silenceHint=0 out=Speaker bgTries=2] (0 sessionActivate 561015905)`.
  `metadata.capture_timing` gives each step's milliseconds from the press (its reservation, after the leftover check):
  `island=`, `session=`, `record=`, `audio=` (the recorder's first audio, or `none` if it stopped without), and
  for a press that came forward `refused=`, `front=`, `frontIsland=`,
  `frontSession=`, `frontRecord=`; then `stop=<ms>:<press|island|interrupted|max|input>`,
  `tries=` (sends after it was kept), and what the audio session reported
  from the try's session on (at most eight): `intBegan=<ms>:r<reason>`,
  `intEnded=<ms>[:resume]`, `route<reason>=<ms>:<input port>`.
- With Avibe already in front at the press, the take records there at once
  with the exclusive session (other audio pauses and resumes after): the
  mixable one recorded music playing from the speaker (39.1).
- `capture_attempt` ends with which recorder took the take: `rec[recorder]`
  (AVAudioRecorder), or, when its `record()` said no in the background
  (39.1: navigation speaking, the mixable session already active),
  `rec[engine vp=1 recorder=0 prep=<0|1> in=<input available> port=<input>
  ins=<inputs> ch=<channels> rate=<Hz> cat= mode= opts= other= hint=]`: an
  AVAudioEngine input on the same session, with no second activation,
  writing the same AAC file. It asks for voice processing first (`vp=1`;
  `vp=0(<code>)` when that would not start and the plain input records);
  whether that keeps another App's audio out of the take is only known on a
  device. When the input changes under it
  (`AVAudioEngineConfigurationChange`) it takes the new input up into the
  same file, or, if it cannot, the take is sent as far as it got
  (`stop=…:input`). If the engine fails too, `engine=<code>` names the system's
  reason, and the press goes on in front as before; the refused try's
  `rec[...]` is kept with it.
- A press that left no message leaves one line on the phone (the last five,
  each at most 700 characters; `UserDefaults`): the time (UTC), what
  happened (`short:`, `cancel`, `start:<step> <code>`, `needsApp:`,
  `refused:`, `kept:<reason> {requests that did not reach the instance}`,
  `expired`, `discarded`, `discardedAll <n>`, `overflow`, `leftover`,
  `repeat`, `abandoned`, `noFront`, `nothingHeard`, `sendUnknown`,
  `sentAfter {…}`, `sentAfterEnd`), the press's
  facts and its steps. No audio and no words. The next message that
  arrives carries them as `metadata.capture_earlier` and they are then
  dropped; they never go out on their own.
- The microphone permission is checked before anything else; a missing one
  brings Avibe forward. If the audio session or the recorder then refuses to
  start, or the take's file or the Live Activity cannot be made, the user is
  told 录音没能开始 with the step where it stopped (准备录音文件, 设置音频会话,
  激活音频会话, 启动录音器, 启动实时活动) and the error as given (the system's
  number, or an ActivityKit error's type and case), never the permission
  line. The line is posted once as a notification that stays in Notification
  Center (thread `voice-capture`; tapping it only opens Avibe), which needs
  notification permission. It also shows on the island, except for
  启动实时活动, where no island exists and the alert Avibe shows on coming
  forward carries it. A run within a second of a start
  that failed and said so does nothing, so a press the system runs twice
  shows one notice.
- If the system will not start the Live Activity, nothing is recorded. When
  "Talk to Main Bot" has to bring Avibe forward, an alert says why.
- An account sign-out or change (`AppModel.prepareForAccountTransition`)
  stops and discards any take, releases its WebView, and makes a press still
  coming forward give up.
- Variant (a), behind a hidden switch that is off by default: once a take
  recorded in the background has been sent (its message accepted, its audio
  deleted), the process ends about a second later (held as a background task
  so the wait runs then; a wait that ran late is skipped), so the next press
  is a process launched for it (legato and oliv do the same; Apple's QA1561
  discourages ending an App, so it stays off unless the owner turns it on).
  It never ends a process that was ever shown, while Avibe is in front, with
  a take under way, or with health sync or push work in flight; the decision
  goes into the next press's `capture_attempt` (`prevEnd=`). The switch is
  not in Settings and not discoverable: in a TestFlight or development build,
  opening `avibe-diagnostics://voice/end-after-background?on=1` (or `on=0`)
  sets it; an App Store build ignores the URL.
- `VoiceCaptureInstanceClient` makes these requests as the signed-in user
  without the runtime WebView: a hidden `WKWebView` loads `/api/csrf-token`
  on the instance origin and runs same-origin `fetch` there, so `Origin` and
  the CSRF pair are WebKit's. The selection and the store identifier the
  account coordinator persisted are read and never written.
- That hidden view is on a store of the client's own, in memory only
  (`WKWebsiteDataStore.nonPersistent()`), not on the account's (2026-11-30).
  On the account's store it shared WebKit's connection pool with the page:
  a request made with the App's port closed left a connection there that
  took the page at the return (the direct path's section below). Once its
  document has loaded (`/api/csrf-token` needs no session) and before any
  request, the store is given the instance's session cookie from the
  account's named store (`InstanceSessionCopy`): that one
  cookie (`__Host-vibe_remote_session`, for exactly that host, `Secure`,
  `HttpOnly`, path `/`), through WebKit's cookie store. It is the only
  native code handed that cookie; the cookie is not logged, kept in a
  property or written to disk, and nothing is copied back (the instance
  renews by sliding, and sign-out revokes the session by its id). The order
  is deliberate: a process that has made no WebView yet (launched in the
  background for a take) is answered "no cookies" at once by WebKit,
  whatever the store holds, until something has been loaded. If the
  instance answers a request 401 `remote_access_login_required`, the
  session is copied again and that request made once more (a kept take
  keeps its client, and the account may have signed in since). A cookie store that does not answer within
  3 s at the load fails the request as unreachable (`session no_answer`),
  never as signed out; at the second copy the instance's 401 stands (it
  refused the request before doing anything with it, so a message POST is
  not one that "may have arrived"). The store ends with the view; an account change waits for
  the view as before.
- The client's store has no route of the App, so its requests never pass
  the App's local listener: they go by WebKit's ordinary path (the tunnel),
  in front and in the background, under 「仅直连和中继」 too. Nothing waits
  for the listener and nothing asks its port (the load gate, the
  background's port check and `direct_fault` are gone with the route). Each
  request that does not reach the instance is kept as which request, where
  it gave up (`loadp <domain> <code>`, `load …`, `webcontent`, `nodoc`,
  `js …`, `fetch0 <error> <ms>/<deadline>`, `http <status>`,
  `session no_answer`) and when, for `capture_earlier`. A take's
  transcription keeps one `dictation_id` however often it is sent.
- The `AvibeLiveActivity` widget extension (`bot.avibe.ios.live-activity`)
  only draws. It has no entitlements, no App Group, and no network; the views
  and their `VoiceCapture.xcstrings` table are also compiled into the App,
  which renders review frames from them.

## Remote direct path (inactive)

The design is `docs/plans/remote-direct-ios.md`. With a direct transport, the
App keeps the instance's origin and carries its connections over a direct
path when one works, or over the instance's public origin (Cloudflare in
Avibe's deployment) when not. WebKit's connections for routed instance hosts
go to one loopback HTTP CONNECT proxy inside the App, which picks a backend
for each new connection. TLS stays between WebKit and the instance or its
public edge; the shell adds no trust override and sees only ciphertext.

**Nothing in this shell implements a transport, and `AvibeApp` passes none.**
Without one, `AppModel` creates no `DirectPathController`: no listener, no
`proxyConfigurations` write (not even a clear), no `direct` capability,
`direct.status()` answers `unsupported`, no event, nothing of the listener's
recovery, and a runtime opens exactly as before. The tests hold this from outside the App's code: they count every
call of WebKit's `proxyConfigurations` setter in the process, on any store,
from before the App exists, and scan the process's listening sockets on any
address of either family, across launch, opening and switching instances,
background and foreground, and sign-out. The tests with a stand-in transport
show that the same capability, count, and scan do move.

With a transport:

- `DirectTransport.swift` is the seam. `DirectTransporting` is told which
  instance is selected, reports when its path is usable, being validated
  again, or lost, and opens byte streams under a stream tag (the selection,
  the rendezvous generation, and the path generation).
- `DirectConnectListener.swift` is the one proxy per App process, bound
  exclusively on `127.0.0.1` the first time a route is prepared, never at
  launch, and checked with a nonce. It answers `CONNECT <allowed host>:443`
  and refuses everything else: another host, a subdomain (which
  `matchDomains`, a suffix match, also sends it), another port, no port,
  userinfo, an IP literal, any other method, a body, and a head over 4 KiB or
  slower than 5 seconds. Bytes WebKit sends after its head are held, up to
  16 KiB, until a backend is chosen. For each connection it races a direct
  candidate, when one is authorized, against the public origin, which is
  dialled after a 500 ms head start or as soon as direct fails. The first
  ready candidate whose plan is still current wins; the others are closed
  having received nothing. The commit point is the grant: one main-actor
  turn validates the plan for the last time and records the relay as
  granted in the listener's authority, with no suspension between the two;
  the `200` follows. Before the grant a failure falls back; nothing undoes
  a grant, and after it a connection is never planned again, redialled, or
  replayed. The early bound is counted where WebKit's bytes are received:
  every byte delivered before the commit point counts, whoever was reading,
  so no cancelled watcher lets more be held; past it the CONNECT is closed.
  Bytes delivered after the commit point are the tunnel's, of any size. If WebKit
  closes its side before a backend is chosen, the race is cancelled. Each
  event of the path-generation table cancels races of plans made before it
  at once, and the CONNECT is planned once more, only under the same
  selection and account; a newer selection or account ends uncommitted
  CONNECTs of older ones. These retirements carry the generation and scope
  of their event, so one that runs late never touches newer work, and a plan
  that arrives after its retirement is not raced. An event closes only relays
  committed under plans made before it.
  Relays copy both directions with backpressure and half-close. At most 64
  connections; one more is closed at once.
- `DirectPublicBackend.swift` resolves the host, keeps only public unicast
  addresses (IPv4-mapped and NAT64 addresses are judged as IPv4), and dials
  exactly those numeric addresses on port 443, with no proxy, within 10
  seconds. A committed public connection that stays not viable for 5 seconds
  is closed.
- `DirectPathController.swift` decides each connection. Direct is authorized
  only for the selected runtime's exact host, on the current store, while the
  transport reports the current rendezvous generation usable, the account
  coordinator still has the runtime, the listener is ready, and the App is in
  the foreground. Each event closes what the close-and-keep table says: a
  lost path, a new rendezvous generation, and the background close direct
  relays and count one closure per host; a runtime stop closes direct relays
  and an account change closes all relays, without a closure; validating a
  path again closes nothing. Only relays an event itself closes are counted:
  the background counts its closure before it tells the transport to stop
  (which closes its streams), and a relay whose stream had already failed is
  not counted by a later event.
  A path is used only once the probation rule has adopted its link
  (`DirectProbation.swift`, docs/plans/remote-direct-probation.md): after a
  path died soon after it was taken into use, the next link waits 30 s,
  then 600 s, before plans, the preference and `direct.status` speak of it,
  and is probed once a minute meanwhile. The level is kept per account and
  instance across launches and reported as `path_guard`; with
  「仅直连和中继」 in effect a link is used at once.
  The background also closes the listening socket;
  the return re-binds the same port, publishes the closure, and only then
  answers a held `direct.status()`, and only for the runtime and store it was
  asked under: a runtime stop or an account change settles held answers as
  `failed`. Nothing is bound and no route is written in the background; a
  first bind under way there is retired (no route points at it), and a
  return's re-bind that ends there is parked for the next return. A bind of
  that port, or its check, that fails is tried again (the listener's
  recovery, below).
- **One authority per listener** (`DirectListenerLifecycle`): the phase
  (`idle`, `binding`, `verifying`, `serving`, `closing`, `closed`, `failed`,
  `stopped`), one bind generation, a monotonic "a route was published" fact
  that an account-store rotation does not reset, and the ledger of relays,
  each a candidate or granted. Every admission, grant, route publication,
  bind, ownership result, socket failure, close, and stop is one call under
  its lock, made before any `await`; the listener actor keeps tasks and
  connections, not a second record, and the controller's view of the
  listener is derived from the phase. Only `serving` admits relays as
  candidates, grants them, and publishes routes (the route write itself runs
  under the lock and counts only if it wrote); `verifying` answers only the
  ownership check. Leaving `serving` revokes every candidate in that same
  step, so none is granted later, whether or not the actor's cleanup has
  run; granted relays are kept by closes and by the fault, and end only by
  themselves, by an event's close, or by `stop`. `closed` can bind again. A
  listener a route was ever published to is never stopped or replaced;
  retiring an unpublished one is one locked decision against a failure, and
  a failure recorded first wins and is kept. A bind settles its own
  generation however it ends: its answer is the one arbiter, and the phase
  change that goes with an answer is made under the answer's lock, so a
  bind that returns is `verifying` for the generation it hands to its
  caller, and one that throws has failed unless a deliberate close or a
  stop took it first. A real bind failure is recorded where Network reports
  it. A relay this listener cancels (an event's close, a retirement, the
  listener leaving `serving`) loses its authority at once but keeps its
  record, and its slot against the limit of 64, until its task has ended.
- **The foreground watchdog.** One stay in the foreground has one deadline,
  5 seconds on the continuous clock from the start of the first bind or
  from a return with the listener closed (a conservative proposal, not a
  measurement). Attempts, bind generations, and close-to-bind handoffs
  inside the stay do not move it; leaving the foreground ends it, and the
  next stay has its own. The lifecycle applies the deadline at the start of
  every decision it makes, so a listener still neither serving nor failed
  at the deadline is failed for whoever asks next, a late confirmation
  included; the controller's single wake-up only delivers that. A failure
  like any other: the recovery follows. It is a
  backstop for a process that is running: it does nothing while the App is
  suspended.
- **The load gate** decides, synchronously and from the route table and
  the listener's phase, whether the shell may create or reload a runtime's
  WebView. Open: no route on the current store, a serving listener, or,
  after a failed attempt, a port that is closed or refusing (WebKit then
  leaves it for the public origin by itself; `allowFailover`). Held: a
  routed listener closed for the background or on its return's first
  attempt; in the foreground this is always bounded. Fault: something else
  may hold the port (a bind found it in use), so WebKit would send the
  host there. It is not terminal: the attempts go on, and
  it ends when one serves or finds the port merely closed; it holds in the
  background and across a return too. An open that meets a held or fault gate
  stays on the loading route in one slot owned by its runtime identity;
  Retry reloads only while open; the WebView's own automatic loads (its
  first load and the reload after its web content process ended) pass the
  same gate where they are made, and one that meets a held or fault gate
  is kept as one pending bit, made once when the gate opens and dropped by
  the controller's invalidation. The controller announces each change;
  nothing in the gate waits on a timer.
- **The listener's recovery** (2026-11-24, replacing the terminal listener
  fault of 2026-11-12, which showed "Connection lost — reopen the app" and
  ran the next launch without a listener). No failure of the listener is
  terminal. When the bind of the listener's port, its ownership check, or
  the listening socket fails for a listener a route points at, the
  controller binds and checks the same port again, attempt after attempt
  (0.25, 0.5, 1, 2 s apart, then every 5 s), for as long as the App is in
  the foreground, and says so (`listenerRecovery`: since when in this stay,
  the last failure, whether something else may hold the port).
  `docs/plans/remote-direct-ios.md` section 9 has the listener's side.
  What the shell does with it:
  - **Nothing is rebuilt.** The runtime, its WebView and its page stay, so
    what was typed and not sent is still there. A child window stays too.
  - **Only a runtime whose loads the gate does not let through is
    covered** (held or fault), so an unrouted host never is, and neither is
    a routed one whose port is merely closed: its page already loads over
    the public origin, and direct comes back when the listener serves.
  - **While its loads wait after an attempt has failed,** or while
    something else may hold the port: the thin progress line over the
    page. An ordinary return's first attempt shows nothing; it is over in
    well under a second. If
    the page's web content process ended meanwhile, the skeleton stands in
    for the blank WebView.
  - **Past `listenerRecoveryPatience`** (10 s, counted from when this
    stay's recovery began): the existing "can't reach" row over the page
    (`runtime.open.cached_timeout.*`), or, with no page left, the existing
    failure screen (`browser.error.*`), both with Retry. No new text. The
    attempts go on underneath.
  - **Retry** (`retryListenerRecovery`) asks for an attempt now, in place:
    the line again while it runs, the message back as soon as it failed
    too. Nothing asks the user to reopen the App, and no state needs it.
  - **An open under way** has its own line, rows and failure screen; a
    held open waits in its slot and goes on when the gate opens. Their
    Retry is offered under the fault gate too: nothing is reloaded against
    a port someone else may hold, but the tap binds the port again and the
    request is kept for that open (`heldRuntimeRetry`, one slot), with the
    line; it is made by itself as soon as the gate opens, so the user taps
    once. A newer open, another runtime, or a selection that ended drops
    it.
  - **The one cause an attempt cannot cure** is a port someone else holds.
    The App keeps trying and shows the message with Retry; it is cured
    when the other holder lets go. The App does not move to another WebKit
    store to load over the public origin meanwhile.
  - **No marker.** Nothing is written for the next launch, and every launch
    with a transport uses it. A launch with a transport removes the
    earlier version's marker (`avibe.direct.listenerFault`) unread.
  - Each failure is on record (step, error number, seconds in the
    background before that stay) in `direct.status()` and on the next
    rendezvous request, so the instance's log has it.
- `DirectRouteOwner` is the only writer of `proxyConfigurations` on an
  account data store, which the runtime WebViews and the hidden account
  transport share. A store's route lists exact instance hosts (at most 16 per
  process), points at the one listener, and has `allowFailover` on. It only
  grows: no host is removed and no route is cleared or switched, because
  WebKit does not reliably apply that. The route is written before the
  runtime's first load; `AppModel` shows a loading state for at most one
  second while the listener starts. A host whose runtime loaded without a
  route is never added to that store later. A new account store starts with
  none.

The time bounds above are proposals for source and tests, not measurements.

### 「仅直连和中继」 and 「线路测速」

The App's side is written against two protocols in `DirectPathSeams.swift`,
`DirectOnlyControlling` and `DirectPathMeasuring`, which the path controller
conforms to. Without a conforming controller the App offers neither:
`directPreference` stays 1, `direct` is refused, and there is no
`directMeasure`.

- **Setting it.** `AppModel` calls `setDirectOnly` for the host before its
  route is prepared at every open, and again at each change of the choice;
  a change opens the instance again where the page was, unless the
  controller says it takes effect only at the next launch
  (`directOnlyNeedsRelaunch`, answered as `pendingRelaunch`). Opens under
  `direct` use the direct path as automatic does. Each load of the
  instance the view starts calls `noteInstanceLoad` first.
- **The link.** A loaded page is not reloaded when it arrives. The
  controller's cut-over waits, up to five seconds, until the host's tunnel
  connections have carried nothing for a second, closes what is left, and
  tells the page as a closure. The page opens its stream again and catches
  up, on the link. Until 2026-11-28 the view was reloaded instead, at every
  open and every return to the foreground. One reload remains: when the
  cut-over closes a connection while the page's document is still loading
  (a navigation of the view started and not finished, the first or a
  later one, or its cached page still covered), the cut script, stylesheet
  or first read would not be made again, so the view loads the page again,
  on the link, and no closure is reported. Whether it was loading is asked
  before the close.
- **The control plane's host.** WebKit sends a route's proxy the parent
  domain of a routed host too (`avibe.bot` for an instance under it;
  measured 2026-11-28, and `excludedDomains` cannot keep it off without
  taking the instance's host off the route). The listener refused it, which
  only fail-over hid: under 「仅直连和中继」 the page's requests to avibe.bot
  (voice) failed. Now the listener carries one host that has no route of
  its own: the control plane's host, only while it is exactly the parent
  domain of a routed host. It goes to that host itself, on port 443,
  through the public opener and its address policy, under every choice,
  never over the direct path, in no count of the instance's connections,
  and fenced by the selection and account like any other plan. Once the
  last host under it has left its route (the fallback above), it is refused
  again. The parent of an instance on any other domain is refused as before.
- **No fail-over while the App is in the background** (automatic hosts,
  2026-11-29). At the background the App cuts the connections its direct
  path carries, and WebKit sends a GET that was in flight on one of them
  again by itself; with fail-over it went on a connection of WebKit's own,
  which the returned page then rode and no hand-over could close. So the
  route is written without fail-over first (`closeFailoverForTheBackground`,
  then a 50 ms wait in place, a guess until a device shows it), and with it
  again at the return, whatever becomes of the listener. A request the
  account's own WebView makes to avibe.bot in the background tells the
  direct path first (`DirectAppRequests.begin` → `beginAppRequest`), and
  the routes get fail-over back for the rest of that stay; one that began
  in front and is still under way when the App leaves keeps fail-over for
  that stay. A return after such a request behaves as before this rule: the
  connection that request left takes the page. The App's requests to an
  instance (a voice take, the Lock Screen card's registration) are not of
  this kind since 2026-11-30: their WebView has a store of its own, so they
  ask for nothing here and leave nothing in the page's pool.
- **The App's own requests to the instance under it.** A voice take and the
  Lock Screen card's registration go by WebKit's ordinary path (the tunnel)
  from their own store, in front and in the background: the choice is for
  the page's traffic (Product, 2026-11-28). They no longer open the host's
  route to fail-over, and no longer put the choice off to the next launch.
- **Going back to automatic** (`DirectOnlyRevertRules`; `reverted.from` is
  `direct`) happens only on evidence that this phone reached the instance,
  counted per bootstrap (an open, a return to the foreground, a drop):
  two rendezvous the instance answered without a link (a1); a fresh page of
  the instance and no link within 20 s (a2); three drops within 10 minutes,
  applied at the next evidence (b); the listener unable to serve in the
  foreground for 60 s from its first failed attempt that counts, not a
  first attempt, `waiting`, the background, or anything before a success
  (c); an open that runs out of time while c's clock runs applies c then,
  so the choice is never held for good. Rule b records nothing
  (`reverted` stays null: the page shows automatic and no line); a1, a2
  and c record when and from what. Not while the choice waits for the
  next launch. The App then sets the host back with `setDirectOnly(false)`
  and opens the instance again. Since 2026-11-28 also whenever a strict open
  fails or runs out of time before its first load (B in "Never locked out").
- **Never locked out** (Product, 2026-11-28). An open that fails or runs out
  of time before its first load:
  - under 「仅直连和中继」 goes back to automatic, with the dated line, and
    opens again (B);
  - for an automatic host whose every connection the listener gave up, with
    none carried, takes the host off the store's route for the rest of the
    process and opens again by WebKit's own path, as Safari does (C). The
    next launch tries the listener again.
  - 重试 on the failure screen tries one more way each press: the first goes
    back to automatic for a strict instance, or through the listener again;
    the second and later take the host off the route (C) and open by
    WebKit's own path.
- **A drop** (the controller counts one when a lost link has not come back
  in 10 s) is news, not a fallback: the App opens the instance again once
  through the route (stop, prepare, open), which is the one pass through
  the tunnel that can bring the link back.
- **A sign-in page in front** is never replaced: a2's 20 s do not run
  while the view is away from the instance; a drop's reopen waits until
  the view is back on the instance (or its way back fails); a revert is
  made without the reopen.
- **Measuring.** `DirectMeasureRunner` runs one measurement at a time and
  bounds it at 35 s, just above the controller's own 30 s.

## Mobile account onboarding

The app bundles the approved `mobile-app/*` React flow and exposes a separate
`window.avibeMobile` bridge only to its top-level
`avibe-app://bundle` document. A read-only `WKURLSchemeHandler` serves the
Vite build generated from the same source commit so ES modules, styles, and
image assets share one fixed local origin. Its fixed
surface is `session.bootstrap`, `auth.requestOtp`, `auth.verifyOtp`,
`auth.signInWithPassword`, `auth.verifySecondFactor`, `auth.verifyPasskey`,
`auth.signInWithProvider`, `auth.signInWithPasskey`, `session.refresh`,
`session.selectInstance`, `session.logout`, `app.returnToInstance`,
`app.openPage`, and the closed `app.openExternal` allowlist (the two install
guides and avibe.bot's Account security page). Instance documents, child
windows, Show Pages, and iframes do not receive these handlers.

### Sheet appearance

The instance and account sheets over a live instance, the native schedule
confirmation card (`SystemScheduleConfirmationOverlay`), and the Health consent
sheet (`HealthConsentView`) take the instance page's colour scheme
(`AppModel.runtimePageColorScheme`, the scheme the page reports for the status
bar). Each non-nil report is also remembered per instance ID in `UserDefaults`
(`InstancePageColorSchemeStore`, `"light"` / `"dark"` only; cleared on sign-out
or account change and pruned for removed instances) so surfaces opened before
the page loads—such as a confirmation card from a notification—start in the
instance's last known Avibe theme rather than flashing iOS's appearance, and
follow the system only on a first launch before any report has been seen. The
account sheet's controller and its presented container get the matching
`overrideUserInterfaceStyle`, so WebKit gives the bundled page that
`prefers-color-scheme` and the grabber and corners match. Until the bundled
page paints, the WebView is transparent over the page's own `--background`
(`MobileOnboardingViewController.pageBackground`), so the sheet slides in in
its final colour rather than WebKit's white. The bundled page still loads when
the sheet has appeared; no preloading.

### avibe.bot pages in the App

账号与数据 / Account and data, one page below Account, holds 隐私政策 /
Privacy policy and, as one plain red line at its very bottom, 删除账号 /
Delete account, so deletion is never on Account itself (owner, 2026-11-17).
Both (App Review 5.1.1(i) and 5.1.1(v)) call `app.openPage({page})`, where `page`
is `privacyPolicy` or `accountDeletion` and nothing else; any other value or
an extra parameter is `invalid_argument`. Native code owns the addresses:
`/privacy` and `/account/delete` on the control-plane origin
(`https://avibe.bot`). The page opens in a native sheet over the bundled page
with Done, the current host as its title, and a user agent ending in
`AvibeiOS/<version>`, so avibe.bot hides its site chrome and Cancel. It
receives no bridge.

- Account deletion uses the account's WebKit store, so the page is already
  signed in; only a signed-in account with no account change under way gets
  it (`signed_out` or `busy` otherwise). The WebView joins the coordinator's
  release barriers: the sign-out that follows waits for it before rotating
  the store and leaves the old store to a later sweep while it is alive.
  While it is open no instance can be selected: a notification tap is set
  aside (nothing opens and the page stays) rather than opening an instance
  of an account the page may be deleting. The privacy policy uses a non-persistent store.
- A page closes with the bundled page that awaits it: if the App changes
  route underneath, the page is dismissed and answers `{completed: false}`,
  and a presentation UIKit refuses answers at once.
- The pages use no JavaScript dialogs and no `window.open` the App must
  follow; the App implements no dialogs for them.
- Main-frame navigation stays on the control-plane origin; other web
  addresses and application schemes open in the system, as do new windows.
  Subframes load web content but launch nothing.
- avibe-bot-backend's agreed done signal is a main-frame navigation to
  exactly `/account/delete/done` on that origin, made only after
  `/api/mobile/session` answers 401 for the cookie jar. The App cancels it,
  closes the sheet, and `app.openPage` resolves `{completed: true}`; any other
  close resolves `{completed: false}`.
- Either way the bundled page then runs `session.refresh`. A signed-out
  answer is the existing explicit sign-out: the store rotates and the page
  shows Welcome (from the sheet, the App replaces it with the full-screen
  account page as for any account transition). A signed-in answer keeps
  Account. When the page reported the deletion but the read-back failed or
  still read signed in, the bundled page signs this device out
  (`session.logout`) so nothing of the deleted account stays.

A complete six-digit email or authenticator code starts verification as soon
as an edit completes it, whether typed, pasted, or offered above the keyboard
through `autocomplete="one-time-code"`. One edit sends at most one request: the
page's operation lock absorbs a duplicate input and change event, a re-render
never resends an unchanged code, and a failed code is sent again only after an
edit or a press of the button, which stays for retry. A code completed while
another operation runs, during a provider cooldown, or inside avibe.bot's
second-factor throttle window waits for the button. A recovery code is free
text and always waits for the button.

The email code's real input remains invisible while disabled for verification;
only the six decorative digits are displayed. An unsuccessful verification
unlocks the same input for correction or a pasted replacement.

The bundled surface fills the container safe area so its gradient reaches the
status bar and Home indicator. Its shared `h-dvh` viewport owns vertical
scrolling inside the mobile document lock, while the content column applies
top and bottom safe-area padding and grows from `min-height: 100%`. Every
screen therefore keeps long content reachable, including OTP with the software
keyboard, long email addresses, offline recovery, account details, and large
instance lists. The WebView reaches the container's top and bottom edges, and
the page declares `viewport-fit=cover`, so its `max(1.5rem, env(...))`
padding is the only inset on either edge. The shared native viewport owner
gives onboarding the primary runtime's container-bottom resting edge and the
same docked-keyboard frame handling.

The hidden account transport is a native-owned `WKWebView` with no message
handler. It loads only the configured control-plane auth configuration and runs
fixed scripts in `WKContentWorld.defaultClient`: public Supabase OTP requests,
the Supabase password grant, the existing `/auth/callback`, the mobile session
GET/DELETE endpoints, and the
second-factor `POST /api/two-factor/passkey-challenge` and
`POST /api/two-factor/verify`. The
isolated world is defense in depth, not a separate security process. The actual
boundary comes from the fixed control-plane origin, narrow compiled scripts,
no page bridge, and lifecycle separation from runtime WebViews. Access and
refresh tokens are transient script arguments and are never returned to the
bundled page or instance content.

The app's sign-in email is code-only. The OTP request names
`redirect_to=https://avibe.bot/auth/callback?source=ios-app`, and the
production Supabase email templates show only the code for exactly that
redirect; other control-plane origins, such as a Debug override, still receive
the link-and-code email. A sign-in link in the email opened Safari, which
consumed the one-time code the app was waiting for.

Readiness navigation has a native 30-second deadline. Fixed account scripts
share one `AbortController` deadline mechanism: OTP/session operations use 15
seconds and best-effort current-device DELETE uses 5 seconds. Both navigation
actions and responses must remain on the configured control-plane origin.
Fixed requests reject redirects, so email, OTP, tokens, and cookies cannot
follow another origin.
Timeout, abort, malformed response, and script failures map to `network`.
Only a Supabase verify-stage rejection maps to `invalid_or_expired`; provider
throttling preserves `Retry-After`, and OTP request rejections preserve the
provider error code.
The bundled page consumes that classification through one mapping shared by
every catch path. Only an explicit signed-out bootstrap/refresh result or a
completed logout enters Welcome. A failed cold-start or `#account` bootstrap
shows the existing retry presentation and retries only bootstrap; unknown,
busy, stale, inactive, and unavailable failures remain network recovery.

WebKit owns every persistent cookie. The account transport and runtime share one
named store, but the account transport is invalidated before an instance opens.
Account opened from an instance (`app.showAccount()` or the old-Web fallback
bar) covers the runtime instead of stopping it: the root view keeps the
primary WebView with its document, history, and scroll position, dismisses
the keyboard, and closes child windows, which would otherwise sit above the
account page as sheets.
That bundled page starts with `#runtime-account` and creates no hidden
transport. It reads the coordinator's session snapshot, and the first account
transition (refresh or sign-out) releases the runtime before it creates the
transport, so the two never overlap. Account Back calls `app.returnToInstance`,
which shows the same runtime controller again while the coordinator still
admits it. Selecting an instance (including the same one) and every account
transition release the runtime as before; `app.returnToInstance` then answers
`runtime_unavailable` and Back shows the instance list. The covered runtime
keeps running and receives no touches or accessibility focus. A JavaScript
dialog or finished download it raises meanwhile still uses the runtime's
ordinary UIKit presentation, above the account page; that path grants no
account operation.
The native coordinator is the single runtime admission authority. Login,
logout, refresh, account switch, and store rotation increment the generation,
revoke the selectable snapshot, and detach any runtime before their first
suspension. Selection and cold restore issue a generation/store runtime lease;
the AppModel route and WebView registration both reject a delayed old lease.
Logout can preempt an older account request, attempts current-device server
logout under its short bound, clears the stored selection, rotates to a new
named store, and removes the old store even when DELETE fails or times out.
Late results can mutate only the abandoned store and cannot restore the next
account.
The bundled page also admits one token-owning account operation at a time.
Every interactive control consumes the derived lock, and only the current token
may apply an async result or release the page for another operation.
Signed-out bootstrap, a stored-selection account mismatch, and a failed OTP
verification or password sign-in also rotate to a fresh store before another
account attempt.
Successful first delivery leaves resend available unless the provider returns
`Retry-After`; successful resends use the approved client cooldown, while any
provider cooldown takes precedence. A verification network failure keeps the
email and approved network presentation but clears the possibly consumed code,
leaving resend as the recovery path. A mobile-session 401 alone means signed
out; every other fetch failure preserves the current store and state.

Cold launch validates `/api/mobile/session` before restoring a selection. The
stored account id must match, the instance must still be in the authorized
list, and it must be available. Owned, explicitly shared, and permitted
Organization instances come from the backend's existing authorization rules;
availability is informational and the instance OIDC/consent flow remains the
entry authority. The app depends on backend PR #308, merged as
`1cea1dffdc3e68c6a2cc8594064bf94367485b5c` and successfully deployed to
Production by Vercel on 2026-11-05 at 18:44:16 UTC. Public no-cookie and health
probes return the expected 401 and 200. The owner separately verified production
email OTP on the iOS 27.2 simulator on 2026-11-06; this implementation lane used
no real account in automation.

The hermetic WebKit transport tests run serially, wait for fixture events with
budgets separate from the app's deadlines, and use numeric loopback origins for
cross-origin redirect checks. The hanging-readiness case uses a 3-second
readiness deadline, which a cold WebContent or GPU process launch on a loaded
simulator can exceed before the request is sent; it retries such an attempt
within the fixture budget instead of counting it. `ios-shell` uploads any available
`AvibeTests.xcresult` as `ios-shell-xcresult` after success or failure, including
compile failures. The hosted simulator now and then stalls WebKit's processes
for 30 s or more. A failed test runs once more alone only when its first
failure is a wait that ran out and its own log lines before that failure show
such a stall (a WebKit process launch of 20 s or more, a WebKit process
reported unresponsive, or a fixture bootstrap of 60 s or more); that rerun's
`AvibeTestsRerun.xcresult` joins the same artifact. An assertion failure, a
crash, or more than three failed tests fails the job without a rerun
(`ios/scripts/xctest_stall_retry.py`). A rerun is a warning on the run and a
line in its job summary, and its matched log lines are kept for 90 days as the
`ios-simulator-stall` artifact; `python3 ios/scripts/xctest_stall_retry.py
count` prints how many workflow runs reran a test per week. Signed-in App fixtures require a settled bootstrap and the
expected account and instance IDs: the picker route alone also occurs after a
bootstrap error. Fixture request attachments contain elapsed time, method, path,
and response status, not headers, query strings, or bodies. The password-error
mapping table establishes its own transport session once before checking each
row's grant request; production deadlines and separate cold-start tests are
unchanged.

### Two-step verification

An account with avibe.bot two-step verification passes its second factor in
the app after the email code (`docs/plans/2026-11-07-mobile-two-factor.md`,
design frames `mobile-app/two-factor/*`). The flow depends on avibe-backend's
`403 two_factor_required` session answer and its
`apple-app-site-association` file. A password sign-in reaches the same
second factor.

- `GET /api/mobile/session` answers `403 {"error":"two_factor_required",
  "email","gate","methods"}` for a session that passed the email code or
  password and owes the second factor; `401` still alone means signed out. The
  transport reports it as a signed-in discovery, so `auth.verifyOtp`,
  `auth.signInWithPassword`, `session.bootstrap`, and `session.refresh` return
  `{status: "twoFactorRequired", email, gate, methods}` and nothing rotates the
  store. `email` falls back to the address
  typed in this sign-in and is `null` when neither is known. Unknown method
  kinds are skipped.
- `auth.verifySecondFactor({method: "totp" | "recovery", code})` posts the code
  to `/api/two-factor/verify`, then reads the session again. Its errors are
  `invalid` (any `400`), `rate_limited` with `retry_after_seconds`, and
  `network`. A `401` from either step is the explicit signed-out answer: the
  coordinator rotates to a fresh store and returns `{status: "signedOut"}`.
- `auth.verifyPasskey()` fetches WebAuthn request options from
  `/api/two-factor/passkey-challenge` (`404` is `passkey_unavailable`), runs
  `ASAuthorizationPlatformPublicKeyCredentialProvider` for relying party
  `avibe.bot` with user verification required, and posts the assertion as
  WebAuthn `AuthenticationResponseJSON` (unpadded base64url) with the
  challenge token. Native code asserts only for `avibe.bot`; options naming
  another relying party are `passkey_unavailable`. Dismissing the system sheet
  is `passkey_cancelled`; every other system failure is
  `passkey_unavailable`. The options, token, and assertion pass only between
  the transport and native code, never to the bundled page.
- Both routes require a trusted Origin on cookie mutations; the transport's
  same-origin `fetch` supplies it. Success re-issues `avibe_session` with the
  proof into the account's WebKit store, which the runtime WebView shares, so
  instance OIDC on avibe.bot sees the proof. The proof belongs to this app's
  Supabase session, so the app asks once per sign-in.
- An account that must turn the feature on (`gate: "enroll"`) opens
  `https://avibe.bot/app/account/security` in Safari; "I've turned it on"
  runs `session.refresh`, which then answers with the `challenge` gate.

`Avibe.entitlements` adds `com.apple.developer.associated-domains` with
`webcredentials:avibe.bot` to Debug and Release. avibe-backend's
`/.well-known/apple-app-site-association` lists `68B2SQ6YK3.bot.avibe.ios`.
The owner enabled the Associated Domains capability for the `bot.avibe.ios`
App ID (Team ID prefix `68B2SQ6YK3`, confirmed) on 2026-11-07; its existing
provisioning profiles were invalidated and regenerate on the next automatic
signing. Simulator CI builds without signing, so it compiles the entitlement
but cannot exercise a system passkey. That check needs a signed build on a
device (or a simulator with the domain in developer mode) and an account with a
passkey, and remains manual.

### The passkey that lets in a new device

It is the passkey of the avibe.bot account (`docs/plans/new-device-sign-in.md`),
so `webcredentials:avibe.bot` covers it. The page that asks for it is another
one: an instance's page for a device that still waits, and its settings, send the
view to `https://confirm.avibe.bot`, which goes back to the instance by itself.
`NavigationPolicy` keeps that one origin in the main view as
`.deviceConfirmation`: neither a sign-in of avibe.bot nor a page of the instance,
without the bridge. A redirect through it counts toward no live document; its own
way back is a new navigation of the instance and counts like any. When it cannot
be reached, the page that sent there stays, with the person's other ways in, and
says so itself. Both offer this way only where the shell says
`capabilities.newDevicePasskey >= 1`.
Whether WKWebView offers the passkey on that page is shown only by a signed build
on a device with a passkey on the account; that remains manual.

### Protected Vault passkeys

The entitlement also lists `webcredentials:sandbox.avibe.bot`, the relying
party of the Protected Vault passkey
(`docs/plans/2026-11-10-ios-protected-vault-passkey.md`). WKWebView offers a
passkey to a third-party app only when the relying party is one of the app's
associated domains, so without this entry the system refuses every Vault
ceremony before a passkey sheet appears. `sandbox.avibe.bot` serves an
`apple-app-site-association` listing `68B2SQ6YK3.bot.avibe.ios` (vault-sandbox
`hosting/`).

The shell adds no Vault code and no bridge method. Setup, unlock, approvals,
signing, and reveal run the Web flow unchanged: the sandbox iframe in the
instance page, and the sandbox's own top-level setup and authorization
windows, which the shell shows as ordinary child WebViews. The sandbox calls
`navigator.credentials`, and WebKit presents the system passkey sheet. Native
code never receives the assertion or the PRF output, and
`MobilePasskeyAuthenticator` still asserts only for `avibe.bot`.

The protected tier needs the PRF extension, which iOS provides from 18.0; the
deployment target does not change. `ios/scripts/testflight.py` requires the
archived app to carry exactly the two domains. The device check is manual and
listed in the plan: passkey creation and assertion in the top-level sandbox
window, the window's result reaching the requesting iframe, and a PRF
assertion inside the sandbox iframe.

### Password sign-in

An account that set a password on avibe.bot (Account security) can sign in
with it instead of the email code (`docs/plans/2026-11-08-mobile-password-sign-in.md`,
design frames `mobile-app/password/*`). The email code stays the primary path
and the only way to create an account in the app.

- The email step offers "Sign in with password" under Send verification code.
  It switches the same form to password mode at once, without asking for the
  email first: the visible email field (now `autocomplete="username"`, typed
  text carried over, focused when empty) sits above the
  `autocomplete="current-password"` field, so iCloud Keychain can match the
  saved avibe.bot login through the existing `webcredentials:avibe.bot`
  association. "Sign in with an email code" returns to code mode with the email
  kept. Return in the email field moves to the password; Return in the
  password field submits; nothing auto-submits. Sign in, Forgot password, and
  "Use an email code instead" check the email first and show the page's own
  copy (the form sets `novalidate`, so WebKit shows no validation bubble);
  Sign in also needs a non-empty password. This one-form layout is the owner's
  change of 2026-11-09, replacing the first identifier-first password step.
- `auth.signInWithPassword({email, password})` returns the same session state
  as `auth.verifyOtp`, plus `weak_password: {reasons}` (`length`,
  `characters`, `pwned`) when Supabase accepted a password that no longer
  meets avibe.bot's rules. Its errors are `invalid_credentials` (a grant
  `400`, or any other grant `4xx`; Supabase also answers this for an account
  that never set a password), `email_not_confirmed` (a grant `400` with that
  code), `rate_limited` with `retry_after_seconds` from `Retry-After` when
  present (the page then waits 60 seconds), and `network`. A session `401`
  stays the explicit signed-out answer. Every failed attempt rotates to a
  fresh store, as a failed OTP verify does.
- The transport's fixed script posts `{email, password}` to
  `{supabase_url}/auth/v1/token?grant_type=password` with the anon key as
  `apikey` and bearer and `credentials: "omit"`, then posts the session pair
  to `/auth/callback` and runs the shared `/api/mobile/session` read, which
  reports `403 two_factor_required` to the existing two-step flow. It shares
  the OTP scripts' deadline, origin, and redirect rules. The password is a
  transient script argument: it is sent only in the grant's body and never
  returned, persisted, or logged, and errors carry fixed native messages
  rather than provider text. A bridge request's description, dump, and any
  log line built from it name parameters, never their values. The page keeps
  the password only in the email step's field state: returning to code mode
  clears it, and success or leaving the step unmounts it. Editing the email
  keeps it.
- "Use an email code instead" (shown for `invalid_credentials` and
  `email_not_confirmed`) and the forgot page's Send verification code call
  `auth.requestOtp` for the same email and enter the code step. Forgot
  password's Open in Safari opens `https://avibe.bot/app/account/security`,
  already on the `app.openExternal` allowlist; avibe.bot has no separate
  reset page.
- A weak password shows one non-blocking notice after any second factor and
  before the instances. Its `pwned` copy names the data breach; other reasons
  name the 8-character rule.

The page follows the approved default composition on every height and lets
the shared viewport scroll, as the shipped code and two-step screens do; the
password form scrolls its Sign in action above the keyboard while the field
has focus.

### Google, GitHub and Sign in with Apple

Owner decisions 2026-11-18: the App also signs in with Google and GitHub, in
the system sign-in window, and with Apple, in its native sheet. Welcome keeps
email as the one primary action and shows the three as one row of marks
(layout B). The backend wire is avibe-bot-backend's mobile provider exchange
(provisional until its independent security agreement); the App's side is
below.

- Welcome shows only the providers avibe.bot advertises for the App now:
  `mobile_providers` in `GET /api/config/auth`, read fresh by the hidden
  transport (without cookies) and added natively to a signed-out session
  answer as `providers` when it answers within 2 s (known names once each,
  in the App's order; a missing or malformed list means none). An answer
  without it leaves the page's last list, which starts empty: email alone.
  The App keeps the last list avibe.bot answered (memory and `UserDefaults`,
  an enum list, not per account) and refreshes it whenever an account page
  appears, signed in or not; a signed-out answer whose read is slower than
  2 s carries that last list instead, so Welcome after sign-out or on a cold
  start shows the row at once. Welcome also asks `auth.providers` (no
  arguments; refused in sheets) when it appears and when the App returns to
  the foreground on it, and replaces the row in place with the answer. The
  same read carries passkey sign-in (`passkey_login_enabled` exactly `true`;
  every iOS the App runs on has the passkey sheet): it is kept with the list
  and answered beside it as `passkey`, in signed-out answers and in
  `auth.providers`. So the App can ship before the broker serves a provider,
  and each way in appears when avibe.bot enables it.
- Passkey sign-in with no email first is the closed `auth.signInWithPasskey`
  (no arguments; the sheet forbids it), apart from the second-factor
  `auth.verifyPasskey`. The coordinator runs avibe.bot's primary passkey
  options, the system sheet with no allow-list and verify in one fresh
  store, then reads the session as a request of its own. A closed sheet
  cancels the flow and any attempt that does not sign in retires the store,
  but a store that holds an accepted verify is kept until its session is
  read (a `401` there retires it), so trying again reads it without a
  second sheet or verify. `503` is passkey sign-in switched off
  (`provider_unavailable`); a `403` is avibe.bot's HTTP boundary (`network`).
- The bundled Welcome calls `auth.signInWithProvider({provider})`, with
  `provider` exactly `google`, `github` or `apple`; any other value or an extra key
  is `invalid_argument`, and the sheet forbids it like every auth method. It
  answers like `auth.verifyOtp`. Errors: `provider_cancelled` (the page shows
  nothing), `provider_unavailable`, `provider_email_unverified`,
  `invalid_or_expired`, `rate_limited`, `network`.
- `MobileSessionCoordinator.signInWithProvider` is a login transition like
  the email code: generation bump, selection cleared, runtime released, a
  fresh signed-out store first (the backend refuses an active account
  cookie), and a fresh store again after every attempt that does not sign
  in, a cancel included. Each attempt draws a 32-byte verifier and a 32-byte
  state (unpadded base64url) and sends the S256 challenge; they, the
  transaction and the one-time code live only in native memory and the
  transport's fixed-script arguments, never in the bundled page, logs or
  storage.
- The hidden account transport posts `/api/mobile/auth/start` and
  `/api/mobile/auth/exchange` with fixed scripts, same origin, no
  redirects. Native opens only the answered browser address that is exactly
  the control plane's `/api/mobile/auth/browser` with one `launch`
  parameter, in `ASWebAuthenticationSession` with the `https` callback
  `<control plane host>/mobile/auth/complete` (iOS 17.4, the deployment
  target; `webcredentials:avibe.bot` and avibe.bot's
  `apple-app-site-association` authorise it) and
  `prefersEphemeralWebBrowserSession` off, so Safari's Google or GitHub
  sign-in is reused. The callback is read only in its exact shape:
  `https`, that host and path, no port, userinfo or fragment content (the
  backend may end it with a bare `#` so the browser drops an earlier hop's
  fragment), `state` equal in constant time, and exactly one of `code`
  (opaque, at most 4 KiB) or an `error` the App knows; anything else is
  `invalid_or_expired` and is never exchanged. The answered browser address
  must carry a canonical 43-character `launch`, and start's `transaction_id`
  and Apple `nonce` must be canonical too, or nothing opens (`network`).
  The App has no URL or user-activity handler for the callback path, so an
  unsolicited callback reaches nothing.
- The exchange's `204` sets the account cookies in this store; the
  existing `/api/mobile/session` read then decides: signed in, the existing
  two-step gate, or `invalid_or_expired` for `401`. An optional
  `Avibe-Account-Created: 1` is the backend's attestation that this
  exchange created the account; native keeps it for the account generation
  and adds `new_account: true` to that signed-in session's answers, a hint
  for the empty state only. Any account transition retires it.
- Apple: `/api/mobile/auth/start` answers the server's raw nonce. The App
  asks Apple for the email scope only (the name is never sent), with
  `nonce` = lowercase hex SHA256 of that nonce and `state` = the attempt's
  state, requires the returned `state` to be equal (constant time), and posts
  the identity token and the authorization code (UTF-8) with the verifier to
  `/api/mobile/auth/apple`, which answers like the exchange.
- Any account transition, sign-out included, closes an open sign-in window
  or Apple sheet, and its attempt can no longer exchange.
- `Avibe.entitlements` carries `com.apple.developer.applesignin =
  ["Default"]`, the app's alone. `testflight.py` requires exactly that in the
  signed app and the App Store profile and forbids it in both extensions.
  Enabling the capability on `bot.avibe.ios` invalidates the App Store
  profile, so this change merges only after the profile is regenerated and the
  signing secret updated; simulator CI builds unsigned and is unaffected.

What only a device proves: the `https` callback on a signed build, Safari's
shared sign-in and the system consent alert, the Apple sheet with Face ID
(first time and repeat), and the real providers on production with
designated accounts after the backend's go.

Coordinator tests inject an in-memory named-store registry. Integration tests
that require real named stores use suite-scoped `UserDefaults`, track every UUID
they create, and remove only that set. One integration case snapshots WebKit's
live registry around rotation and cleanup to prove unrelated identifiers
survive. Popup teardown coverage loads a hermetic page in the production
runtime WebView, creates the child through the real `window.open` /
`WKUIDelegate` path, and observes controller dismissal, WebView release, and
navigation callback shutdown without test-only production hooks. Another case
retains a WebView past the release bound and proves that logout still rotates
the store, deletion is deferred, and a later ownership-ledger sweep completes
cleanup.

## WebKit API inventory

This inventory is organized by the finite WebKit API surface instead of by
individual Web UI call sites. It includes the iOS methods present through the
local iOS 27 SDK; iOS 27-only methods are still documentation-only (CI now
builds with Xcode 27.2; adopting them is separate work).

### `WKNavigationDelegate`

| Method | Handling | Verification |
| --- | --- | --- |
| `decidePolicyFor navigationAction` | Implemented. Download actions use the download admission rule. New contexts continue to `WKUIDelegate`. Subframes follow WebKit except external application schemes. The primary main frame externalizes HTTP(S) destinations outside instance/authentication origins; child main frames use WebKit except for Google, GitHub and Apple authorization and external application schemes. | Pure tests cover primary and child top-level destinations, `about:srcdoc`, blank, blob, data, cross-origin HTTPS, external schemes, and trusted/untrusted download sources. |
| `decidePolicyFor navigationAction:preferences:` | Intentionally not implemented because WebKit calls this overload instead of the implemented action-policy method. `defaultWebpagePreferences` remains the single preference owner. | Simulator build verifies the selected overload. |
| `decidePolicyFor navigationResponse` | Implemented. Attachment and non-displayable responses use the same download admission rule; displayable responses use WebKit. | Simulator XCTest and build cover response conversion to `WKDownload`. |
| `didStartProvisionalNavigation` | Implemented. Cancels stale JavaScript dialogs and starts primary loading state. | Simulator build; exactly-once dialog cleanup is a manual interaction check. |
| `didReceiveServerRedirectForProvisionalNavigation` | Implemented for the primary WebView: counts redirects so a document is live for the device link only when its start and every redirect target, seen by the action policy, are the instance origin or authentication origins (#4510). Final action/response policy and download redirect admission remain authoritative. | Redirected downloads are rechecked by `WKDownloadDelegate`; normal redirects are a manual navigation check. |
| `didFailProvisionalNavigation` | Implemented. Reports non-cancellation primary failures. | Simulator build; failure UI is a manual check. |
| `didCommit` | A commit in any managed WebView releases that WebView's document-requested outer-scroll lock before the new document runs. | Per-WebView outer-scroll state XCTest plus simulator build. |
| `didFinish` | Implemented. Completes primary loading state. | Simulator build. |
| `didFail` | Implemented. Reports non-cancellation committed failures. | Simulator build; failure UI is a manual check. |
| `didReceive challenge` | Implemented with `performDefaultHandling`. The shell adds no certificate, HTTP-auth, or client-certificate override. | Standard HTTPS loads in simulator CI; custom challenge UI is unsupported. |
| `webViewWebContentProcessDidTerminate` | Implemented. The primary view closes children and reloads the configured instance; a child closes itself. | Simulator build; forced termination is a manual simulator/device check. |
| `authenticationChallenge:shouldAllowDeprecatedTLS` | Intentionally not implemented, so deprecated TLS is not admitted by shell policy. | API ledger; no deprecated-TLS fixture is maintained. |
| `navigationAction:didBecome download` | Implemented and attaches the shared download context/delegate. | Simulator build and download policy tests. |
| `navigationResponse:didBecome download` | Implemented and attaches the shared download context/delegate. | Simulator build and download policy tests. |
| `shouldGoTo backForwardListItem` | Uses WebKit default continuation. The ordinary action-policy delegate still rejects a primary `.backForward` target outside the selected instance origin. | Hermetic SPA/auth-history XCTest on iOS 26.4.1 and 27.2; gesture feel remains a device check. |
| `willSubmitForm` (iOS 27) | Uses WebKit default continuation. The iOS 27.2 SDK exposes this method (CI builds with it since the move to Xcode 27.2); it is not implemented, so the default stays. | Implement when the shell needs to see or stop a form submission. |

### `WKUIDelegate`

| Method | Handling | Verification |
| --- | --- | --- |
| `createWebViewWith` | Implemented. Every ordinary new-window target creates a closable child WebView with WebKit's exact configuration, preserving `window.opener` across origins and recursive child creation. Google, GitHub and Apple authorization are intercepted and external application schemes use the system. | Pure new-window tests cover instance, authentication, Vault, external HTTP(S), `about:blank`, Google, GitHub, Apple, and application schemes; simulator evidence covers the host toolbar and same-origin opener round trip. |
| `webViewDidClose` | Implemented and closes the matching child subtree. | Simulator build; `window.close()` is an interactive check. |
| `runJavaScriptAlertPanelWithMessage` | Implemented with an initiating-WebView `UIAlertController` and exactly-once completion. | Simulator build; interaction and removal cleanup are manual checks. |
| `runJavaScriptConfirmPanelWithMessage` | Implemented with OK/Cancel and exactly-once completion. | Simulator build; existing Web UI `confirm()` callers are manual checks. |
| `runJavaScriptTextInputPanelWithPrompt` | Implemented with a text field and exactly-once completion. | Simulator build; interaction is a manual check. |
| `requestMediaCapturePermissionFor` | Implemented. Only microphone access from the configured instance main frame is granted; camera and every other origin/frame are denied. | Origin policy is compiled in simulator CI; microphone persistence is a device check. |
| `requestDeviceOrientationAndMotionPermissionFor` | Uses WebKit/system prompting. The shell adds no broader permission grant. | Manual device check if a Web UI caller is added. |
| `shouldPreviewElement`, `previewingViewControllerForElement`, `commitPreviewingViewController` | Deprecated APIs are intentionally not implemented; current WebKit link-preview behavior is retained. | WebKit default; long-press preview is a manual check. |
| `contextMenuConfigurationForElement`, `contextMenuWillPresentForElement`, `contextMenuForElement:willCommitWithAnimator:`, `contextMenuDidEndForElement` | Use WebKit's default context menu and commit behavior. | Manual long-press check. |
| `showLockdownModeFirstUseMessage` | Uses WebKit's default Lockdown Mode message. | System-owned behavior; no shell test. |
| `willPresentEditMenuWithAnimator`, `willDismissEditMenuWithAnimator` | Use WebKit's default edit menu. This preserves selection, copy, paste, and the Web UI clipboard fallback. | Existing Web UI clipboard tests plus manual copy/paste check. |
| `runOpenPanelWith` | Uses WebKit's Safari-matching iOS file picker. The shell declares localized camera and photo-library-add usage descriptions. | Simulator build validates resources; Files, Camera, and Save Image remain device checks. |
| `requestGeolocationPermissionFor` (iOS 27) | Uses WebKit/system prompting. The iOS 27.2 SDK exposes this method (CI builds with it since the move to Xcode 27.2); it is not implemented, so the default stays. | Implement when a page of an instance needs location and the shell should decide. |
| `insertInputSuggestion` | Uses WebKit's default keyboard insertion behavior. | Manual keyboard suggestion check. |

### `WKDownloadDelegate`

| Method | Handling | Verification |
| --- | --- | --- |
| `decideDestinationUsing` | Implemented. Cleans the suggested filename and writes into a unique temporary directory. | Simulator build; asset-independent destination logic is exercised by download CI. |
| `willPerformHTTPRedirection` | Implemented. Reapplies admission to every redirect; external HTTP(S) moves to Safari and all other rejected targets cancel. | Pure download tests and simulator build. |
| `didReceive challenge` | Implemented with `performDefaultHandling`; Phase 0a adds no download-specific credential UI or credential override. | Simulator build; custom authenticated-download UI is unsupported. |
| `downloadDidFinish` | Implemented. Queues the completed file for the system activity sheet. | Simulator build; sharing is an interactive check. |
| `didFailWithError` | Implemented. Cleans temporary data and suppresses expected cancellation errors. | Simulator build; failure alert is a manual check. |
| `decidePlaceholderPolicy`, `didReceivePlaceholderURL`, `didReceiveFinalURL` | Intentionally not implemented. System Downloads placeholders are disabled because the shell owns a private temporary destination and shares the completed file. | API ledger; the custom destination/cleanup path is compiled in simulator CI. |

### Configuration and preferences

| Property | Shell value and reason | Verification |
| --- | --- | --- |
| `websiteDataStore` | One persistent named store belongs to the current phone account. Runtime primary/child WebViews and the hidden account transport use it in non-overlapping phases; logout/account switch rotates the identifier and deletes the old store. The avibe.bot account deletion page also uses it while open, alongside a covered runtime, as a release barrier: rotation waits for it and defers the old store's removal while it lives. | Coordinator lifecycle XCTest plus real `WKHTTPCookieStore` handoff, chunk rotation/deletion, redirect isolation, and delayed-response tests. |
| `websiteDataStore.proxyConfigurations` | Never written by this shell, which has no direct transport. With one, `DirectRouteOwner` is the only writer: one HTTP CONNECT route per account store to the App's loopback proxy, listing exact instance hosts, written before a runtime's first load and never cleared or switched. | XCTest with and without a stand-in transport on real `WKWebsiteDataStore` objects, counting every setter call, including that no listening socket and no route exist without one. No WebKit load through the route is part of this suite. |
| `userContentController` | The root installs the document-start `avibeNative` script and reply handler. Children receive WebKit's exact configuration through the shared WebView factory, preserving the same controller and `window.opener`; each message still repeats the main-frame and exact-origin check. | XCTest covers instance main-frame discovery and calls, child discovery, subframe absence, external-origin absence, and unknown-method rejection. |
| `applicationNameForUserAgent` | `AvibeiOS/<CFBundleShortVersionString>`, appended by WebKit to its standard user agent. | Configuration XCTest and Debug/Release simulator builds. |
| `allowsInlineMediaPlayback`, `mediaTypesRequiringUserActionForPlayback` | WebKit defaults. Phase 0a adds no media playback policy. | API ledger; playback is a device check. |
| `javaScriptCanOpenWindowsAutomatically` | WebKit default. WebKit decides whether a script may request a new context; accepted requests use the child-WebView rule. | New-window policy tests and simulator build. |
| `allowsBackForwardNavigationGestures` | Disabled for child windows. The primary runtime enables it dynamically only when the immediate back item belongs to the selected instance origin, and disables every right-edge `UIScreenEdgePanGestureRecognizer` on the primary `WKWebView` so only the left-edge Back gesture stays active and right-edge Forward never steals left-swipe interactions on the page. | Hermetic SPA, auth-history, right-edge recognizer, new-document, and web-content-restart XCTest on iOS 27.2; gesture feel remains a device check. |
| `allowsLinkPreview`, `dataDetectorTypes` | WebKit defaults. | API ledger; interactions are manual checks. |
| `isElementFullscreenEnabled` | WebKit default. Fullscreen product work remains deferred. | API ledger; the deferral is recorded below. |
| `isInspectable` | Enabled for managed runtime WebViews only in Debug so device investigations can use Safari Web Inspector. Release keeps the WebKit default. | Factory XCTest plus Debug and Release simulator builds. |
| `upgradeKnownHostsToHTTPS`, `limitsNavigationsToAppBoundDomains` | WebKit defaults. Configured instance input independently requires HTTPS; the shell does not opt into App-Bound Domains. | Simulator build and origin policy tests. |
| `defaultWebpagePreferences.preferredContentMode` | WebKit `.recommended`, which selects the iPhone-appropriate content mode. | API ledger and simulator build. |
| `defaultWebpagePreferences.allowsContentJavaScript` | WebKit `true`; the Workbench requires JavaScript. | The simulator capability probe executes JavaScript. |
| `defaultWebpagePreferences.lockdownModeEnabled` | System/WebKit default. The shell does not weaken Lockdown Mode. | System-owned behavior. |
| `defaultWebpagePreferences.preferredHTTPSNavigationPolicy` | WebKit keep-as-requested default; configured instance input already requires HTTPS and known-host upgrades remain enabled. | Origin parsing tests. |
| `minimumFontSize`, `fraudulentWebsiteWarningEnabled`, `textInteractionEnabled`, `siteSpecificQuirksModeEnabled`, `inactiveSchedulingPolicy` | WebKit defaults. These preserve browser text interaction, compatibility, fraud warnings, and lifecycle scheduling. | API ledger and simulator build. |
| `allowsAirPlayForMediaPlayback`, `allowsPictureInPictureMediaPlayback` | WebKit `true` defaults. | API ledger; media UI is a device check. |
| `suppressesIncrementalRendering`, `ignoresViewportScaleLimits` | WebKit `false` defaults. Pages render incrementally and retain author viewport limits. | API ledger and simulator build. |
| `allowsInlinePredictions`, `supportsAdaptiveImageGlyph`, `writingToolsBehavior` | WebKit defaults. The shell does not add text-system behavior beyond Safari/WebKit. | API ledger; keyboard behavior is a device check. |
| Managed WebView `scrollView.isScrollEnabled`, `bounces`, `contentInsetAdjustmentBehavior`, content offset, and keyboard viewport | WebKit defaults apply independently in every primary or child WebView until its Workbench AppShell requests `viewport.setOuterScrollLocked({locked: true})`. While locked, the shell disables that WebView's outer scrolling and bounce and resets its outer offset on keyboard frame/hide notifications. Unmount, `pagehide`, or that WebView's commit restores the captured defaults; `pageshow` reacquires the lock after a WebKit page-cache restoration. The shell never sets `contentInsetAdjustmentBehavior`, because WKWebView stops deriving it from `viewport-fit` once an app sets it. The bridge script declares `viewport-fit=cover` for a document while it holds the lock, so WebKit uses `.never` for the locked Workbench, whose `env(safe-area-inset-*)` values are the window insets, and `.always` for every document without a cover declaration, such as authentication pages. The primary spans the container top and bottom and a child the safe area; the bottom of each moves to the converted docked keyboard top only while that frame overlaps the safe-area bottom. Geometry and app lifecycle changes recompute from the last frame; a window-bounds change invalidates it before recomputation. The Web UI disables `useIosKeyboardInset` only when `keyboardResizesViewport: 1` is present. | Notification-driven geometry and animation XCTest for both resting edges; key-window XCTest on a Dynamic Island simulator for the primary and child top and resting edges across a docked keyboard, the SwiftUI browser route's top and bottom, a presented child below its navigation bar, a locked Workbench fixture's top and bottom `env()` padding and zero adjusted insets, the automatic insets after unlock and on instance and authentication documents after a commit, and the bundled page's single padding; per-WebView state XCTest; focused Web lifecycle and capability tests; Debug/Release builds. |
| iOS 27 webpage preferences (`securityRestrictionMode`, `alternateRequest`, `overrideReferrer`, `allowsJSHandleCreationInPageWorld`, `globalPrivacyControlEnabled`) | WebKit defaults. No Phase 0a requirement justifies changing requests, referrers, page-world handles, or privacy signals. | Documentation-only until the pinned toolchain exposes the full iOS 27 set. |

## Web platform outcomes

| Capability | Outcome |
| --- | --- |
| New windows and `window.close()` | Supported by `createWebViewWith` and `webViewDidClose`; every ordinary target opens in a child WebView, children recursively use the same delegates, and the toolbar exposes host, Done, and Open in Safari. The Safari action is enabled only for HTTP(S) URLs. |
| JavaScript `alert`, `confirm`, and `prompt` | Supported with native dialogs and exactly-once completion on every exit path, in instance WebViews. avibe.bot pages in the App (`app.openPage`) get none: WebKit's defaults apply (`confirm` is false), and those pages use none. |
| Instance HTTPS, matching `blob:`, and instance-frame `data:` downloads | Supported through the action/response policies and `WKDownloadDelegate`; non-displayable MIME and attachment responses use the same rule. |
| File selection, camera, and photo saving | Uses WebKit's Safari-style picker and the system activity sheet. `NSCameraUsageDescription` and `NSPhotoLibraryAddUsageDescription` are localized. |
| External application schemes | Trusted top-level contexts use `UIApplication.open`; subframes cancel them without leaving the app. |
| Web content process termination | The primary WebView reloads the configured instance; a terminated child closes. |
| `navigator.share` | Available in the Xcode 26.6 simulator secure-context probe: `{"secureContext":true,"navigatorShare":"function"}`. Presentation remains system-owned. |
| Clipboard | Uses WebKit edit/clipboard behavior. The Web UI feature-detects writes, falls back to `execCommand`, and reports blocked reads. No native clipboard bridge is added. |
| Notification and Service Worker | Browser Service Worker and `PushManager` delivery remain unsupported in this shell. Native notification controls use the `push` bridge and the instance's existing authorization, preference, and reconciliation paths. While the App is foregrounded, its notification-center delegate shows only the test notification sent from Settings (the instance's tag `web-push-test`, which the NSE carries into `threadIdentifier`) as a banner, in Notification Center, and with its sound. Every other notification, including an undecrypted fallback, stays silent in front, as iOS does by default: the Inbox and the badge in the App already show it. The delegate never applies a push's badge; the Web UI keeps the live Inbox total through `badge.set`. When the selected instance's Web UI sets the badge to 0, its `session:*` notifications for the current account delivered before that call leave Notification Center; other instances, other accounts, `harness:failure`, the test notification, and undecrypted fallbacks stay. |
| Fullscreen | Deferred. Phase 0a leaves `isElementFullscreenEnabled` at WebKit's default. |
| Installation guidance | `InstallHint` and Show Page "Add to Home Screen" guidance are hidden in the native shell. |
| PWA app launch suppression | Not reused. New-context launches use the shell's recursive child WebViews. |
| PWA loopback guard | Retained for `localhost`, `127.0.0.0/8`, and `::1`; same-origin `_blank` rewriting is disabled so WebKit creates a child context. |
| PWA media download sharing | Not reused. Download anchors reach `WKDownload` and the native activity sheet. |
| PWA remote-auth deferral | Not reused. Automatic login follows the existing WebView authentication-origin flow. |
| Haptics | Hold-to-talk start/release/cancel and accepted typed/attachment sends use bridge haptics. Browser contexts retain `navigator.vibrate` as the hold fallback. |
| Voice permission probe | Hold-to-talk reads `voice.permission()` first in the native shell, then retains the browser Permissions API fallback elsewhere. |
| Account presentation | `accountPresentation: 1` opens the bundled account surface over the runtime, and Account Back returns to the same document. Capability 2 lets the trusted primary AppShell declare its own account action. Current Web UI renders the Account-style initial avatar in `MobileBrandHeader` and uses no native chrome; an older Web UI receives a 56-point WebView-external fallback bar after load, with the account initial and Account/Change Instance actions. |
| Runtime back gesture | The primary WebView enables only the left-edge Back gesture when the immediate back item belongs to the selected instance origin (WebKit's right-edge Forward gesture recognizer is disabled). SPA `pushState` entries participate, including same-URL entries synchronized by the internal trusted-main-frame history signal. Authentication history disables the gesture, and forced cross-origin back-forward navigation is cancelled. |
| Workbench outer-scroll lock | An AppShell in either primary or child requests the `viewport: 1` lock for its own WebView while mounted and releases it on unmount or `pagehide`. Authentication pages, Show Pages, shared pages, previews, errors, and other ordinary documents keep WebKit scrolling by default. |

## Primary and child behavior inventory

The tables below cover primary and child WebViews while they load the configured
instance origin. Authentication and external child documents do not receive the
bridge and do not run these Web UI branches.

### Native behavior

| Area | Primary instance WebView | Child instance WebView | Reason for any difference |
| --- | --- | --- | --- |
| Construction and configuration | Shared `WebViewFactory`; native bridge, message handler, delegates, extent constraints, keyboard layout, and scroll-lock state are installed together. | Same factory using WebKit's supplied configuration, which preserves `window.opener` and the shared user content controller. | None. |
| Extent and keyboard viewport | Spans the container top and bottom, so the page covers the status bar and the Home indicator strip and reserves them through `env()`; a docked keyboard ends it at the keyboard top. | Spans the safe area below its navigation bar, with the same docked-keyboard handling. | A child shows arbitrary origins under native chrome, which do not reserve the safe areas. |
| Status bar | Its reported page scheme sets the status bar text while it is the newest representable controller. | Its report is rejected; the status bar keeps following the primary page under the sheet. | The primary page is what the status bar sits over. |
| Outer-scroll lock | The instance main frame can lock only its own WebView; commit resets only that state. | Same, with independent state. | None. |
| Navigation policy | Instance/authentication stay in the primary; other top-level HTTP(S) destinations open in `SFSafariViewController`. Interactive back is enabled only for an immediate instance-origin item, and cross-origin back-forward traversal is rejected. | Main-frame HTTP(S) navigation stays in the child; the primary interactive gesture remains disabled. | The primary owns selected-instance history admission; a child is already the requested browsing context and keeps its explicit close/back controls. |
| Subframes and external application schemes | WebKit handles ordinary subframes; external application schemes are cancelled. Trusted top-level application schemes use the system. | Same. | None. |
| Dialogs, downloads, microphone, and nested windows | Shared delegates and origin checks. | Same, including recursive child creation. | None. |
| Window chrome and close | A current AppShell renders an Account-style avatar in `MobileBrandHeader`, registers that reachable action, and receives no native bar. An old Web UI receives a 56-point top fallback after the load grace period; it sits outside the WebView and uses the account initial. | Host title, Done, and Open in Safari own the child browsing-context lifecycle; `window.close()` closes its subtree. | The primary fallback preserves account access without covering Web controls; a child needs an explicit close affordance and external-browser escape. |
| Content-process termination | Closes all children and reloads the configured instance URL. | Closes the terminated child subtree. | Reloading a popup after process loss would invent navigation state; the primary has one configured recovery URL. |
| Loading callbacks | Drives the root loading/error state. | Does not change root loading/error state. | Child loading is contained by its own presented window. |

### Web UI decisions

| Web decision | Signal | Primary instance WebView | Child instance WebView |
| --- | --- | --- | --- |
| `useIosKeyboardInset` | `keyboardResizesViewport: 1` | Browser correction disabled; UIKit owns viewport resizing. | Same. An older shell without the capability keeps the correction in both. |
| Workbench outer-scroll lock | `viewport: 1` | Mounted AppShell locks its own WebView. | Same. |
| Installation prompts | `isNativeShell()` | `InstallHint` and Show Page Add to Home Screen are hidden. | Same. |
| Web Push surfaces | `push: 1` | Browser `PushManager` is omitted; notification controls use the native push bridge and the existing Web-owned subscription/reconciliation flow. | Same. |
| Haptics | `haptics: 1` | Native haptics for hold-to-talk and accepted sends. | Same. |
| Voice permission probe | `voice: 1` | Reads native permission state before browser fallback. | Same. |
| Account presentation | `accountPresentation: 1/2` | Capability 1 opens the bundled account surface over the runtime. Capability 2 renders and registers the current AppShell header avatar, suppressing the native fallback; older Web UI gets the delayed fallback bar. | Capability 1 remains available, but capability-2 registration is rejected because child content cannot control primary chrome. |
| `appLaunch` new-context suppression | `isNativeShell()` | iOS standalone suppression is disabled; `window.open` reaches native child creation. | Same for nested windows. |
| `PwaLoopbackLinkGuard` | `isNativeShell()` | Loopback blocking remains; same-origin `_blank` rewriting is disabled. | Same. |
| `downloadMedia` | `isNativeShell()` | PWA Web Share interception is disabled; admitted anchors reach `WKDownload`. | Same. |
| `remoteAuth` | `isNativeShell()` | Automatic login is not deferred for a PWA user gesture. | Same. |
| `ShowPageShareControl` | `isNativeShell()` | System Web Share remains feature-detected; Add to Home Screen is hidden. | Same. |
| PWA route-memory restoration in `App.tsx` | `isNativeShell()` | The iOS standalone-only restoration path is disabled. | Same. |

## Verification

| Environment | Coverage |
| --- | --- |
| CI: Xcode 27.2 (GitHub's `xcode-27` image), pinned iOS 27.2 / iPhone 18 Pro simulator (the image has no iPhone 17 Pro on 27.2) | Authoritative `ios-shell` build and serialized full XCTest, including cold WebKit transport startup, redirect isolation, cookie behavior, bundled-page interaction, and notification-driven keyboard viewport invariants. |
| Local: Xcode 27.2, iOS 26.4.1 simulator | Focused Debug XCTest for notification-driven viewport geometry and bundled onboarding, plus real-WebKit Home quick-task, conversation composer, background/foreground, and bundled OTP explicit-dismissal checks. Each path returned to its safe-area baseline. Interactive pull-down dismissal remains an owner device retest. |
| Local: Xcode 27.2, iOS 27.2 simulator | Focused Home quick-task check with the software keyboard; explicit dismissal returned the tab bar to its safe-area baseline. |

The initial hidden-WebView readiness bound is 30 seconds so a cold WebContent
process on the CI runtime can start without leaving account operations
unbounded. Request and best-effort logout deadlines remain independently
bounded.

Under XCTest the App is only the unit tests' host (`LaunchServices`): it
builds a model that starts nothing (no avibe.bot, keychain, notification,
direct-path or lifecycle work), and no Health sync or App Lock. Every
fixture shares the host's main thread, so live work there once held every
fixture's WebView. From the first App fixture on, a test-only watchdog
prints each main-thread hold over one second with the test it fell in, and keeps printing while it lasts
(`[main-thread watchdog]` in the run log).

The App calls the notification center only on one serial queue off the main
thread (`NotificationCenterQueue`), in call order; the delegate and the
authorization prompt are the exceptions. Some of its calls wait for the
system's notification service, and one such call on the main thread held
the CI simulator's App for 120 s.

Runtime teardown has one ownership rule: once an account, instance, or logout
transition invalidates a runtime controller, no callback may recreate or use
its primary or child WebView. Delegate, bridge, KVO, observer, delayed-work,
download, and popup paths use retained-only references and become no-ops or
cancel their completion after invalidation. The AppModel transition regression
drives this rule through an instance switch made from the account page that a
real `app.showAccount` bridge call opened, before delivering
late WebKit callbacks. Active downloads are cancelled and their temporary
destinations are removed before runtime state is released. Behavioral WebKit
tests drive late navigation, UI-delegate, bridge, observer, delayed-work, and
download activity after the runtime is invalidated.

- Native XCTest covers bridge policy, Account over the runtime (Back keeps the
  same controller and document; a switch or sign-out releases it), the hidden
  transport starting only after that release, account
  action registration and fallback timing, selected-instance SPA history,
  authentication-history rejection, transport lifecycle, stage-accurate
  failure mapping, bounded hanging
  readiness/GET/DELETE, cold selection ownership, bundled
  full-bleed/keyboard constraints, named-store failure/relaunch/orphan cleanup,
  release of runtime primary and child WebViews before removal, the exact
  code-only OTP `redirect_to`, and real WebKit cookie behavior against a
  hermetic local server. Second-factor coverage
  reads the `403` gate after the email code and on a session read, posts codes
  and a passkey assertion with the trusted Origin, maps throttling and
  rejection, stores the re-issued cookie, keeps the store and selection until
  the factor passes, and drives the bundled page through the bridge.
- Web UI: focused Vitest coverage for the bundled OTP/picker/account flow,
  every two-step verification state,
  provider rate-limit cooldown across send/resend/verify, send-only success
  cooldown, bridge adapter, haptics, Workbench outer-scroll lifecycle, keyboard
  ownership, hidden Web Push/installation surfaces, and all five PWA decisions;
  production Workbench and bundled-mobile TypeScript/Vite builds.
- Simulator screenshots and the machine-readable fixture report are stored
  outside the repository and linked from the PR description. XCUITest evidence
  covers scrolling to and selecting the final instance plus OTP button access
  with the keyboard on a compact viewport; light and dark screenshots verify
  full-bleed safe-area backgrounds.
- The owner manually verified production Supabase email OTP, a real account
  session, and online/offline instance discovery on the iOS 27.2 simulator.
  First-instance consent, hosted refresh competition, and physical-device
  keyboard/autofill remain unverified.

## Local build

Generate the bundled React application before opening or building the Xcode
project:

```sh
cd ui
npm run build:mobile
cd ..
python3 ios/scripts/prepare_iroh_app.py stage --staging ios/Avibe/IrohLib
python3 ios/scripts/app_licenses.py generate --bundle ios/Avibe/Resources/MobileApp --support-zip ios/Avibe/IrohLib/IrohLib-support.zip
```

The generated `ios/Avibe/IrohLib` directory is ignored build input. The
consumer script accepts only the `published` pin in
`packaging/iroh-apple/release.json`, verifies the binary, generated wrapper,
support archive, feature graphs and provenance as one release, and stages the
iOS-only `Iroh.xcframework` plus the unmodified `IrohLib.swift` wrapper. The
Xcode project compiles that wrapper in its own `IrohLib` Swift module over the
`Iroh` C module; it links the module into the App and tests, never the
notification service. The linked App is still dormant: no endpoint,
transport registration, listener, route write or direct capability is created.
Xcode rejects missing or stale staging and scans the final App code images for the
private Apple datapath symbols.

The generated `ios/Avibe/Resources/MobileApp` directory is ignored build
output. Xcode verifies that `mobile.html`, the asset directory and
`licenses.json` exist and fails with the commands above when they do not; Xcode
never invokes Node or npm. The CI verifier additionally checks every asset
referenced by the entry and that `licenses.json` was generated for the current
iroh release pin.

`licenses.json` feeds Account → About → Open-source licenses, for everything
third-party the App ships. `build:mobile` writes `licenses-web.json` from the
modules and inlined stylesheets the bundle actually contains
(`ui/scripts/bundleNotices.mjs`): each maps to its installed package, whose
license and notice files are kept verbatim, and a bundled package without one
fails the build. The native notices come only from the published
`IrohLib-support.zip` that `packaging/iroh-apple/release.json` pins: the
generator checks the asset's URL, size and SHA-256 against the pin, the pin's
policy and collector hashes against this checkout, and every notice, MPL-2.0
source offer, binding statement and Rust distribution text in the archive,
which it reads in memory and never extracts. A pending pin is rejected rather
than consumed; the current published pin supplies the native notices. Texts
are grouped only when identical. Source links open in Safari through the
external URL allowlist, which admits exactly the source URLs in the bundled
data.

Then open `ios/Avibe.xcodeproj` in Xcode, select an iPhone simulator, and run
the shared `Avibe` scheme. The command-line build does not need an Apple
account or signing identity:

```sh
xcodebuild \
  -project ios/Avibe.xcodeproj \
  -scheme Avibe \
  -configuration Debug \
  -sdk iphonesimulator \
  -destination 'generic/platform=iOS Simulator' \
  CODE_SIGNING_ALLOWED=NO \
  build
```

To run XCTest, use any installed iPhone simulator:

```sh
xcodebuild \
  -project ios/Avibe.xcodeproj \
  -scheme Avibe \
  -destination 'platform=iOS Simulator,name=<installed iPhone>,OS=latest' \
  CODE_SIGNING_ALLOWED=NO \
  test
```

Tests and development builds must use disposable instance URLs, `loadHTMLString`
fixtures, or local fixture servers. Do not point automated tests at a real
Avibe instance.

## CI

PR, `merge_group`, `master` push, and scheduled nightly CI no longer invoke the
iOS simulator (the Linux floor still builds and verifies the bundled mobile UI).
iOS XCTest runs live in two physically separated manual 4-shard workflows
(`workflow_dispatch` only from `master` with an explicit 40-hex `source_sha`):

- `.github/workflows/ios-gate.yml` (`name: ios-gate`, `run-name: ios-gate rc <source_sha>`):
  RC-only trusted candidate proof (currently 340 exact IDs: 8 `MAIN_PATH` + 332
  `BOUNDARY_CONFIRMED` from `ios/ci/rc-candidate-set.tsv`, pinned by
  `rc_set_sha256`, with all 19 dormant methods — 18 `shipsV1` + 1 `shipsLockScreenProgress` — now in the set, guarded by `ios/ci/dormant-feature-rc.tsv`
  for `DeviceChannelRelease.shipsV1` and `TurnActivityCoordinator.shipsLockScreenProgress`)
  run across 4 shards on pinned Xcode 27.2 / iOS 27.2 / iPhone 18 Pro (`xcode-27`),
  adjudicated on Linux (`ios-gate-verdict`).
- `.github/workflows/ios-optional-pr.yml` (`name: ios-optional-pr`):
  manual iOS-lead PR head check; never required and never queried or accepted
  as RC proof.

Two more dispatch-only workflows (from `master`, exact master-ancestor
`source_sha`, environment `ios-real-pairing`) build the real App with
`DeviceChannelRelease.shipsV1` on and drive it against a real instance with a
seeded Health day, using `ios/AvibeRealGateUITests`:
`.github/workflows/ios-real-instance-gate.yml` (the alarm and Health gate) and
`.github/workflows/ios-health-recording.yml`, which records the Apple Health
flow for the App Review notes. Each phase selects its own test class
(`HealthRecordingSetupUITests` for phase A, `HealthRecordedFlowUITests` for
phase B) and fails closed if the expected test does not run and pass (zero-test
runs never pass). Its phase A signs in unrecorded and uploads
nothing; phase B, recorded with `simctl io recordVideo` on a private
simulator and run without credentials, asks the Main Bot to connect Health,
allows both sheets, asks about sleep and steps, and clears the Health data in
Settings > Devices. Settings > Devices shows the account's address: the test
records where an "@" is on screen, the run fails unless it saw the address on
the Devices page and in the device dialog, and `ios/scripts/mask_recording.swift`
blacks those areas out, cuts the video to the first and last samples, and
reads every mask back. `ios/scripts/ocr_check.swift` then reads the masked
video with text recognition every 0.25 s and fails on any "@" or a match with
salted hashes of the address, its local part (also with only its letters and
digits) and its domain, which phase A writes to a mode-600 file that is never
uploaded. A domain that is the product's own (`avibe.bot` and its subdomains,
which every instance host shares) is not hashed: the masks alone cover it, and
the OCR summary says `domain checked: False`. A local part with fewer than 4
letters and digits gets no normalized hash, and the summary says
`local normalized checked: False`. Dispatch it first with `upload`
off (the default): that run proves the pipeline and uploads nothing. If the
OCR reports a hit while the positive control passed, first check whether it
read the page's own `avibe.bot` text.
With `upload` on, only the masked 30–300 s mp4 and its timings are uploaded,
for 1 day; phase B's log is never printed or uploaded. The instance must run
3.2.12rc or later with the device channel on, be owned by the CI account,
have Health not yet connected, and have a Main Bot with a working model.

`.github/workflows/ios-real-instance-gate.yml` takes an optional `legs` input
(`all`, default, or `through_open_instance`, forwarded as
`TEST_RUNNER_GATE_LEGS` / `GATE_LEGS`). Use `legs=through_open_instance` when
testing a build without the device channel against a device-channel instance
(whose 426 update response prevents the alarm confirmation and Health consent
sheets from appearing): the test runs stages 01–03 only (Health seed, password
sign-in, and opening the target instance), skips the 04–05 foreground loop, and
requires a `source_sha` whose `RealInstanceGateUITests` reads `GATE_LEGS`. A
`through_open_instance` run is never reported as a full gate pass; the workflow
prints the closed-alphabet verdict
`[gate] verdict=stages_01_03_passed legs=through_open_instance` and notes
`device-channel legs not exercised` in the log, step summary, and timing summary.

`.github/workflows/ios-first-open-rounds.yml` (same dispatch rules and
environment; inputs `source_sha`, `instance_url`, `rounds` per arm 1–10, default
8) is the proof of the one-store sign-in: after a fresh password sign-in, does
the first open of the instance land on the instance or on avibe.bot's sign-in?
Each round reinstalls the Debug App, resets the simulator keychain, signs in and
opens the instance (`FirstOpenRoundUITests`), tapping the row as soon as it is
seen online. The arms alternate: `probes_off` (no argument) and `probes_on`
(the DEBUG-only `-AvibeCookieProbes 1`, off by default: the App's `Cookie
probe:` lines say at the sign-in, the tap and before the first load whether the
store held the `avibe_session` and Supabase auth cookies, by name and domain,
and how many control-plane cookies it had). Every build writes the sign-in
guard's line, `Sign-in guard: verified=<bool> repeated=<bool> ms=<n>`: before a
sign-in is published, the account's current store must hold the session and the
transport must be bound to that store (`MobileSessionCoordinator`). The rounds
step samples how many WebKit `*.binarycookies` files the App's `Library/WebKit`
holds and the newest one's modification time every 0.5 s, and at the end how
many other cookie files `Library` holds (Foundation's own among them). When the first open lands on
avibe.bot's sign-in, the round does what a person does, once: Cancel on the
banner (or Switch Instance), then the same row again, and records each step.
When the first open lands on neither screen (`landed=other`), the round names
what the App shows with one closed token, `other_view` (the first true of a fixed
list in a fixed order, from existence queries on the App's own identifiers and the
gate's screen class: `system-alert`, `not-foreground`, `health-consent`,
`listener-failure`, `open-timeout`, `open-notice`, `loading`, `web-error`,
`consent`, `instance-list`, `signin-page`, `onboarding-welcome`, `workbench`,
`web-blank`, `no-webview`, or `none` when nothing in it was true) and how many were
true, `other_view_count` (0–9). If the test fails or does not produce a landing,
`noresult_view` and `noresult_view_count` reuse those same queries before App
termination, or say `unknown` and `0` if no complete observation is available
(including a failure after the landing line). An outer nine-minute timeout
stops a wedged test invocation so the workflow can record the round and clean up.
`noresult_app_log` counts only fixed first-open notices and runtime stage
signposts (0–9 each); `noresult_app_log_lines` counts stamped App-subsystem
entries in the round window (0–99). Both are `unknown` if the log is
unavailable. A successful landing has `none` for all four fields; per-arm
summaries count no-result rounds by stage and by view. The timeout notice is
observed as a view; it has no separate App log marker.
The repository and runner logs are public. The rounds do not take screenshots
or attachments, print label text or raw App log lines, or upload anything.
Only `ios/scripts/first_open_rounds.py` prints about the rounds, in a closed
alphabet: where each open landed, what the App showed after an `other`, and the second open's steps, the first load's
path, the late-route and awaiting-the-user lines, the guard's line, the probes,
WebKit Networking's process ids (a restart) and three line counts, WebKit's
cookie files' modification time and count at the list, the tap and the landing,
and the WebKit and other cookie file counts at the end, new
WebKit Networking crash reports with integer time offsets, and summaries per arm
(the guard's median and worst milliseconds, its repeats, and `met`: at most one
sign-in landing in eight rounds; `networking_crash` is the rounds with a
modern-named Networking crash report, as each round's `networking_crash_new`
says, and `legacy_crash` the rounds with only a report of another name), and
which process a round's new crash reports belong to: `crash_kinds` uses closed
process prefixes (`avibe-app`, `webkit-networking`, `webkit-webcontent`,
`webkit-gpu`, `xctest-runner`, `simulator-system`), plus
`webkit-networking-legacy-name` for a name containing `WebKit.Networking` without
the modern prefix, and `other` for the rest. Crash-list entries are NUL-delimited
so even a filename with a line break stays one entry. Only closed kinds and
counts leave the runner;
no name, path, process ID or report content is printed. The job also builds the
Release App unsigned and fails if it contains any DEBUG-only hook or the probes'
log text, and if any tracked file still carries the retired cookie experiment.
Rounds take about 2–3.5 minutes each, two per `rounds`, plus about 10–25 minutes
of builds.

`.github/workflows/ios-send-probe.yml` uses the same dispatch and account guards.
It checks the pinned iOS 27.2 simulator inventory and resets the existing iPhone 17e,
iPhone 18 Pro Max, and iPad (A16) slots in that order; all three are required. The first
is the smallest preinstalled phone (390 × 844 points). The App supports iOS 17.4, so
physical iPhone SE (2nd/3rd generation, 375 × 667 points) is smaller. The App stays
`UIDeviceFamily = [1]`, so the iPad attempt is in iPhone compatibility mode. The
report includes the App window size in portrait points; it is SE-size layout evidence
only if the iPad App window measures 375 × 667.
It signs in and opens the demo instance, then navigates to the Main Bot's
conversation rather than sending from Home. A pass requires that the software
keyboard is up, a normal Send tap works, and an empty editor and that attempt's
matching user-side bubble are observed after leaving and reopening the Main Bot route without
restarting the App. The test never dismisses the
keyboard to recover. A safe coordinate tap is diagnostic only and still fails.
The public report contains one closed line per device and `all_reachable`; a
blocked stage, absent simulator, or unsuccessful measurement makes the job red.
No raw log or result bundle is published. The workflow does not test physical
devices, hardware keyboards, or the App Store archive.

Non-RC reviewed iOS methods remain accounted for in `ios/ci/reviewed-tests.tsv`,
`ios/ci/rc-candidate-set.tsv`, and `ios/ci/test-owners.tsv` — they are not
auto-run, deleted, or faked as passing.

Debug and Release use the same generated `MobileApp` folder resource; the
bundled-page XCTest resolves `MobileApp` from the built application bundle and
executes its React entry through `avibe-app://bundle`.

**Going back to Xcode 26.6.** GitHub lists the `xcode-27` image as a public
preview. If it breaks or is withdrawn, revert the squash commit of
avibe-bot/avibe#4128 (one commit) or change only these lines: in `ios-gate.yml`
and `ios-testflight.yml`, `runs-on: macos-26`,
`DEVELOPER_DIR=/Applications/Xcode_26.6.app/Contents/Developer`, the
`Xcode 26.6` version check (dropping the 27.2 SDK check); in `ios-gate.yml`,
the simulator `SimRuntime.iOS-26-5` / `iPhone 17 Pro`; and the matching
expectations in `tests/test_ci_pipeline.py`. Everything else from that PR works on
Xcode 26.6 as it is: the sheet fixture's scene life cycle (the comparison's 26.6
build uses it), the deferred removal of fixture stores (it acts only on WebKit's
"in use (by network process)" refusal), the cold-first-tap expected failure
(only on an iOS 27 simulator) and the dispatch-only `ios-sdk-comparison`.

### App Review rehearsal submission verdict

`ios-review-rehearsal` keeps `overall=` and the job status unchanged:
`passed_with_issue` still makes `overall=failed`. Use the separate
`[rehearsal] verdict=` line to decide whether the run counts for submission.

- All nine reviewer steps must have positive evidence: `signin_password`,
  `list_instance`, `open_instance`, `open_conversation`, `send_message`,
  `agent_reply`, `account_and_data`, `privacy_policy`, and `delete_account_entry`.
  They must be `passed`, except that `open_instance` may be `passed_with_issue`
  only with `issue_raw_value=102`, `issue_callsite=page_classify`, first issue
  in `open_instance` / `landing_probe`, `row_tap_returned=true`,
  `post_tap_nav=left_list`, and `landing=workbench`.
- The public password scan must be verified as `false`, cleanup must be `ok`,
  and password preflight must be `clean`. iPad must also have a valid observed
  portrait window; `0 × 0` means unobserved. A live run needs a private XCTest
  completion receipt that accounts for exactly zero strict issues, or exactly one
  for the raw 102 exception. A timeout or an otherwise unexplained XCTest
  failure cannot count. Any other issue, withheld UI record,
  or failed, skipped, missing, or unknown reviewer evidence fails the verdict.
  `voice_transcribe` and `voice_consent` are not reviewer steps; diagnostic-only
  values such as issue severity and `agent_bubble` do not decide the verdict.
- `verdict=counts limit=none` means all required evidence passed without an
  issue or fallback limit. The closed `limit=` values are:
  - `issue_102_landing_probe`: all required evidence is positive with only the
    declared raw-102 limit: 「观察到未分类的 XCTest issue（raw 102）；这些回合里重新观察到稳定的 Workbench 并继续」.
  - `send_by_coordinate`: a declared test-tool limit on the home-composer Send
    step — XCUITest reported the unique, visible, enabled, unobstructed Send
    button (`exists=true`, `enabled=true`, `in_window=true`,
    `covered_by_keyboard=false`, `covered_by_tabbar=false`,
    `covered_by_cards=false`, all `known`) as non-hittable, so the driver tapped
    the button center once by coordinate (`send_by=coordinate`, with no retry,
    scroll, or keyboard dismissal), and the subsequent steps (emptied composer /
    user bubble and `agent_reply`) proved delivery independently. This is an
    internal test-tool limit only and is **not** written into the App Store
    Review Notes for Apple.
  - `issue_102_landing_probe+send_by_coordinate`: both declared limits occurred
    in the same run while all nine reviewer steps produced positive evidence.
  Otherwise the report uses `verdict=fails reason=` with a closed reason:
  `publication_unverified`, `cleanup`, `preflight_not_clean`,
  `ui_records_withheld`, `reviewer_step_unproven`, `unallowed_issue`,
  `window_unobserved`, or `xctest_unproven`.

On a failed rehearsal (including a missing `xctest_lifecycle` result), the
public log shows a bounded `[crash-report]` summary of the newest in-job
`.ips` for each of the App, UI test runner, `xctest` and `testmanagerd`.
Unrecognized field values are withheld as `-`; `none` means no matching report
was found, not that no crash occurred. If observed, the same diagnostic records
whether the simulator was still booted before cleanup and the `xcodebuild`
exit status (`wait_signal` is Bash's `128+N` inference, not proof of a signal).
This does not read or publish private test evidence, upload anything, or change
the verdict.

On Account failure, `account_unknowns=` lists one provenance token for each
preceding Account diagnostic field, in order through `first_unmet`. `known`
means the field has a value. An `unknown` field distinguishes `budget_exhausted`
(the shared five-second budget), `late_issue` (a strict issue outside the
isolated query), `query_error` (an invalidated read), or `not_attempted`.
These post-failure reads do not change the reviewer actions or rescue a failed step.

The optional failure artifact remains at most two fixed-name PNGs per run
(mutually exclusive: `previous_step.png` + `account_step_failed.png` on
`account_and_data` failure, or `send_before_tap.png` + `send_after_tap.png` on
`send_message` failure), at most 8 MiB per image and 16 MiB of PNG payload per
pair, retained for three days, and uploaded only after password scan and cleanup.
Each capture still requires a readable zero secure-field count; the subsequent
text scan does not inspect pixels. `shot_bytes_class=` reports only a size
bucket: the larger image for a published pair, the rejected shot for a PNG
failure, or `unknown` when no usable size was observed. A missing capture,
empty payload, bad signature and oversized payload have distinct reasons;
failed staging or upload is `publication_unverified`, not a capture diagnosis.

## TestFlight

PR builds never sign or upload. `.github/workflows/ios-testflight.yml` is the
only signing path, started by hand and only from `master`, with the exact
commit to build:

```sh
gh workflow run ios-testflight.yml --ref master -f source_sha=<full 40-character master SHA>
```

(or Actions → ios-testflight → Run workflow, with `source_sha`). Its `source`
job proves that commit before anything signs or uploads, and the build stops
if it can't: the SHA must be full-length and on `master`, its own non-iOS full
master backstop (`lint.yml` `master-full-backstop`, `push` or
`workflow_dispatch`, latest attempt succeeded; a cancelled or unfinished run
never counts) must be green, **and** its trusted iOS RC candidate proof
(`.github/workflows/ios-gate.yml` on `master`, `run-name: ios-gate rc <source_sha>`,
exact `source_sha` and `workflow_sha` both proven on `master`,
exact-attempt `gate-build`, `gate-shard (0..3)`, `ios-gate-verdict`,
`ios-gate-rc-proof-<attempt>`, and independently recomputed `rc_set_sha256`,
verified by shared `scripts/ios_candidate_proof.py`;
pre-cutover commits without `ios-gate.yml` must prove legacy `ios-shell / simulator`)
must have succeeded. `.github/workflows/ios-optional-pr.yml` runs never qualify. It prints
the runs, attempts, `rc_set_sha256`, and any earlier non-green RC runs on record (`scripts/testflight_source_gate.py`). A merge to `master` after the dispatch
changes nothing: the build checks out the proven commit and confirms it. Then,
in one job, it:

1. runs `npm ci`, `npm run build:mobile`, the license notice generation, and
   the bundle verification;
2. imports the Apple Distribution identity into a temporary keychain and
   installs the App Store profile (`ios/scripts/testflight.py prepare`), after
   checking that the profile is a current App Store profile for
   `68B2SQ6YK3.bot.avibe.ios`, grants Associated Domains, and was issued for
   that certificate;
3. archives the Release configuration with manual signing, using
   `<run number>.<attempt>` as `CFBundleVersion`;
4. checks the archived app's bundle, build number, encryption declaration, and
   distribution entitlements, that the Notification Service extension carries
   the app's version, and that both bundles carry a privacy manifest
   (`verify-archive`);
5. exports and uploads with the App Store Connect API key;
6. waits for App Store Connect to process the build and adds it to the internal
   group `Avibe Internal` (`distribute`); internal testing needs no App Review;
7. always removes the keychain, profile, and key (`cleanup`).

`MARKETING_VERSION` is the App Store version (1.0) for the app and its
extension; App Store Connect files each TestFlight build under it.

The app and the Notification Service extension each carry a
`PrivacyInfo.xcprivacy`. Both declare their `UserDefaults` use (the bundle's
own defaults, `CA92.1`, and the shared App Group, `1C8F.1`) and no tracking;
the app also declares system boot time (`35F9.1`), which the direct
transport's deadlines read through `ProcessInfo.systemUptime`.
The app also declares the data it collects, matching its App Privacy answers
(updated 2026-12-30): the account's email address and user ID, the device's
push token, which the avibe.bot relay stores (Device ID), hold-to-talk
recordings, which avibe.bot relays to the speech service (Audio Data),
HealthKit health and fitness records the user connects and syncs to their
instance (Health, Fitness), messages and mail content exchanged through the
instance (Emails or Text Messages), other user-provided content such as
attachments and Show Page inputs (Other User Content), and the voice usage
records avibe.bot keeps (Other Usage Data). Each is linked to the user, for
App Functionality only, and not used for tracking. The extension decrypts and
shows notifications on the device and collects nothing. `verify-archive` checks
that each manifest exists and declares no tracking; it does not compare the
collected types with App Store Connect, so change both together.

`Info.plist` declares `ITSAppUsesNonExemptEncryption = false`: the app uses
only the system's HTTPS and passkey cryptography, so builds need no export
compliance answer before testers can install them.

Repository secrets, set once by the Apple Account Holder:

| Secret | Content |
| --- | --- |
| `IOS_APPLE_TEAM_ID` | `68B2SQ6YK3` |
| `IOS_DISTRIBUTION_P12_BASE64`, `IOS_DISTRIBUTION_P12_PASSWORD` | the Apple Distribution certificate and key |
| `IOS_APP_STORE_PROFILE_BASE64` | the "Avibe iOS App Store" profile |
| `IOS_APP_STORE_CONNECT_KEY_ID`, `IOS_APP_STORE_CONNECT_ISSUER_ID`, `IOS_APP_STORE_CONNECT_PRIVATE_KEY` | a dedicated App Store Connect API key |

Changing a capability on the App ID invalidates the profile. Regenerate it in
the Apple Developer account and replace `IOS_APP_STORE_PROFILE_BASE64`; the
workflow refuses an expired profile, or one without Associated Domains, before
it builds. The profile was last regenerated on 2026-11-07, after Associated
Domains was enabled.

## Apple Health

The instance conversation and encrypted health-request notifications are the
entry points. The configured instance main frame can call
`health.connect({requestId, pairingCode, supportedMetrics, requestedMetrics, expansion})`;
native consent names the destination,
read-only data groups, automatic synchronization, Agent/model access, and how to
stop. Its response contains only `state`. Every other `health.*` bridge method
is unsupported, including on Show pages. Health data never returns through the
WebView bridge or notification service extension.

After Allow and Continue, native setup has a 90-second deadline, including the
consent sheet's dismissal, HealthKit authorization, replacement cleanup, the
device handshake and failure rollback. Expiry retires that attempt's authority
before returning failure; unfinished cleanup remains pending. A late callback
can revoke its own provisional device but cannot pair or commit a new connection.
The conversation can explicitly retry a settled failure while fresh request
metadata still permits authorization. Older shells that never settle retain
their execution slot and show a reopen-App recovery message after 100 seconds.
An unreturned native operation is never unlocked by a JavaScript timeout.

The first query after a new connection may offer dismissible settings help when
all seven recent local-calendar step rows are successfully empty. A real sample,
including zero, any query failure, a missing day, or unavailable protected data
suppresses the offer. It does not diagnose permission denial or change connection
or sync results. The same connection does not repeat the offer after dismissal
or restoration. The help names the manual path through Settings, Privacy &
Security, Health, and Avibe. It offers no settings shortcut: the public
App-settings URL did not expose a Health entry in the simulator inspection.

The main app reads steps, activity, workouts, sleep, heart rate, resting heart
rate and heart rate variability (SDNN). It uploads only the instance-supported
metrics the user has confirmed; missing capability metadata means the original
four types. New connections backfill 30 days
and refresh the most recent eight calendar days on foreground activation and
HealthKit observer delivery. Sleep uses the local 18:00 boundary and interval
unions. Empty results do not identify denied HealthKit read permission. Device
credentials and the random installation identifier use private, nonsynchronizing
ThisDeviceOnly Keychain items. Logout deletes the credential, stops observation,
cancels uploads and removes local sync state; the non-authenticating installation
identifier remains for repeat-pairing identification.

Connect requests always cover all supported types not yet confirmed (all types
for a first connection); agents select individual metrics only when reading.
Adding metrics to an existing connection requires an explicit connect request,
`health:2`, native confirmation of the added types, and HealthKit authorization.
The approved intent is persisted before the shared convergence owner sends its
manifest. A network failure or native reply timeout retains the committed device,
upload sequence, outbox, and instance history; existing foreground retry or a
later system wake/resume reconciles the intent. App launch never prompts for
permission. Only newly confirmed types receive a 30-day backfill. Expansion preserves the
existing pairing; the instance keeps the owner's history across pairings either way.

The protected, backup-excluded outbox uses monotonic persisted sequence numbers
and one background URLSession upload at a time. Payload and execution dependencies
commit together. An upload acknowledgement removes the outbox reference and
releases its value-free request result in one state write. A reclaimed request
uses its recorded result with the new lease token rather than querying again;
an interrupted query without a durable payload is resumed. Redirects and cookies
are disabled for device requests. Revocation or loss of instance eligibility
clears the connection; invalid payloads and unsupported contracts suspend sync
until a new explicit connection. Retry-After applies to device requests.
When avibe.bot answers with the account's instance list, and before each
device request (restoration and HealthKit delivery included), the list it last
confirmed in this process must still list the paired instance at its origin.
If it does not (the instance was renamed, or removed while no connection was
loaded), the connection ends locally and nothing more is sent to that origin,
not even a revoke; a later connect starts over. A removal seen in a nonempty
list while the connection is loaded revokes it, as before. A confirmed empty
list (the account has no instance left) ends it locally like a rename, with no
revoke: a deleted instance's name can later belong to another account. A list
avibe.bot has not confirmed in this process changes nothing.

Both HealthKit entitlements and the localized read-purpose description belong
only to the main app. The archive checker requires boolean grants and rejects
HealthKit entitlements on extensions and any Health write-purpose description.
For this Health sync feature, the main app's privacy manifest declares Health data
as linked, not used for tracking, and for app functionality, and the archive
checker requires exactly that declaration.
Changing Apple App ID capabilities or provisioning profiles, signing an archive,
physical-device validation and TestFlight distribution require separate owner
approval. Unsigned simulator builds and synthetic-data tests do not establish
physical-device authorization, locked-device access, or background wake latency.

## App Lock

Settings › General › App Lock (Off by default, Immediately, After 1 minute, After
5 minutes) is kept in this App's `UserDefaults` and owned by `AppLockController`
(`AppLock.swift`); behavior and the shared contract: `docs/plans/app-lock.md`.

- The lock is `AppLockWindow`, a second window of the scene above `.alert` that
  never becomes key. It covers the WebView, the account pages, sheets, and alerts
  the App presents; those keep presenting on the main window and show after unlock.
- Going inactive covers the App Switcher snapshot with the logo. Time away starts at
  `didEnterBackground` on a clock that counts sleep; a return at or past the
  threshold, or a cold start, is locked. The App asks for Face ID once each time it
  arrives in front, except while an Action Button take is recording; after a cancel
  the button waits. Its own verification sheets never re-lock or cover.
- Routing, notification taps, App Shortcuts, Health sync, reminders, push, and voice
  capture are not gated: they run under the lock, and the target page is ready when
  it lifts.
- No passcode means the lock does not engage; the stored choice applies again once
  one is set. `NSFaceIDUsageDescription` says only "Use Face ID to unlock Avibe."
- The lock screen's words are the `appLock.lock.*` keys shared with the Web bundles
  (`ui/src/i18n/appLockCopy.test.ts` keeps `Localizable.xcstrings` equal); its
  visual spec is `ui/design: app-lock/lock/*`.
- Tests: `AppLockTests.swift` (machine, capability decoding, controller with a
  stand-in authenticator, and the real lock window in the test host). A physical
  Face ID device, passcode fallback, and Touch ID iPhone remain device checks.

## Sharing a Show from the iPhone App

**Add to Home Screen** opens the current Show in an in-app Safari view. On that
page, tap Share, choose Add to Home Screen (scroll the actions if needed), then
tap Add. Safari may ask you to sign in separately; Avibe does not copy its login
into Safari. Owners open `/show/<session-id>/`; recipients keep the authorized
`/p/<share-id>/` link. This creates no public access and changes no sharing
permission. Without an available HTTPS address, the panel keeps the remote-access
guidance. Older shells retain Open in browser and Copy link. The bridge contract
and validation boundaries are in `docs/plans/ios-show-home-screen.md`.

Open the Show, then its share control. **Share link** passes the existing private,
restricted, or public address to the iOS system share sheet; sharing never changes
who can open the page. AirDrop, Messages, and other destinations are provided by
iOS and the apps installed on that phone.

**Share PDF** and **Share image** first explain that the recipient can keep an
independent copy which Avibe cannot revoke. After confirmation, the App captures
only the currently visible region of the displayed Show. The PDF is a single-page
raster copy of those pixels; the image is PNG. Neither export scrolls the page,
loads lazy content, or promises a full-page archive. Video and external embeds may
be absent. Keep the Show visible until the system sheet appears.

The `c1.share_draft: 1` capability offers `share.capabilities` and
`share.present({operationId, kind, sessionId})`. The trusted instance main frame
names the Show; the native host reads its current access and existing link through
the same WebView's read-only APIs. It accepts no export URL, HTML, coordinates,
cookies, or local file path from a frame. A matching visible, loaded Show iframe
is required for PDF/image, and navigation or account/instance teardown cancels a
pending share. Older App versions keep their Web Share link path and explain how
to update for exports.

Results distinguish `completed`, `cancelled`, `failed`, and `expired`.
`completed` means the system reported a successful handoff, not that another
person received or read the item. Completion and cancellation add no toast;
errors explain how to try again. Export files are limited to 50 MiB, live in a
controlled temporary directory, and expire five minutes after a successful
callback or immediately after cancellation/failure. An operation without a
callback expires after fifteen minutes, including when the App resumes from
suspension. Launch removes orphan export directories older than 24 hours.
Copies already kept by a destination remain under that destination's control.

This feature adds no Share Extension and needs no new entitlement, App ID, or
provisioning profile. Receiving content from another app is a separate delivery.
Physical-device sharing and a newly distributed TestFlight build remain release
acceptance checks; unsigned simulator evidence cannot replace them.

### Reproduce the Show sharing foreground check

`ShowShareForegroundTests` exercises the actual Show route and sharing controls
in English/Chinese and light/dark, opens the system activity sheet, and attaches
menu, confirmation, and system-sheet screenshots to the XCTest result. It uses a
nonpersistent WebKit store and disposable export files; it selects no destination
and sends no content to another app. Without `AVIBE_I1_FOREGROUND_ORIGIN`, this
on-demand test skips.

Install the UI's existing dependencies with `npm ci` in `ui/` if needed. From the
repository root, start the fixture server in a separate terminal:

```sh
node ios/scripts/show_share_foreground.mjs
```

The script resolves the checkout and UI dependencies relative to itself, so an
absolute script path also works from any working directory. It prints one JSON
readiness line containing `pid`, `url`, and `backendPort`. Both ports are assigned
by the OS on `127.0.0.1`. The optional `--report-file <path>` writes that same JSON
to a new file; its parent directory must already exist, and an existing file is
never overwritten.

Copy the printed `url` into `AVIBE_I1_FOREGROUND_ORIGIN` for the test process.
For an `xcodebuild` simulator run, forward it with the `TEST_RUNNER_` prefix:

```sh
TEST_RUNNER_AVIBE_I1_FOREGROUND_ORIGIN='http://127.0.0.1:<printed port>' \
xcodebuild \
  -project ios/Avibe.xcodeproj \
  -scheme Avibe \
  -destination 'platform=iOS Simulator,name=<installed iPhone>,OS=latest' \
  -only-testing:AvibeTests/ShowShareForegroundTests \
  CODE_SIGNING_ALLOWED=NO \
  test
```

For an Xcode launch, add `AVIBE_I1_FOREGROUND_ORIGIN` with the same value to the
test action's environment. Keep the server running until the test finishes, then
use Ctrl-C or send SIGTERM to the reported PID. Both signals close Vite and the
fixture backend and remove the process-owned temporary Vite cache. Remove an
optional report file after use.

The server serves the repository's design frames and only the disposable
`ses_funnel` Show/access data. `/show/ses_funnel/` is explicitly routed to the
fixture document, including query strings. Both HTTP entrypoints reject every
method except GET. The Vite proxy target is the process-owned fixture backend,
and local `.env` files are disabled; no real account, running Avibe service, or
production instance is used.


## Turn Live Activities

`TurnActivityCoordinator.shipsLockScreenProgress` is the switch (**on, 12-31**).
The shell announces `lockScreenProgress: 2` (and keeps `turnObservation: 1`):
`liveActivity.setting`, `setSetting`, `observe`, and `openSettings`. Version-1
`status`, `start`, and `stop` calls return `unsupported`, and the shell never
announces `liveActivities`.

The device-only setting defaults on once (`defaultLockScreenProgressEnabled = true`,
keyed by `avibe.liveActivities.enabled.v2`) so users whose switch was forced off by
builds 55.1 and 56.1 get it back automatically; any later toggle by the user is
respected permanently. On launch with the setting off, earlier cards end locally and
their tokens are forgotten without contacting an instance. Turning it off explicitly
ends cards and sends best-effort DELETE `disabled`.

For partner (Bot) conversations (main chat or any topic, confirmed by the home's
`GET /turn` returning `partner: true`), the card follows the partner rather than a
single Turn (`scope: "partner"` on PUT), displays the partner's own face (bundled
mascot, native emoji/initial disc, or compressed <= 1.8 KB HEIC/JPEG thumbnail
within ActivityKit's 4 KB attribute+state ceiling, falling back to `AvibeMark`),
its name alone, and bare 「正在忙」 / "At work" without a clock; clean stops dismiss
immediately with no last card, while 「等你处理」, 「中断了」, and 「已停止」 stay
up to one hour. Temporary Agent cards keep their running clock and 「已完成」
card; neither partners nor temporary Agents show chat titles on the Lock Screen.
Against an older home that omits `partner`, a new App keeps the
legacy 5-key PUT and Turn card.

Every departure while a conversation is running records a metadata-only `turn_card`
entry (`started`, `create_failed`, `already_starting`, or skip reason) persisted in
`UserDefaults` on `DirectPathUse.shared` so records survive App suspension or
termination and reach the home's log on the next direct rendezvous.

`TurnActivityCoordinator` keeps the latest visible conversation observation and
prefetches its running Turn on observation changes and foreground entry. Only
`UIScene.willDeactivateNotification` can create a card, while the App is active,
with the device and system settings enabled, a matching prefetched Turn, and an
active relay registration. Activity.request runs first; failure leaves the old
card and its observers intact. On success, displaced observers stop and the
replacement is persisted before the callback returns. A UIKit background task
then ends the old card, sends DELETE `replaced`, waits up to ten
seconds for the new token, and PUTs. No conversation control, toast, or hint is
rendered. Agent names stay in immutable phone-local attributes; new cards omit
chat titles.

The persisted shown-Turn ledger survives dismissal, replacement, timeout,
logout, and relaunch. For temporary Agents, a Turn cannot create another card;
entries are retained for up to 30 days, including Turns that outlive
ActivityKit's eight-hour limit. Partner cards follow the partner across main
chat and topics (`partner:<session_id>`); only a confirmed user swipe (the home
still reports `tracking` on `GET /<activity_id>`) suppresses that partner on
that account and instance for one hour, while home-ended cards, replacement,
timeouts, refused `PUT`s, and offline reconciles do not suppress.
The registration ledger separately tracks requested_at and whether the current
token received a successful PUT. Token rotation and foreground reconciliation
follow the shared contract. A 503 or lost PUT response leaves an unregistered
card for a later foreground/token retry. Registered cards GET on foreground.
Instance requests reuse the account-owned transport and its session authority
checks. The normative contract and vectors are in
`docs/plans/2026-11-20-ios-live-activity-contract.md` and
`tests/fixtures/live_activity/contract_vectors.json`.

`TurnLiveActivity` lives in the existing signed AvibeLiveActivity target. It
renders the reviewed `ios/live-activity/*` frames in English and Simplified
Chinese. A stale running card stops its timer; terminal cards show total time and
remain for one hour. The `avibe-app://live-activity/<activityID>` private scheme
resolves only local ActivityKit activities and routes through the existing
account/instance chat opener. Voice capture activities remain a separate type.

Owning validation is `AvibeTests/TurnActivityTests`: relay-vector decoding, local
privacy boundaries, dismissal/relaunch, token rotation, 503 recovery, cleanup,
selection races, terminal retention, deep links, and card render attachments.
Physical-device acceptance still needs the runtime publisher and deployed relay:
lock the TestFlight device, observe needsYou -> working -> terminal APNs updates,
verify screen lighting, tap back into the correct conversation, and verify stale
and one-hour dismissal behavior. Simulator tests do not establish APNs delivery.
