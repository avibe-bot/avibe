# Voice hardware under Experimental settings

Status: proposed. Owner placement decision: 2026-12-04. Owner direction changes: 2026-12-05 —
the page pairs the device rather than linking to a guide, and it pairs it the way Miao does,
with a code the board shows, not a MAC address the owner has to look up. Audited master:
`fa4d1f063` (includes #4221 and the `vibe device voicebox ...` CLI rename in #4604).

## Outcome

An instance owner finds voice hardware once, in **Settings → Experimental → 语音硬件设备 /
Voice hardware**, turns on this computer's connection point, reads six digits off the board's
screen, types them here, and is paired. After that the same page starts, stops, retargets, or
unpairs the device.

**The two halves are split on purpose (owner, 2026-12-05).** Avibe's page owns the code and the
binding. Getting the board onto Wi-Fi happens on the board: you join its hotspot from a phone and
use its own setup page. Avibe never shows a Wi-Fi form, never takes a network password, and does
not copy Miao's WeChat, Bluetooth, or QR paths. All it offers for that half is a collapsible
guide — because the board still has to be pointed at this instance by hand, under its Advanced
options, that guide carries this instance's real, copyable LAN OTA address and accurate steps.
Someone who already has digits on the screen never opens it.

The owner never looks up a MAC address, never races a countdown, and never confirms afterwards
that the board "got it": the board identifies itself in its own request, and only the board that
is currently displaying the code can supply it.

Opening or leaving the page changes nothing. Every transition is an explicit press, and by
default this computer accepts nothing.

The experiment row only navigates — no switch, no status badge — because the state that
matters is not a single boolean and belongs on the page.

## How a board reaches this instance

This is the part that has to be true before any of the UI means anything, so it is stated with
its evidence. Unless noted, line references are `xiaozhi-esp32` at `bb9122ab` in the local
checkout, which is **not** the build we pin (see the blocker below).

1. **The board is told where to look, in its own setup page.** `Ota::GetCheckVersionUrl()`
   (`main/ota.cc:46`) reads `ota_url` out of the `wifi` NVS namespace that the board's Wi-Fi
   configuration portal writes, falling back to the compile-time `CONFIG_OTA_URL`. So the first
   step is: join the board's own hotspot, open its setup page, paste this instance's OTA address.
   Nothing on this computer can initiate that, which is exactly why the page's job is to hand
   over a correct, copyable address and say where it goes.
2. **The board names itself.** `Ota::SetupHttp()` (`main/ota.cc:56`) sends `Device-Id` (the
   board's MAC), `Client-Id`, and `Activation-Version`. The host learns the identity it used to
   ask the owner for. This is what retires the MAC field.
3. **The host answers with a code instead of a credential.** The firmware parses
   `activation: {message, code, challenge, timeout_ms}` (`main/ota.cc:122`).
   `Application::ShowActivationCode` (`main/application.cc:713`) renders **only `message`** on
   the screen and plays one bundled OGG per character of `code`. So the digits are visible only
   if the host also writes them into `message` — which is what Miao does — and the per-digit
   speech exists in this checkout. The design copy does not promise the speech, because the build
   we pin cannot reach this path at all.
4. **The board waits for the owner, by polling.** `Ota::Activate()` (`main/ota.cc:459`) POSTs to
   `<ota_url>/activate` and treats `202` as "not yet, retry" and `200` as activated;
   `Application::CheckNewVersion` (`main/application.cc:499`) shows the code and then polls about
   ten times before re-running the whole version check. A code is therefore naturally short-lived
   and re-issued, which is why the page says the digits change and that the screen is what counts.
   `Activate()` requires a `challenge`, so the host must send `code` and `challenge` together.
   On a board with no serial number burned into eFuse the HMAC payload degrades to `{}`
   (`main/ota.cc:421`): identity then rests on the `Device-Id` of the request plus the code only
   that board was shown, and the contract below must not claim more.
5. **Only then does the credential move.** After a successful activation the loop re-runs
   `CheckVersion()`, and `Ota::ParseResponse` persists every field of a `websocket` object into
   NVS (`main/ota.cc:167`); `WebsocketProtocol::OpenAudioChannel` sends it back as
   `Authorization: Bearer <token>` (`main/protocols/websocket_protocol.cc:97`). The credential is
   handed out **after** the owner approves, over the same LAN request the board initiated.

### Blocker: the pinned firmware cannot do this (plugin lane, 2026-12-05)

The CoreS3 build we pin, `254792acd3`, compiles `CONFIG_AVACHAN_TERMINAL`, whose
`main/ota.cc:193–229` rejects the `activation` section outright; only Miao's upstream branch reads
`activation.message/code/challenge`. **A board on the pinned build will neither display a code nor
poll `/activate`.** Firmware work is therefore a hard dependency of this design, not a detail, and
the plugin lane also flagged that `ShowActivationCode` reaches `Alert`, which logs its message —
the firmware must desensitize that log before a code ever travels through it.

The guide's first step therefore states the requirement in something the owner can check on the
board itself — firmware that puts six digits on its own screen once online — and stops there.

**It deliberately offers no "flash a newer one" link, and that is a launch gate, not a gap.**
`packaging/avibe-device/README.md` covers installing the plugin and the old MAC pairing; it names
no compatible firmware, version, or flashing procedure. A step that tells an owner to flash and
then points at a document that cannot tell them how is worse than no step: it walks them into a
dead end and invites them to flash any newer build and expect it to work. So before this ships,
two things must exist: a published firmware that supports this activation path, identified in
terms an owner can recognise, and real flashing instructions — and only then does step 1 get its
link. Developer-side framing ("the build we currently pin") stays out of product copy entirely.
No surface may suggest a board on today's pinned build can collect a code.

## What master already owns, and what this design needs

`avibe-device` is an optional wheel installed on the host; its whole lifecycle is CLI-only
(`vibe device voicebox pair | enable | serve | stop | target | revoke | status | doctor`),
reachable over an owner-only Unix IPC. **There is no voice-hardware Web API on master**, and the
plugin's current pairing model is the opposite of this one: `pair()` is given a device id up
front, and a board collects its credential from an open `ProvisionWindow`. This design names both
gaps explicitly rather than drawing controls over nothing.

### Required plugin changes

1. **Accept an unknown board.** The listener must be able to run with no pairing at all, in an
   explicitly enabled "accepting a new device" mode. On master `serve()` raises `device_disabled`
   without an enabled pairing and `ProvisionWindow.accepts()` requires one, so there is no state
   in which an unbound board can be answered. The UI's first step depends on this mode existing
   and on it being **off by default**.
2. **Answer an unknown board with a code, never with a credential.** In that mode `POST
   /device/ota` from an unrecognized `Device-Id` returns `{"activation": {code, message,
   challenge, timeout_ms}}` with **no `websocket` section**, where `message` contains the digits
   so the screen shows them. Each request mints or re-serves the pending code for that
   `Device-Id`; the code is single-use and time-bounded, and rotation is expected rather than
   prevented.
3. **Serve `POST /device/ota/activate`.** `202` while the code is unredeemed, `200` once the
   owner has redeemed that device's code. Only after that does a `/device/ota` check from that
   `Device-Id` return the `websocket` section carrying its credential.
4. **Redeem from the host:** `(code, bot) -> binding | wrong_or_expired`. The binding is created
   against the `Device-Id` the code was minted for — never one supplied by the browser — with the
   chosen Bot set at creation, which also sidesteps `stop_device_before_target_change`.
5. **Conditional revoke** against a non-reusable binding id, as previously agreed.

Two rules the plugin lane settled on 2026-12-05 that the UI inherits:

- **No fallback ever grants access on a stale or wrong credential.** A board presenting one is
  offered the new-pairing path only; it must file a fresh request, and the old credential can
  never be revived.
- **An existing binding is never overwritten.** One device at a time: Unpair first. This matches
  `pair()`'s own `revoke_existing_device_first`.

### Required host API (new work, Owner-only, server-enforced)

Base `/api/settings/experimental/voicebox`. Classify it in `http_authorization_policy` — the UI
gate is not the gate. **No response may carry the device credential, its digest, or a Bearer**,
and none may carry the six-digit code either: the code exists so that only someone looking at the
board can supply it, and a browser that could read it would destroy the whole proof.

| Call | Plugin sequence |
| --- | --- |
| `GET /` | `pairing.status()` → `{installed, running, paired, device_id, name, bot}` plus the Bot list. `installed: false` is a normal 200 — the plugin is optional, so a missing plugin is a state, not an error. No token, digest, or code. |
| `POST /listener {action: 'start'}` | `enable(True)` → `serve()`. Unpaired, this is the page's 「开启接入」; paired, it is 「开启」. One listener, one concept, two labels. |
| `POST /listener {action: 'stop'}` | The lifecycle `stop`: it terminates the listener **and** sets `enabled=False`, bumping `generation` so live connections stop being accepted. |
| `POST /bind {code, bot_id}` | Redeem (3 above). Success returns the new binding; a wrong or expired code returns a typed error the page renders in place, not a toast. The browser never names the device. |
| `POST /target {bot_id}` | `set_bot(bot)`, which raises `stop_device_before_target_change` while the listener runs — the disabled picker is the UI half of that rule, 409 is the race guard. |
| `DELETE /pairing` | A **conditional** revoke against the non-reusable binding id the owner saw in the confirmation. If the binding changed in between, return conflict and refresh rather than revoking something else. Where the plugin cannot revoke conditionally, Unpair is **disabled with its reason** — never an unconditional `revoke()` fallback. |

`enabled` is a plugin-internal gate, not a user-facing preference, and the UI must never surface
it: what the owner sees is one Start/Stop control; what the host runs underneath is enable+serve
and stop. Stopping does not invalidate the board — the digest survives and `serve()` re-reads the
current generation, so Start brings the same board back with no re-pairing.

Two constraints the UI inherits from the plugin unchanged: `host_candidates` may offer only
**private IPv4** addresses (`websocket_address()` rejects anything else and requires the exact
path `/device/ws`), so the OTA address the page shows is `http://<same host>:<same port>/device/ota`;
and the credential is still never served, logged, or returned on any host surface.

**The page does not poll.** Binding happens when the owner submits the code, synchronously. There
is no window to watch and no attempt to wait on, which is the main thing this model removes.

### What a redeemed code does and does not prove

A successful redemption proves the owner completed a binding against the board that was showing
that code. It does **not** prove the board has collected its new credential — that happens on the
board's next OTA check, which it drives — and it proves nothing at all about whether the board is
online or whether voice conversation works. The page therefore keeps three facts apart and never
collapses them:

- **Bound** — a record this computer holds. Shown as the device row, with no badge.
- **This computer's connection point** — observable, and the only status the page states. On/Off.
- **The board itself** — not observable here, and the page says so rather than guessing.

No success copy anywhere may read as "you can talk to it now".

### Scope: this instance only (PM, 2026-12-05)

The Web surface manages **this instance's own private pairing directory and nothing else**. It
never probes the machine for other pairings and never imports one made earlier through the CLI.
So the empty state is "this Avibe has no paired device", not "this machine has none". Machine-scoped
wording stays only where it is literally true: where the plugin installs, which address the board
reaches, and whether this computer is accepting connections.

Do not add a generic `config` field for this, repurpose `/api/devices` (signed-in device channels,
a different concept), expose raw IPC to the browser, or teach the UI to read the plugin's state files.

## States and frames

| Frame | State | What it must show |
| --- | --- | --- |
| `settings/cores3/desktop-list`, `phone-list` | — | One row appended to the existing Experimental list: title 语音硬件设备 / Voice hardware, summary 用支持语音对话的硬件设备和AI伙伴聊天 (owner's wording), chevron, no control. |
| `desktop-not-installed` | `installed: false` | The only state where a guide is the honest next step. The guide leads; a secondary "Installed — check again" re-reads status so an owner who installed in another tab never has to reach for a terminal, and the CLI line drops to a diagnostic. No pairing form. |
| `desktop-pair-off` | installed, unpaired, listener off | The default, and the first step: nothing is accepted until the owner presses Turn on, and the copy says so rather than showing a code box that cannot fill. |
| `desktop-pair`, `phone-pair` | installed, unpaired, listener on | The six digits and Bind, first and above everything. An owner who can already see digits on the board finishes here without reading anything else. |
| `desktop-pair-guide`, `phone-pair-guide` | same, guide expanded | Everything that happens on the board, collapsed by default behind "没看到数字？". Four steps: firmware, join the board's hotspot and put it on Wi-Fi *there*, set the OTA address under its Advanced options (copyable, wrapped, never truncated), and then wait — being on Wi-Fi is not the same as having a code. |
| `desktop-pair-error` | same, wrong or expired code | The entered digits stay visible, the message says the code is wrong or expired and that the board's current screen is what counts, and the error sits in an always-present slot so Bind never moves out from under a finger. |
| `desktop-running`, `phone-running` | paired, listener on | Device name + MAC on their own row with **no badge**, carrying the sentence that separates bound from connected. A separate "connection point on this computer" row holds On/Off. Stop leads; Unpair sits at the far right. Because the board collects its credential on its *own* next check, the one unobservable state gets the one action that resolves it — restart the board, it fetches on every boot — so Stop and Unpair are not the only things left to press. |
| `desktop-stopped` | paired, listener off | Same panel with the picker enabled and Turn on in place of Stop. |

Other errors are deliberately not frames: each failing call surfaces through the app's existing
toast/inline-error pattern, which implementation already owns. The wrong-code case is the
exception because it is part of the main flow, not an exceptional one.

## Naming (owner, 2026-12-06)

User-facing copy calls the device **语音硬件 / voice hardware**, in both locales, everywhere. Not
「板子」, not "board" — those are engineering shorthand and stay in code comments and this document
only. `CoreS3` may still appear as a model name where it identifies hardware. Sentences were
rewritten rather than word-substituted, so the Chinese drops or pronouns the subject where a
literal replacement would read badly; implementation should carry the same discipline into
`en.json` / `zh.json`.

## Design constraints held

- Shipped primitives only: `SettingsLayout`, `SettingsPageShell`, `SettingsPanel`, `SettingsRow`,
  `CompactSelect`, `Button`, `Badge`, `CopyButton`. No new tokens, assets, or dependencies.
- Single column at both sizes; the phone header already carries the back action, so the
  in-content back link is desktop-only.
- Kit copy is draft copy. Move it into `ui/src/i18n/en.json` and `zh.json` on implementation.
- The kit joins the proposal row to the shipped Experimental card for preview only;
  implementation inserts the row inside the real list.
- The six cells are drawn as a static representation of a code input. A frame cannot certify
  focus movement, paste-six-digits, or screen-reader announcement — those are implementation
  acceptance, and the implementation should use one real input per digit with autocomplete
  `one-time-code`.

## Provisioning, and the two secrets (owner, 2026-12-06)

Provisioning is the board's own hotspot: join `Vibey-xxxx` from a phone and pick the home network
on the device's own page. Avibe guides only; the six-digit bind stays the main action. No WeChat,
no Bluetooth.

**The hotspot is protected with a random password the board shows on its screen** when it enters
provisioning. So the board displays two different secrets, at two different moments, on the same
small screen:

| | shown when | typed where | what it does |
| --- | --- | --- | --- |
| hotspot password | the board enters provisioning | on the **phone**, joining `Vibey-xxxx` | lets the phone reach the board's setup page |
| six-digit code | after the board is online and has asked this instance | in **Avibe**, on this page | binds the board to this instance |

They are unrelated and must never be presented as interchangeable. Guide step 2 therefore names
the hotspot, says the password is on the board's screen at that moment, and carries one line
saying it is not the six digits. The page never asks for a home Wi-Fi name or password.

## Authorization

Show the row and admit `/settings/experimental/voicebox` only for the instance Owner. The current
Experimental navigation gates on `can_manage_instance`, which also admits Members: use the settled
`instanceRole` from `useInstanceAuthorization` for this row and route, and leave the parent route's
existing behavior alone. A direct URL must enforce the same restriction, and the HTTP surface must
enforce Owner admission independently of the UI.

## Acceptance

- Entering and leaving the page performs no device I/O, and a fresh install accepts nothing until
  the owner presses Turn on.
- The connection point is symmetric in every state: an owner who turns it on and then abandons
  pairing can turn it off from the same panel, without pairing anything first.
- No response, log, or UI surface carries the device credential **or the six-digit code**.
- The browser never supplies a device identity. Redeeming a code binds the `Device-Id` the code
  was minted for; a request naming any other device is rejected.
- A wrong or expired code fails in place, leaves the digits visible, and changes nothing about an
  existing or pending binding. Repeated wrong codes are rate-limited server-side.
- An existing binding is never overwritten and never revoked by any automatic path: Unpair is the
  only removal, it is confirmed, and the confirmation carries the recovery cost in both locales:
  「取消配对会立刻断开这台语音硬件。」 / "Unpairing disconnects this voice hardware immediately."
  Actions:
  「取消配对」 / "Unpair" and 「保留配对」 / "Keep it". Reuse the shipped confirmation dialog; this
  needs no new component and no frame. The dialog is bound to the binding id it was opened for,
  and that id is what the conditional revoke checks. If the plugin in use cannot revoke
  conditionally, Unpair renders disabled with
  「当前版本的语音硬件插件还不能安全解除配对，升级后再试。」 /
  "The installed voice hardware plugin cannot unpair safely yet; upgrade it and try again."
- A board holding a stale or wrong credential is never granted access by a fallback, and its old
  credential is never revived.
- No surface claims to know the board's own state, and no success copy says voice conversation
  works. The only status shown is this computer's connection point, labelled as such.
- The firmware precondition is reachable before the owner starts, not discovered as a failure, and
  it promises no step this product cannot deliver: no flashing link until a published compatible
  firmware and real flashing instructions exist to link to.
- No product copy is written from the development side. "The build we pin" and similar are not
  facts an owner can act on.
- Turning the connection point on permits a board to *ask for a code* and nothing else. No copy
  blurs that with being able to talk.
- The paired state offers an action for the one thing it cannot observe — restart the board, it
  fetches its credential on every boot — rather than only naming what is invisible. No fake online
  badge, and no return to confirmation polling.
- The hotspot password and the six-digit code are never confusable: the guide names which screen
  each is typed into, and says once that they are not the same thing.
- Avibe never asks for a Wi-Fi network or password, and nothing above the code box stands between
  an owner who already has digits and the Bind button — including the who-answers picker.
- Who-answers is disabled while running and the reason is visible.
- Both locales, both themes, keyboard and pointer paths, touch targets, no horizontal overflow.
- Design delivery only: no app/runtime implementation, no real device, no daily config change,
  no release gate, no merge, no deploy.

## Verification

- Read the firmware paths above in the local `xiaozhi-esp32` checkout at `bb9122ab` and quoted
  them by line. The pinned CoreS3 build `254792acd3` is **not** present in that checkout, so every
  claim about it comes from the plugin lane's reading and is marked as such — including the one
  that matters most, that it rejects activation.
- Read `pairing.py`, `lifecycle.py`, `provision.py`, `server.py` and `cli.py` to establish what the
  plugin does today, which is how the five required changes above are stated as changes rather
  than as assumptions. Notably, the firmware sends no `Authorization` on its OTA check at all, so
  the handler's authenticated branch is unreachable for this client and the bootstrap branch is
  the only live one.
- Ran the real `vibe device voicebox` dispatcher against a temporary home and plugin state:
  missing-plugin and unpaired results, pairing starts disabled, enabling does not run the
  listener, repeated status reads preserve the record and return no token or digest. The probe
  never started a listener or reached a board.
- Ran the existing Experimental HTTP authorization cases (5 passed) and the Experimental UI and
  design-kit guard cases (25 passed). These cover existing routes, not the proposed one.
- Rendered 48 captures (12 frames × 2 locales × 2 themes) with no unfixtured API paths and no
  console errors; inspected them at full size in both themes. `typecheck:design` and `lint` passed.
  The two guide frames are sized taller than the viewports they represent on purpose: an expanded
  guide that ran past the capture could not be visually verified, and an independent review was
  right to refuse to accept its last two steps on source reading alone.
  A static frame cannot certify interaction or server admission — those are implementation
  acceptance.
