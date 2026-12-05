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

### Required host API (new work, Owner-only, server-enforced)

Base `/api/settings/experimental/voicebox`. Classify it in `http_authorization_policy` — the
UI gate is not the gate. Responses must never carry the device credential, its digest, or any
Bearer: the board collects its own credential over the LAN during provisioning, and no browser
request ever holds it.

| Call | Behavior |
| --- | --- |
| `GET /` | `{installed, host_candidates[], bots[], pairing: null \| {mac, bot_id, ota_url}, listener: 'running' \| 'stopped', provisioning: null \| {expires_at}}`. `installed: false` is a normal 200 — the plugin is optional, so a missing plugin is a state, not an error. |
| `POST /pair` `{mac, host, port, bot_id}` | Writes the pairing, **enables it**, and starts the listener with exactly one provisioning window (`serve(provision_file=…, provision_seconds=120)` — 120 s is the plugin's own default). Returns `expires_at`. Never called on page load. |
| `DELETE /provisioning` | Closes the window early (the Cancel button). The listener keeps running. |
| `POST /listener` `{action: 'start' \| 'stop'}` | `serve` without a provisioning file / stop. |
| `POST /target` `{bot_id}` | Only while stopped; 409 otherwise. The UI disables the picker while running, so 409 is a race guard, not a user path. |
| `DELETE /pairing` | Revoke. Confirm destructively in the UI. |

Pairing enables in the same press on purpose: `serve()` raises `device_disabled` unless the
pairing is enabled, and `ProvisionWindow` hands out nothing because `pairing.accepts()` requires
it too — a disabled pairing can never deliver the credential, so an intermediate Start press
would be a dead end rather than a safeguard. Enablement is therefore not its own control
anywhere in this UI: Pair enables, Unpair (`revoke`) disables, and Start/Stop act on the
listener alone. The window is the thing that is time-boxed, and only an explicit press opens it.

The page fetches on mount and polls only while a provisioning window is open; it stops polling
when the window closes or the board appears, and then shows the paired-and-running panel. Do
not poll in any other state.

Do not add a generic `config` field for this, repurpose `/api/devices` (signed-in device
channels, a different concept), expose raw IPC to the browser, or teach the UI to read the
plugin's state files.

## States and frames

| Frame | State | What it must show |
| --- | --- | --- |
| `settings/cores3/desktop-list`, `phone-list` | — | One row appended to the existing Experimental list: title 语音硬件设备 / Voice hardware, summary 用支持语音对话的硬件设备和AI伙伴聊天 (owner's wording), chevron, no control. |
| `desktop-not-installed` | `installed: false` | The only state where a guide is the honest next step: install link plus `vibe device voicebox status`. No pairing form. |
| `desktop-pair`, `phone-pair` | installed, unpaired | MAC field, this computer's address (from `host_candidates`), who answers (from `bots`), one Pair button. The note says pairing opens a two-minute window — it does not describe board steps yet. |
| `desktop-waiting`, `phone-waiting` | provisioning window open | The OTA address with a copy button, the remaining time, and Cancel. The board instructions live here, where they are actionable. |
| `desktop-running` | paired, running | Device name + MAC + Running badge; who answers disabled with the reason; device address; Stop; Unpair pushed to the far right. |
| `desktop-stopped` | paired, stopped | Same panel with the picker enabled and Turn on in place of Stop. |

Error states are deliberately not frames: each failing call surfaces through the app's existing
toast/inline-error pattern, which implementation already owns. The one error worth designing
later is "the window closed and no board connected" — it should return to `desktop-pair` with
an inline notice, not a dead end.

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
