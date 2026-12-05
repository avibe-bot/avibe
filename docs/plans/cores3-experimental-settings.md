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
ever collected its credential. The API is specified first; the plugin gap and what it costs to
leave open are at the end of this section.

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
| `GET /` | `pairing.status()` → `{enabled, paired, bot, device_id, name, running}`, plus the host's own window state, host candidates and Bot list. `status()` carries no token or digest; keep it that way. `installed: false` is a normal 200 — the plugin is optional, so a missing plugin is a state, not an error. |
| `POST /pair` `{mac, host, port, bot_id}` | `pair(device_id, name, provision_file, websocket_url, bot)` → `enable(True)` → `serve(provision_file=…, provision_seconds=120)`. One press, because every shorter sequence is a dead end (below). `pair()` refuses a second board with `revoke_existing_device_first`, which matches the UI: one device, Unpair before pairing another. |
| `DELETE /provisioning` (Cancel) | Ends **this unauthenticated attempt only**. `revoke()` is permitted solely when the plugin's own record shows the board never authenticated with the new credential; absent that record the host closes the countdown, keeps the pairing, and leaves removal to an explicit Unpair. The running listener's control socket accepts only `stop`, `disable` and `revoke`, so there is no "close the window but keep serving" command — which is why the collected case has no safe cancel at all on today's plugin. |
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

### The one gap the host API cannot close by itself

Nothing on master tells the host that a board actually collected its credential.
`Pairing.status()` reports `paired` the moment `pair()` writes the record and `running` while the
listener holds its lock; `ProvisionWindow.response()` and the OTA handler notify no one. So the
window's two outcomes — the board arrived, or nothing came — are indistinguishable from outside
the listener, and the page cannot honestly end the waiting state on either.

**This needs a plugin change, not a host workaround — and the obvious version of it is not
enough.** A stamp written where the credential is *sent* proves only that the host emitted it: it
says nothing about whether the board received it, persisted it, or can use it. The signal that
ends the waiting state has to be the board proving possession, so the listener must record the
**first successful authentication of the current generation** (a `/device/ws` connection
authenticated by the new credential is the strongest form; an authenticated OTA re-check is the
weaker one) and `status()` must surface that. A send-side stamp, if it exists at all, means
"sent", and no part of this design may read it as success.

**The invariant, either way: no automatic path may revoke a binding that was or may have been
collected.** Cancel and expiry end one uncollected attempt, never a working device — only the
owner's own confirmed Unpair removes a collected one — and a board
can be collecting its credential at the very moment the owner presses Cancel. Possession is
proven only by the board authenticating with the new credential — never by the countdown reaching
zero, by `paired`, by a send-side stamp, or by any other elapsed-time guess in the UI. An attempt
whose outcome is unknown is unknown, not failed.

Until that signal exists the host infers neither outcome, and the copy must not pretend
otherwise. **"Nothing connected" is a claim the page is not entitled to make** when the only
thing that happened is that a timer ran out. The honest line is "配对窗口已结束，连接状态未确认" /
"Pairing window closed — connection not confirmed", with the pairing left intact, no automatic
revoke, and the owner free to retry or unpair. Nothing about a failed or ambiguous attempt may
touch a pairing that existed before it. That is a worse experience than the one this design
draws, and it is the reason the plugin change belongs in the same implementation.

The page fetches on mount and polls only while a provisioning window is open; it stops polling
when the window closes or the authentication signal appears, and then shows the
paired-and-running panel.
Do not poll in any other state.

Do not add a generic `config` field for this, repurpose `/api/devices` (signed-in device
channels, a different concept), expose raw IPC to the browser, or teach the UI to read the
plugin's state files.

## States and frames

| Frame | State | What it must show |
| --- | --- | --- |
| `settings/cores3/desktop-list`, `phone-list` | — | One row appended to the existing Experimental list: title 语音硬件设备 / Voice hardware, summary 用支持语音对话的硬件设备和AI伙伴聊天 (owner's wording), chevron, no control. |
| `desktop-not-installed` | `installed: false` | The only state where a guide is the honest next step: install link plus `vibe device voicebox status`. No pairing form. |
| `desktop-pair`, `phone-pair` | installed, unpaired | MAC field, this computer's address (from `host_candidates`), who answers (from `bots`), one Pair button. The note says pairing opens a two-minute window — it does not describe board steps yet. |
| `desktop-waiting`, `phone-waiting` | provisioning window open | The OTA address with a copy button, the remaining time, and Cancel — which ends this attempt and returns to the form when the plugin's record shows nothing was collected, and otherwise leaves the pairing for an explicit Unpair (see the invariant below). The board instructions live here, where they are actionable. |
| `desktop-running` | paired, running | Device name + MAC + Running badge; who answers disabled with the reason; device address; Stop; Unpair pushed to the far right. |
| `desktop-stopped` | paired, stopped | Same panel with the picker enabled and Turn on in place of Stop. |

Error states are deliberately not frames: each failing call surfaces through the app's existing
toast/inline-error pattern, which implementation already owns. Expiry is the one that needs a
decision rather than a message, and it depends on the signal gap above: when the plugin's record
shows the board never authenticated, the host revokes that attempt and the page returns to
`desktop-pair` with an inline notice; with no such record, the page stops the countdown and says
the window closed with the connection unconfirmed, leaving the pairing for the owner to retry or
unpair. It must never sit on a dead countdown, never revoke on a guess, and never report a
failure it cannot observe.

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
- No automatic path revokes a collected binding. Test it: let a board collect its credential, then
  press Cancel and let a window expire — the device must survive both, and only a confirmed Unpair
  removes it.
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
