# CoreS3 voice while realtime is unavailable

This slice follows the managed Session path from #6887. A whole-utterance time,
date, greeting or thanks request gets one localized local reply. Everything else
is admitted through the existing hardware Delivery; after the reservation lands,
the host says one named handoff without polling for an answer. A local reply
never writes a Session input or consumes a pending result. Recognition, the
one-envelope audio path and paired-listener proof are unchanged. This slice
introduces no voice command for opting into a same-turn wait.

Use the host's local clock for time and date; do not pretend to know where the
speaker is. Keep match rules exact so phrases like “hello, check the build” are
still handed off with their entire transcript. Use the current bound partner
name and the existing policy, never a name supplied in the utterance. A refused
or stale admission must not get a handoff acknowledgment.

Preserve no-speech handling, explicit result recovery and the receipt replay
rules. Accepted work remains in the bound Session and in Web on disconnect.
Existing firmware can play a pending result on a later wake; notification on
an idle link is a separate feature. Negotiated MCP controls from #6906 run before local replies and partner
submission. Old firmware skips MCP. Preserve #6903 short-clip diagnostics. Route v2 from backend
#616 is a separate follow-up; there are no new endpoints or frames here.

Acceptance: exercise the managed voice entry with real reservation and output
storage. Check zero new Deliveries for local answers, exactly one for a
compound instruction, no output polling on the handoff path, and no success
copy before commit. In the managed WSS/UDS integration, block the real partner
tool, observe the handoff, disconnect, and verify that the same result reaches
Web once. Recover the result separately with the current capture's receipt.
