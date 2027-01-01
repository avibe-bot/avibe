# Talk to your partner through CoreS3

A paired CoreS3 can send your final transcript to its bound partner's main
conversation. The partner uses the same memory, Skills, tools and native
approval rules as that conversation in Avibe. The input is identified as
**Voice hardware**. Its reply appears in Web even if the audio connection
closes while the partner is working.

Use **Settings › Experimental › Voice hardware** to manage the connection
point and pairing. The managed Session path requires macOS or Linux, an
enabled partner using Vibey with a configured model, and the installed voice
codec. Recognition and synthesis use the host's configured cloud capability;
the realtime voice model is not used for this path. Existing CoreS3 firmware
and pairing data remain compatible.

## Device settings and status

On firmware that advertises the supported voice controls, requests such as
“声音大一点”, “屏幕暗一点”, “还有多少电” and “查看设备状态” operate on the
current paired device before any request reaches the partner. An unrecognized
request continues to the partner normally. Older firmware keeps its ordinary
Session routing.

Volume accepts 0–100 and brightness 10–100, with 15-point relative steps.
“静音” sets volume to zero, so its confirmation is inaudible. The board
restores zero volume to 10 on reboot. Unsupported controls and an unconfirmed
device response produce a local explanation; they do not submit partner work.
The device exchange shares a 1.2-second limit within the capture budget.

These local confirmations use the current capture's normal playback and
matching start/drain receipts. They create no partner Delivery, Web message
or separate managed history, and cannot settle an earlier partner reply.
Device status replies expose only the fixed status summary, not raw tool
responses or Wi-Fi names. The released host's legacy history is unchanged.

## Replies and longer work

Wake the device and speak. Simple requests for the current time or today's date, a
short greeting, or thanks can be answered on the spot without entering the
conversation. Time and date are local to the machine running Avibe.
Ask “What's today's date?” for the local date. “What's the date?” goes to
the partner so it can refer to something you just discussed.

For work or other questions, Avibe hands your words to the bound partner.
When an ordinary request is accepted, the device says
“I'll ask Vibey to handle it.” Work continues after a disconnect. A later
utterance can steer that work as usual. To hear a result when it's ready,
say “read the previous result” the next time the device listens.

A standalone farewell such as “bye” ends the exchange quietly. When the
device supports staying connected in standby, it can wake again on the
same connection and still receive eligible results from earlier requests.
Older links close. If you say
only “never mind”, “不用了”, “没事了”, “没啥了”, or “没什么了”, Avibe passes
your original words to the partner and skips the spoken acknowledgment for
that handoff. Any later reply follows the usual playback rules. Saying one
of these phrases does not guarantee that earlier work stops.

Avibe can keep a small local copy of fixed handoff, retry and completion audio.
Before replaying it, Avibe checks the current voice and access with the cloud.
This can save synthesis time, but still requires a connection. Your questions,
partner replies and device control results are never part of this cache.

Each capture gets one audio envelope, with at most two complete sentences
and 120 characters total. Avibe does not cut off an answer's final number,
negation or outcome to make it fit. Replies that cannot fit safely remain
available in Web. One playback envelope has a 30-second audio limit and a
40-second playback deadline.

An answer that exceeds the audio limit stays in Web and no longer blocks
newer pending answers. Editing that answer makes the new version eligible
again. Temporary provider failures or lost receipts keep the answer eligible
for a later attempt.

A fresh question takes precedence over an earlier answer. Neither a local
reply nor a handoff acknowledgment consumes an earlier result.

After the device listens again, silence can select an eligible earlier
result. You can also say exactly **“read the previous result”** or
**“读一下之前的结果”**. These two commands retrieve a pending result without
submitting another question. English capitalization, whitespace and final
sentence punctuation do not matter. Other questions about a previous result
go to the partner normally. An explicit command with nothing pending receives
a short “no result waiting” response; silence with nothing pending ends the
audio connection.

On the managed idle connection, a recent result can be spoken proactively
during the day if it fits in one complete sentence of up to 12 spoken
characters in Chinese or mixed Chinese and English, or 55 in English,
counting spaces and punctuation. A completion notice leaves the result
pending so you can still ask to hear it.

Only the device's matching final `drained` receipt confirms the whole
envelope. A disconnect or lost receipt can cause the whole answer to repeat
after reconnecting. Playback finishes before another capture starts; spoken
interruption is not supported. Unintelligible speech can receive one retry
cue per conversation, followed by another listen only after that cue drains.

## Timing and connection loss

Recognition and durable submission share 24 seconds from acknowledged
capture stop. When a local reply or spoken acknowledgment is due, Avibe
prepares it without waiting for the partner. The existing processing budget
leaves time for synthesis and encoding before second 40. If audio cannot start
in time, the connection closes. Work already accepted into the partner's
conversation continues.

A normal device WebSocket reconnect within the same managed listener can
recover unconfirmed playback. Restarting Avibe or its Controller, upgrading
or downgrading, stopping and starting the listener, and changing the partner
end that playback eligibility. Earlier work and replies remain in Web;
they are not automatically spoken, announced or counted as pending after
such a restart. The next natural wake can submit new work without reopening
Settings. A crashed listener is not automatically restarted in a loop.

Within a managed launch, the replay window holds at most 128 requests. New
questions still enter the conversation when it is full; the oldest item not
currently playing becomes Web-only, without an extra notice or badge. Its
durable request and reply are retained, and retrying that same request does
not restore replay eligibility. One wake separately permits at most 128
captures; the next wake starts a new count, also on a connection that stays
open between wakes.

Avibe restores an enabled connection point with saved running intent at
Controller startup, without delaying the other Avibe connections. A confirmed
failed start reports that it is not running while retaining the intent for a
later explicit attempt or normal restart. If Settings cannot confirm the
outcome, it refreshes the status; check that status before trying again.
Unverified old listeners are never treated as ready for Session work.
When voice hardware is off, startup does not attempt to launch it. Optional
hardware startup cannot keep the other Avibe connections from closing.

## Authority and privacy

Anyone within speaking range of the paired device can submit requests to the
partner with the Owner's authority; pairing identifies the device, not the
speaker. Bystanders and
recordings can provide input, and people near the speaker can hear replies.
The supported policy is `can_act`, with no extra category-specific voice
confirmation. A clear answer to a specific question from the partner can
satisfy its conversational confirmation convention. Voice cannot substitute
for Vault, passkey, browser or other native approvals.

The Controller accepts Session input only from its own managed listener,
matched to the actual Unix socket peer, current process and active lease.
It resolves the current confirmed pairing and target itself. A general local
IPC credential, a supplied device identifier or a wakeword is insufficient;
missing and stale bindings do not select a default partner. This is an
application boundary, not isolation from a process able to inspect or replace
the listener.

Starting the connection point through Settings also requires the current
UI process's recorded runtime identity. Other local callers cannot start it
with a general IPC credential. This check does not isolate the runtime from
a same-user process able to rewrite its files.

Unpairing, changing the target or switching voice hardware off fences new
input and pending playback. Accepted work still belongs to its original
conversation. Only attributable committed replies can be spoken: an
unaddressed reply to a Turn containing unrelated Web input is withheld.

Read conversation history through ordinary Avibe Web with its existing
access controls. The managed voice mode does not expose a separate hardware
history reader or create another private transcript. The older host's
isolated `history` operation applies only to its legacy voice mode.

## Verification limits

Automated tests use isolated data, actual child listeners, Unix IPC,
signed paired WebSockets and codec conversion. The Session test runs the
real Vibey tool loop with scripted providers and a harmless test tool, then
checks the committed reply through the Web API after disconnect. It does
not establish physical microphone quality, speaker timing or live cloud
latency. Native Windows listener support is not provided.
