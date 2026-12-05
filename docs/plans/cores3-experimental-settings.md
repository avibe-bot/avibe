# Voice hardware under Experimental settings

Status: proposed. Owner placement decision: 2026-12-04. Owner direction change: 2026-12-05 —
the page pairs the device; it is not a link to a setup guide. Audited master: `fa4d1f063`
(includes #4221 and the `vibe device voicebox ...` CLI rename in #4604).

## Outcome

An instance owner finds voice hardware once, in **Settings → Experimental → 语音硬件设备 /
Voice hardware**, and pairs a board there: enter its MAC address, pick which computer address
it connects to and which Bot answers, press Pair, point the board at the OTA address while a
short window is open, then start, stop, retarget, or unpair it from the same page. Opening or
leaving the page changes nothing: every transition is an explicit press.

The experiment row only navigates — no switch, no status badge — because the state that
matters (paired / running) is not a single boolean and belongs on the page.

## What master already owns, and what this design needs

`avibe-device` is an optional wheel installed on the host; its whole lifecycle is CLI-only
(`vibe device voicebox pair | enable | serve | stop | target | revoke | status | doctor`),
reachable over an owner-only Unix IPC. **There is no CoreS3 Web API on master.** The earlier
proposal avoided that gap by shipping a guide link; the owner rejected that reading. So this
design names the missing surface as an explicit dependency rather than drawing controls over
nothing.

### Required host API (new work, Owner-only, server-enforced), plus one plugin change

The page needs a new host API, and one thing the plugin does not expose at all: whether a board
ever came back with it. The API is specified first; the attempt lifecycle agreed with the plugin
lane is at the end of this section.

Base `/api/settings/experimental/voicebox`. Classify it in `http_authorization_policy` — the
UI gate is not the gate. Responses must never carry the device credential, its digest, or any
Bearer: the board collects its own credential over the LAN during provisioning, and no browser
request ever holds it.

Each call maps to an exact plugin sequence. The mapping below was written against
`pairing.py`, `lifecycle.py`, `provision.py`, `server.py` and `cli.py`, not against the CLI's
help text, because the plugin's `enabled` flag is not what its name suggests (see the note after
the table).

| Call | Plugin sequence |
| --- | --- |
| `GET /` | `pairing.status()` → `{enabled, paired, bot, device_id, name, running}`, the plugin's attempt record (`attempt_id`, `deadline`, open/closed, `confirmed_at`), plus host candidates and the Bot list. The window's deadline and closing belong to the plugin, not to the page's clock. `status()` carries no token or digest; keep it that way. `installed: false` is a normal 200 — the plugin is optional, so a missing plugin is a state, not an error. |
| `POST /pair` `{mac, host, port, bot_id}` | `pair(device_id, name, provision_file, websocket_url, bot)` → `enable(True)` → `serve(provision_file=…, provision_seconds=120)`. One press, because every shorter sequence is a dead end (below). `pair()` refuses a second board with `revoke_existing_device_first`, which matches the UI: one device, Unpair before pairing another. |
| `DELETE /provisioning` (Cancel) | An atomic conditional close on **this `attempt_id`**. The plugin clears an incomplete pairing only while no credential could have been emitted yet; once emission is possible it closes the window and keeps the binding, confirmed or not. An unconfirmed attempt is never grounds to revoke. |
| `POST /listener` `{action: 'start'}` | `enable(True)` → `serve()` with no provision file. |
| `POST /listener` `{action: 'stop'}` | The lifecycle `stop` command: it terminates the listener **and** sets `enabled=False`, bumping `generation` so live connections stop being accepted. |
| `POST /target` `{bot_id}` | `set_bot(bot)`, which claims the lifecycle lock and raises `stop_device_before_target_change` while the listener runs — the disabled picker is the UI half of that rule, 409 is the race guard. |
| `DELETE /pairing` (Unpair) | `revoke()`: clears the device and bumps `generation`. Confirm destructively in the UI. |

**`enabled` is a plugin-internal gate, not a user-facing preference, and the UI must never
surface it.** `serve()` raises `device_disabled` on a disabled pairing and `ProvisionWindow`
hands out nothing because `accepts()` requires `enabled` too, so a freshly paired board — which
`pair()` always writes disabled — can never collect its credential without an enable in the same
press. Symmetrically, `stop` disables, so Start must enable before serving. What the owner sees
is one Start/Stop control; what the host runs underneath is enable+serve and stop. Stopping does
not invalidate the board: the digest survives and `serve()` re-reads the current generation, so
Start brings the same board back with no re-pairing.

Three further constraints the UI inherits from the plugin:

- `host_candidates` may offer only **private IPv4** addresses. `websocket_address()` rejects
  anything else, requires the `ws` scheme and the exact path `/device/ws`, and `ProvisionWindow`
  refuses a provision URL whose address and port are not the listener's own. The OTA address the
  page shows is `http://<same host>:<same port>/device/ota`.
- The provision file is the only place the plaintext credential exists, and **the plugin creates
  it, not the host**: `pair()` refuses an existing destination with `provision_file_exists`, then
  stages and hard-links the file itself so the credential is never written to a path another
  process could have opened first. The host's job is the private parent directory (0700, under
  its own state directory), a destination path that does not exist, and **deleting the file once
  the window closes**. It is never served, logged, or returned.
- A board that still holds an old credential cannot be re-paired by this window alone. The OTA
  handler rejects a present-but-wrong `Authorization` outright and deliberately never falls back
  to provisioning, so a previously paired board must have its saved credential cleared on the
  board before it is restarted — otherwise Unpair → Pair just times out. The waiting state says
  so, and the implementation's Unpair confirmation should repeat it.

### The attempt lifecycle, as agreed with the plugin lane (2026-12-05)

Nothing on master tells the host whether a board ever got its credential: `status()` reports
`paired` the moment `pair()` writes the record and `running` while the listener holds its lock,
and neither `ProvisionWindow.response()` nor the OTA handler notifies anyone. The plugin lane
owns closing that gap; this is the shape we settled on, and the page is drawn to it.

- **An attempt has its own `attempt_id`.** `generation` is a revocation fence, not an attempt
  identity, so every decision about an attempt carries the `attempt_id` it was made for and can
  never land on a later one.
- **`confirmed` means the board came back.** It is recorded only when that device completes a
  valid WebSocket handshake, or an authenticated OTA re-check, with the new credential inside the
  existing trust boundary. It does not prove physical board identity and does not prove the board
  persisted anything. A stamp written where the credential is *sent* means "sent" and nothing
  more; no part of this design may read it as success.
- **Cancel is an atomic conditional close on that `attempt_id`.** An incomplete pairing may be
  cleared only while no credential could have been emitted yet. Once emission is possible, the
  window closes and the binding stays — confirmed or not.
- **Unconfirmed is not failed.** An attempt that may have emitted a credential without a
  handshake keeps its binding and reports "配对窗口已结束，连接状态未确认" / "Pairing window
  closed — connection not confirmed". Revoking on the absence of a handshake is forbidden, and
  nothing about an attempt may infer anything about, or touch, a pairing that preceded it.
- **The deadline and the close belong to the plugin,** not to the page's clock. If the listener
  process dies the window is simply gone: it is not restored and its timer is not restarted.
- **Only the owner's confirmed Unpair removes a confirmed device.** No automatic path may.

One firmware fact that changes the copy, not the contract: on the pinned firmware
(`254792acd3`), `WebsocketProtocol::Start()` does not connect on its own. After the first OTA
fetch the board confirms immediately only if it is woken inside the window; otherwise confirmation
waits for a later restart with an authenticated OTA re-check. So the waiting state tells the owner
to restart **and wake it once** — "restart it" alone would promise a confirmation that does not
come.

The page fetches on mount and polls only while a provisioning window is open; it stops polling
when the attempt closes or `confirmed_at` appears, and then shows the paired-and-running panel.
Do not poll in any other state.

Do not add a generic `config` field for this, repurpose `/api/devices` (signed-in device
channels, a different concept), expose raw IPC to the browser, or teach the UI to read the
plugin's state files.

## States and frames

| Frame | State | What it must show |
| --- | --- | --- |
| `settings/cores3/desktop-list`, `phone-list` | — | One row appended to the existing Experimental list: title 语音硬件设备 / Voice hardware, summary 用支持语音对话的硬件设备和AI伙伴聊天 (owner's wording), chevron, no control. |
| `desktop-not-installed` | `installed: false` | The only state where a guide is the honest next step. The guide leads; a secondary "Installed — check again" re-reads status so an owner who installed in another tab never has to reach for a terminal, and the CLI line drops to a diagnostic. No pairing form. |
| `desktop-pair`, `phone-pair` | installed, unpaired | MAC field, this computer's address (from `host_candidates`), who answers (from `bots`), the board-preparation row, one Pair button. Preparation belongs **here**, not in the countdown: a board paired before must have its old credential cleared, and two minutes is no time to go looking for how. The row links to the plugin guide rather than inventing firmware menu paths. |
| `desktop-waiting`, `phone-waiting` | attempt open | The OTA address with a copy button, the remaining time, and Cancel. The board steps live here, where they are actionable, and they say restart **and wake it once** — the pinned firmware does not connect on its own. Cancel ends this attempt; whether the pairing goes with it is the plugin's conditional close, not the page's guess. |
| `desktop-unconfirmed`, `desktop-unconfirmed-off`, `phone-unconfirmed` | attempt closed, binding kept, not confirmed | The resting place the contract requires, and the one state that must not look like failure. It says the pairing is kept, that the board confirms itself whenever it connects, and gives the real next move — which depends on this computer's connection point, shown here with its own row. Listening: Check again. Stopped (the listener exited after the credential may have gone out): Turn on, because waking the board cannot help while nothing is listening. Recovery must never require discarding a credential the board may already hold, so Unpair stays the far-right alternative, not the only way forward. |
| `desktop-running` | paired, listener on | Device name + MAC on their own row with **no status badge** — the plugin can only see its own listener, never the board. A separate "connection point on this computer" row carries On/Off, the OTA address is named as such, and a muted line says the board's own state is not visible here. Stop leads; Unpair sits at the far right. |
| `desktop-stopped` | paired, listener off | Same panel with the picker enabled and Turn on in place of Stop. |

Error states are deliberately not frames: each failing call surfaces through the app's existing
toast/inline-error pattern, which implementation already owns. A closed attempt is the exception,
because it is a state rather than a message: if the plugin cleared the pairing — which it may do
only while nothing could have been emitted — the page returns to `desktop-pair` with an inline
notice; otherwise the binding stays and the page says the window closed with the connection
unconfirmed, offering retry or unpair. It must never sit on a dead countdown, never revoke on a
guess, and never report a failure it cannot observe.

## Design constraints held

- Shipped primitives only: `SettingsLayout`, `SettingsPageShell`, `SettingsPanel`,
  `SettingsRow`, `CompactField`, `CompactSelect`, `Button`, `Badge`, `CopyButton`. No new
  tokens, assets, or dependencies.
- Single column at both sizes; the phone header already carries the back action, so the
  in-content back link is desktop-only.
- Kit copy is draft copy. Move it into `ui/src/i18n/en.json` and `zh.json` on implementation.
- The kit joins the proposal row to the shipped Experimental card for preview only;
  implementation inserts the row inside the real list.

## Authorization

Show the row and admit `/settings/experimental/voicebox` only for the instance Owner. The
current Experimental navigation gates on `can_manage_instance`, which also admits Members: use
the settled `instanceRole` from `useInstanceAuthorization` for this row and route, and leave the
parent route's existing behavior alone. A direct URL must enforce the same restriction, and the
HTTP surface above must enforce Owner admission independently of the UI.

## Acceptance

- Entering and leaving the page performs no device I/O. Pair, Cancel, Start, Stop, Target and
  Unpair each happen only on an explicit press.
- The provisioning window is visible, counts down, and can be cancelled; nothing opens it
  implicitly.
- No response or log surface carries the device credential.
- No automatic path revokes a confirmed binding, and none revokes an unconfirmed one either. Test
  it: let a board confirm, then press Cancel and let an attempt expire — the device must survive
  both. Then run an attempt no board answers and check that the page says the connection is
  unconfirmed rather than claiming nothing connected.
- The waiting state tells the owner to restart the board **and wake it once**. A board that is
  only restarted will not confirm on the pinned firmware.
- No surface claims to know the board's own state. The only status shown is this computer's
  connection point, and it is labelled as such.
- Unpair is confirmed, and the confirmation carries the recovery cost in both locales:
  「取消配对会立刻断开这台板子。想再配回来，要先在板子上清掉旧凭据。」 /
  "Unpairing disconnects this board immediately. To pair it again you must first clear its saved
  credential on the board." Actions: 「取消配对」 / "Unpair" and 「保留配对」 / "Keep it". Reuse the
  shipped confirmation dialog; this needs no new component and no frame.
- Who-answers is disabled while running and the reason is visible.
- Both locales, both themes, keyboard and pointer paths, touch targets, no horizontal overflow.
- Design delivery only: no app/runtime implementation, no real device, no daily config change,
  no release gate, no merge, no deploy.

## Verification

- Ran the real `vibe device voicebox` dispatcher against a temporary home and plugin state:
  missing-plugin and unpaired results, pairing starts disabled, enabling does not run the
  listener, repeated status reads preserve the record and return no token or digest. The probe
  never started a listener or reached a board.
- Ran the existing Experimental HTTP authorization cases (5 passed) and the Experimental UI and
  design-kit guard cases (25 passed). These cover existing routes, not the proposed one.
- Rendered 40 captures (10 frames × 2 locales × 2 themes) with no unfixtured API paths and no
  console errors; inspected them at full size in both themes. `typecheck:design` passed.
  A static frame cannot certify interaction, polling, or server admission — those are
  implementation acceptance.
