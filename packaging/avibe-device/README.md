# Vibey LAN device plugin

`avibe-device` is an optional process for a CoreS3 bound to an Avibe partner.
With a current host, the Controller manages the listener and submits voice
input into that partner's real Session, including its normal tools and Web
replies. Closing audio does not cancel accepted work. This package ships inside
Avibe (the avibe-os wheel and the Desktop Runtime) but does nothing until the
Owner turns voice hardware on and installs it in **Settings › Experimental ›
Voice hardware**. It does not run an Avachan Core service.

The installed host must include the `device.voice` private IPC interface.
The plugin supports macOS/Linux owner-only Unix IPC; it does not load the
Windows control descriptor or acquire its broad host bearer credential.
The plugin only calls the host's named voice operations, never reads host
configuration, and never receives cloud credentials. Voice needs `libopus`,
loaded only from the copy Avibe verified (`core/voice_codec_runtime.py`): Desktop
on macOS ships it signed inside its Runtime, and installing only turns it on;
Linux and CLI installs download it from a pinned release asset (sha256 and size
checked, placed atomically). It is never searched for on the system.

The host provides the lazy `vibe device voicebox` entry.

The current managed flow is documented in
[CoreS3 voice](../../docs/cores3-voice.md). It uses existing recognition and
synthesis, one short envelope per capture, and matching drain receipts.
`SESSION_BINDING_VERSION=1` negotiates the managed launch capability
independently of management `API_VERSION=2`. The listener negotiates
`device_voice_session_v1` before sending binding fields; a released host's
`device_voice_chat_v2` retains its isolated behavior. A current host never
falls back to isolated chat when managed identity or binding verification
fails. Direct legacy `serve` or `serve-v2` is not a substitute for a
Controller-managed Session listener.

## Listener diagnostics (code pairing)

In the instance's voicebox state directory, `plugin.log` records UTC timestamps, listener PIDs,
start/ready events, stop requests (settings, experiment switch, uninstall or CLI), handled signals,
and the detached child's exit code. A source names the operation, not a person. Child stderr is
continuously drained; only known diagnostic labels from the last 2 KiB are retained. Other text is
redacted, not copied. The owner-only log is bounded to 128 KiB. It contains no listener addresses,
requests, pairing codes or credentials. Logging does not restart a listener. Exit records require
its parent to still be running; an abrupt shutdown can leave an incomplete timeline.

Each turn records content-free latency milestones in milliseconds from the acknowledged
capture stop: `first_text_ms`, `first_sentence_ms`, `first_audio_ms` (first Cloud audio bytes; synthesis includes the WAV header), `first_audio_ready_ms` (complete WAV available),
`first_audio_validated_ms` (plugin conversion complete), `playback_started_ms`,
`first_frame_ms` (first Opus send), `realtime_response_ms` (complete realtime response),
and `answer_complete_ms`. Missing milestones were not reported before the turn ended. These measure transport and processing, not physical audible sound.
For realtime, `first_text_ms` means the response transcript arrived, not provider
first-token latency; `realtime_fallback=1` marks a fallback attempt. Phase intervals
overlap work: `answer_ms` ends when the first sentence is available,
`tts_ms` when its audio is ready, and `playback_ms` includes later sentence waits.

For managed voice failures, look at `host_reason` in a `turn` or `notify` record.
`voice_not_configured` means recognition or synthesis is not set up for this Avibe.
`voice_quota_exhausted` means the voice quota for this month is used up. Other
upstream failures stay generic. These are host diagnostics, not messages on the
board. A failed background announcement does not mark the result as heard.

## Managed local controls

Managed Session mode also supports the negotiated local controls described
below, using the same connection-local helper before partner submission.
It validates transcription against the current managed conversation/capture
and creates only an in-memory playback envelope for the confirmation.
It creates no partner Delivery or persistent control history; muted
confirmations are therefore inaudible and are not recorded in managed Web
history. Local envelopes use the same matching start/drain receipt checks as
partner replies. Unmatched speech and older firmware retain Session routing.

## Released-host spoken responses

This section describes the compatibility path selected by an older host's
`device_voice_chat_v2` policy. It does not describe managed Session execution.

On paired boards with both `features.mcp: true` and integer `features.avibe_voice_mcp: 1`,
and a host advertising `device_control: true` at conversation open, Avibe transcribes first. Say “声音大一点”, “音量调到 60”, “屏幕暗一点”, “还有多少电”
or “查看设备状态”. Relative changes use 15 points. Volume accepts 0–100 and brightness
accepts 10–100. “静音” sets volume to zero, so the confirmation appears in history
but is inaudible. The board restores zero volume to 10 on reboot. Brightness below
10 and theme changes get a local explanation without a device write.
Commands run on the current device before playback, with a shared 1.2-second limit.
The device voice history stores the command and spoken response separately from Bot
context. Other requests use the text chat
and speech path. An older board advertising only `mcp` keeps its existing routing.

By default a completed recording first goes to a host-owned Cloud WebSocket. The Cloud fixes
its realtime model, voice, routing instructions and sole internal function,
`ask_vibey`. Returned PCM is sent to the shared player in 600-ms segments as it
arrives; a shorter final segment is sent at response completion. Playback starts
before the complete response and does not wait for the input transcript. Ordinary audio relies on the
model's instructions and does not pass through the text synthesis filter.

A consultation plays the realtime transition first, then speaks the projected
original Vibey answer through the existing synthesis endpoint. A function-only
handoff receives a synthesized localized transition first. If a late input
transcript explicitly names Vibey and the model omitted consultation, the host
appends a transition and consultation after the direct reply. This is recorded
as a post-response handoff. The realtime session retains conversation context;
the original consultation answer is saved to it without generating new speech.
A failed context update closes that socket while the obtained answer keeps playing.

Realtime errors discard pending segments and run the existing recognition, answer
and synthesis path once using the saved recording. Already started complete segments
may finish; aborting or disconnecting cancels the work without starting fallback.
All segments share the same ordered WAV-to-Opus player and playback receipt.

Vibey can begin a complete plain sentence while the rest of its answer is generated.
Each sentence uses the existing Cloud synthesis endpoint and waits for its entire WAV
to pass validation. Structured text still waits for the final answer's speech filter.
The projected Vibey answer stays within two sentences and 120 characters, with one playback start
and one final drain. A sentence exceeding the remaining 30-second audio budget is
refused whole instead of truncated. No firmware update is required by this protocol.

If a later sentence, model result or connection fails, the conversation closes; an
already spoken sentence cannot be recalled. Failed synthesis is never partially played
or retried. A failure may interrupt preceding playback. Capture resumes only after a
successful final drain. Device voice still cannot execute tools or authorize actions.

## Legacy CLI lifecycle

These commands manage the original bearer pairing with a released compatible
host. Current Session pairing uses the code-pairing Settings flow below.

Pairing and diagnostics work without cloud pairing. Pairing uses local host
authority and creates a **device-only** credential. It starts disabled and
writes the credential to the explicitly named, owner-only provisioning file,
not to stdout. The plugin's durable record contains only its hash.

```sh
avibe-device --state-dir /path/to/device-state pair \
  --device-id 'aa:bb:cc:dd:ee:ff' --name 'Vibey' \
  --websocket-url 'ws://192.168.1.10:8765/device/ws' \
  --provision-file /private/path/vibey-provision.json
avibe-device --state-dir /path/to/device-state status
avibe-device --state-dir /path/to/device-state doctor
avibe-device --state-dir /path/to/device-state enable
avibe-device --state-dir /path/to/device-state serve \
  --bind 192.168.1.10 --port 8765 \
  --provision-file /private/path/vibey-provision.json --provision-seconds 120
```

Replace the example device ID with the board's **Wi-Fi STA MAC**, exactly
lowercase and colon-separated. Use a concrete LAN address; wildcard/public binds
are refused. In the board's Wi-Fi setup page, set **Custom OTA URL** to
`http://192.168.1.10:8765/device/ota` before starting its connection check.
This firmware page writes `ota_url`; installing the plugin alone does not change
the board. Device configuration and flashing remain separate operator actions.
Pairing validates this local listener's capabilities before writing state:
use `ws://` with a concrete private IPv4 address and valid port. `wss://`, hostnames, IPv6,
wildcard/public addresses, credentials, query strings and fragments are refused.
This LAN plugin does not terminate TLS.

Pairing publishes the private provisioning file before committing the device
record. If writing fails or the process exits partway through, rerun the same
`pair` command after fixing the filesystem problem: the next state operation
cleans up an uncommitted attempt, or recognizes an already complete pair.
Existing unrelated files and pairings are never overwritten. State changes
and authentication reads share a process-safe lock, so concurrent enable and
revoke commands cannot restore a revoked token.

The explicit `serve --provision-file` option opens a 120-second window (at most
300 seconds) on the **same plugin port**. `POST /device/ota` checks `Device-Id`
against the currently enabled pairing and returns only
`{"websocket":{"url":"ws://192.168.1.10:8765/device/ws","token":"<device-only token>","version":2}}`.
The existing file must be an owner-private regular file whose token matches
this pairing and whose WebSocket address matches this listener. No MQTT,
activation or firmware-update response is served. No cloud or host credential
is read or returned. The board uses this response for its authenticated
WebSocket connection; no token needs to be pasted into its setup page.

Missing/other device IDs and disabled/revoked pairings are refused. A request
without Authorization requires the open bootstrap window; retries are allowed
within it because a response can be lost. Expiry closes credential delivery;
it does not revoke the paired WebSocket token or interrupt a conversation.
Stopping the plugin also closes the window, and a normal later `serve` without
the option leaves it closed.

After pairing, the firmware keeps its device token and sends
`Authorization: Bearer <device token>` on each OTA check, including after a
power cycle. Matching the enabled device ID and token returns only
`{"websocket":{"url":"ws://192.168.1.10:8765/device/ws","version":2}}`,
using the actual listener address. It **does not return the token**; the
firmware retains its existing one. This path works without a provisioning
file/window, including after the plugin restarts. An incorrect or empty
Authorization header is rejected without falling back to bootstrap. Five
failed bearer checks from one peer impose a 60-second discovery cooldown.
Revoke invalidates both WebSocket access and authenticated discovery.

Keep the private artifact only for an explicitly authorized fresh setup, such
as after clearing the board's saved token; after revoke, remove it and create a
fresh pair/file. Normal device power cycles no longer require reopening a window.
If the board still stores a revoked token, clear that credential through a
separately authorized device setup before initial bootstrap; an old Bearer
cannot use the new window.

This is trusted-LAN provisioning: a MAC address is **not proof of possession**
and another LAN peer that knows it could fetch the device token during the
explicit window. Keep the LAN trusted and the window short; the plugin does
not add TLS termination. The plugin uses its own port, so an existing Avachan
service need not be stopped. Reserve the host's LAN address or update both the
private provisioning file's URL and the board's Custom OTA URL when it changes.

In a second local shell, `stop` or `disable` ends the listener and its current
connection within the bounded shutdown path while preserving pairing and alias.
`revoke` also removes the pairing and invalidates the device token. SIGINT or
SIGTERM disposes the running process without changing its enabled preference.
After `enable`, explicitly run `serve` again. There is no hidden daemon,
autostart integration, automatic host restart, subscription, or durable speech
outbox. `status` describes the configured pairing; `doctor` reads the pairing
snapshot and checks the codec and host target availability without repairing
pairing state or requesting managed Session status. TTS availability is authoritative only when
the cloud accepts a synthesis request, not inferred from an ASR-ready flag.
Each listener is bound to a lifecycle generation. Even an immediate
`stop`/`disable` followed by `enable` invalidates the old listener, connections
and provisioning window; enabling only changes the preference for a new serve.
Lifecycle commands reach the running listener through its private control
socket. It cancels and joins all connection and HTTP writer tasks, cleans up
its host conversation, then commits the new generation. A stopped listener
cannot initiate later work. If the listener does not acknowledge within 12
seconds, the CLI verifies its PID and creation time, terminates only that plugin
process, and confirms exit before changing state. The state directory and
control socket are owner-only; keep the directory path short enough for the
platform Unix socket limit (104 bytes on macOS).

## Code pairing (capability v2)

The approved pairing path for current CoreS3 firmware. The instance Owner turns on the
connection point in Avibe Settings (the host runs `serve-v2 --bind <private-ipv4> --port 8766`
in this instance's private state directory), copies the shown address
`https://<ip>:<port>/device/v2#<fingerprint>` into the device's setup page, and types the six
digits the device then shows. The listener speaks only TLS with this instance's own service key
(`service-key.pem`, created once, 0600); the device pins that key. The device's own P-256 key is
the binding: no bearer exists, every request is signed with a strictly increasing counter, and
a binding exists only for the key whose code the Owner typed (an unpaired device simply asks for
a new code). Codes are single-use, rotate every five minutes, are attempt-limited, and exist in
plaintext only in the listener's memory. If the pairing directory's state and key no longer
match (a file was deleted or replaced), everything refuses until the Owner presses Reset pairing
in Settings. Restoring a backup of that directory restores the pairing it recorded: afterwards,
review the paired device in Settings and Unpair it if needed.

Owner management calls `avibe_device.v2_service` (`status`, `stop`, `bind`,
`target`, `unpair`, `reset`) after verifying instance-Owner admission; results
never include keys, counters or codes. The current Controller launches the
fixed program through `launch` and verifies its own child and lease.
The released `start` API remains for older hosts. Current manual Start records
intent in Settings, then requests the same Controller ensure path used by
startup restore. Only startup can cooperatively replace a verified old
listener; ordinary ensure never adopts or takes over a listener.
`avibe-device --state-dir <dir> v2-status` and `stop-v2` are the CLI views. Contract and evidence:
[`docs/plans/voicebox-pairing-v2.md`](../../docs/plans/voicebox-pairing-v2.md).

## Managed pairing window (optional capability v1)

The original `pair`, `serve --provision-file`, and `status` commands are unchanged. For settings integrations, `window-status` reports `{version: 1, attempt: null | {...}}`. A wheel without this capability cannot be used to infer or cancel a window. A legacy pairing has no attempt metadata and no inferred connection status.

`pair-window --device-id <MAC> --bot <handle> --bind <private-ipv4> --port <port>` is a **foreground listener**. Start it only after an explicit pairing request, in the chosen plugin state directory. It refuses an existing pairing. The plugin keeps the fresh bootstrap secret only in memory, opens a 120-second window when its own endpoint is listening, and does not widen the trusted-LAN device authorization rules. On the board, set the OTA address, restart and wake it once to confirm the connection. The plugin cannot erase an old token stored on a board.

`window-status` exposes only the attempt ID, open flag, expiry (Unix seconds while open), confirmation time, and bound host/port. `close-window --attempt-id <observed-id>` closes only that window. Cancellation or timeout before any possible delivery discards the unused pairing; once delivery was possible the binding remains, including when the response was lost. An authenticated WebSocket upgrade or authenticated OTA recheck confirms use of the current credential, not possession of a particular physical board or durable device storage. Confirmation may arrive later. A closed window without confirmation means **connection not confirmed**, not pairing failure. A crashed listener never resumes its window; use an explicit conditional close to discard a demonstrably unoffered attempt, or an explicit Unpair (`revoke`) to remove a retained binding. After possible delivery the existing listener can continue to serve the paired device; ending the window is not a Stop or Unpair.

## Legacy conversation target

The following CLI and isolated-context behavior applies to released hosts.
Current managed Session targets are selected in Settings and validated from
the confirmed binding on every effect boundary; no missing-target fallback
is allowed.

Pairing stores a Bot handle in the local device record. `pair --bot <handle>`
sets it; omitting the option selects `main` (Vibey). Existing records without
this field also select `main`. Pairing remains an offline operation; `doctor`
validates the chosen target through the local host without needing ASR or TTS.
A target error includes a specific `device_target_*` code and a repair hint.
Every new conversation repeats the host validation and never selects a fallback.

To change an existing pairing without rotating its device credential:

```sh
vibe device voicebox stop
vibe device voicebox target --bot main
vibe device voicebox doctor
vibe device voicebox enable
# Run serve explicitly with your LAN address and port.
```

Use the same `--state-dir` before the command if the pair uses a custom directory.
`target` validates an enabled Bot using the Vibey backend and a configured model;
it refuses changes while the listener is running. The setting is CLI-only:
this optional CoreS3 process has no settings page and does not use the general
phone/desktop device-management UI. No real device connection is needed to
change or validate the setting.

The voice prompt uses the chosen Bot's display name; consultations use its model. Its speaking
style is built in: natural concise Chinese, answer first, one or two sentences.
It does not load the Bot's role prompt, Web history, session context or files.
Selecting `main` confers no extra authority; speech remains chat-only.

Internal compatibility names remain unchanged: the `littlevibey-device-plugin.md`
plan, the `littlevibey-wire-v1.md`
document, `littlevibey-wire-v1.json` fixture, `xiaowai-xiaowai`, `hi-xiaowai` and
`xiaowai-tongxue` wake IDs, `avachan-core-s3` board ID, and `avibe_voice` v1 /
route revision 4 fields. Wake IDs select this device conversation; they do not
select a Bot. Hardware display names and existing pairing aliases are preserved.

## Released-host conversation and failure behavior

The firmware must negotiate local voice v1 and wake route revision 4, as in
[`littlevibey-wire-v1.md`](../../docs/plans/littlevibey-wire-v1.md).
The accepted wake IDs are `xiaowai-xiaowai`, `hi-xiaowai`, and
`xiaowai-tongxue`. Older firmware is refused.

One wake starts capture. The host-controlled capture gate supplies each
utterance a fresh UUID. The plugin performs bounded energy endpoint detection,
sends `listen/stop`, and waits for the board to acknowledge capture is closed.
Realtime, fallback recognition, isolated Bot text generation, and TTS share a
40-second processing budget inside the firmware watchdog. The realtime transport
has a 10-second deadline; consultation uses the remaining processing budget.
Playback has its existing separate 40-second limit. A missing cloud capability closes
only that conversation; pairing and ordinary Avibe chat remain available.
The next wake can retry after the dependency returns, without restarting Avibe.

The host mints a conversation identity and binds each synchronous answer to
its request ID. Context contains only this device's current conversation. The
realtime session retains up to four recent exchanges until its socket closes; the isolated Vibey
provider prompt retains at most eight exchanges. Shared Web/IM history is not read or
updated. Version 2 owner-private voice records retain input transcripts, original
Vibey text, generated segment transcripts, route/handoff/fallback metadata and
confirmed playback. A final drain confirms the listed complete segments. Partial
realtime playback has no word-aligned transcript: its `spoken_transcript` remains
null and `spoken_transcript_complete` is false, while `confirmed_spoken_text`
retains any known complete synthesized sentences. Interrupted playback has
unknown acoustic coverage. Version 1 records remain readable. Inspect
those locally with `vibe device voicebox history`, then
`vibe device voicebox history --conversation-id <id>`.

This surface can only chat and suggest. The realtime frontend has one fixed
internal consultation function. The consulted Bot uses existing protocol adapters
with an empty tool surface and no executable Agent loop,
native hosted declarations, MCP, terminal/files, Vault, delegation or jobs.
Tool-call responses are rejected at the host boundary. A work request must be
sent as a new, specific request in signed-in Avibe Web; saying “confirm” to the
device grants no authority. Normal Web turns keep their existing permissions.

Up to two short complete sentences are spoken. Inline code and unfinished
fragments are removed; an answer without a suitable complete sentence is withheld.
No extra summarizer is introduced. Transcripts are never resumed as work after
a restart, and duplicate or previous-connection requests are rejected.

Cloud PCM16 mono WAV at 24 kHz is resampled and encoded to Opus at 16 kHz,
60 ms per packet. Audio begins only after matching `playback/started`, and is
paced at real time, with a 40-second maximum to leave watchdog margin. Sending the last packet is not playback completion.
Only matching `playback/drained` with the negotiated boundary and tail guard
allows the next capture, after an additional 200 ms settling interval.
This is half duplex. It does not support spoken barge-in.

A recognized whole-utterance farewell (such as “先不聊了”) ends the conversation.
If transcription comes first, the farewell produces no reply. A negotiated
idle link returns to standby on the same connection after the matching
`conversation/end` acknowledgment; other links close.
Legacy realtime recognizes it only at final transcription, after audio may
already have played. Configured inactivity (default 20 seconds, maximum 25),
a socket loss, malformed control, overflow, failed dependency or mismatched
receipt also closes the connection and discards pending speech. A new
connection begins idle with new identities; there is no replay. The initial
VAD threshold and settling interval require later acoustic validation on a
real device.

## Validation

Current managed behavior is covered by `tests/test_device_listener.py`,
`tests/test_device_session_e2e.py`, `tests/test_device_session_receipts.py`
and `tests/test_device_slow_budget.py`. Listener identity is real in the
process/IPC tests; receipt-owner tests explicitly double that boundary.
The E2E uses the actual shared Delivery and Vibey tool loop with scripted
providers, not a live account or physical device. The suites described below
also retain released-host compatibility and codec/wire checks.

`tests/test_device_voice.py` and `tests/test_device_chat.py` use isolated HOME/state,
real loopback WebSockets, the production FastAPI Unix IPC server, real Opus/WAV
conversion, and real model protocol parsing. Cloud/model responses and Model Hub
route selection are synthetic. They exercise two contextual turns after one wake,
spoken exit, unrelated Web admission, private pair/revoke/disable, invalid/duplicate
receipts, own-mic input during playback, disconnection, legacy negotiation,
inactivity and repeated lifecycle disposal. An owned child-process crash leaves
ordinary host chat available.

The two-turn test first obtains its WebSocket URL/token through the real local
OTA response. Separate HTTP tests cover exact device identity, retries, expiry,
disable/revoke, listener stop/restart with no reopened window, private-file
validation and absence of extra response fields or leaked credentials.
Authenticated rediscovery survives window expiry and plugin restart without
returning a token; tests also cover old-token rejection, no invalid-bearer
fallback, bounded cooldown and an untrusted Host header.

`tests/test_device_pairing.py` exercises concurrent mutations across processes,
write/flush/fsync failures, process death at each pairing publication boundary,
and retry without manual state repair. A paused real serve process verifies
that stop/disable followed immediately by enable cannot revive an old scope.
`tests/test_device_scope.py` adds real WebSocket interleavings across handshake,
wake, host operations and playback using production Host and a real Unix HTTP
endpoint. Lost open responses and library writer tasks are explicit cases.
`tests/device_transport_probe.py` additionally checks writer cancellation and
state publication on supported Python 3.10/3.11 interpreters.

Adversarial model responses try terminal, files, Vault, MCP, delegation, background
and hosted tools without creating effects or Runs. Duplicate/restart requests,
old records and unsupported configurations fail closed. Real ASGI tests cover
cancellation of ASR/TTS and model work when the plugin disconnects.

Codec tests install this machine's `libopus` through the production installer
(`tests/fixtures/voice_codec.py`) and skip without one; host chat/authority
tests run in the ordinary suite. No live keys, shared endpoint, real Bot conversation,
service restart, device provisioning, flashing or deployment is part of these tests.

Speech endpointing now requires eight quiet 60 ms frames (480 ms). This saves
240 ms against the previous 720 ms threshold. A pause of 420 ms can resume within
the same utterance; a pause reaching 480 ms ends it. Natural hesitation and noisy
room behavior still need microphone acceptance on the device.
