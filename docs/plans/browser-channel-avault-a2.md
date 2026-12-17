# Browser channel static key custody

Avibe issue #5722, item 1. Baselines: avault `ed02e5fea655` and Avibe `593e4fd70d`.

## Interface

Avibe launches the staged executable through its existing digest and size verifier, with a feature minimum of `0.1.20`, the existing machine-store selection and a sanitized environment. The one-shot process reads and writes bounded JSON over pipes. Calls share a bounded in-flight budget that is released only when the worker finishes. A missing, old, unverified or unauthorized helper, an unavailable machine root, a timeout or invalid output leaves the channel closed. Provision can create the machine root under the ordinary store policy. Respond loads an existing root.

| Command | Request | Result |
| --- | --- | --- |
| `avault browser-channel provision` | `pairing_epoch` | `public_key`, `sealed_key` |
| `avault browser-channel respond` | `pairing_epoch`, `public_key`, `sealed_key`, `flight1` | `flight2`, `receive_key`, `send_key` |

`pairing_epoch` is exactly 64 lowercase hexadecimal characters. Other fields use canonical unpadded base64url. The public key and each transport key are 32 bytes, the sealed key is 60 bytes, and each flight is 48 bytes. Avault wraps the fresh static key under an HKDF-SHA256 domain dedicated to this channel and pairing epoch. The fixed `Noise_NK_25519_AESGCM_SHA256` responder authenticates the empty first payload, rejects non-contributory DH and sends an empty second payload with a fresh ephemeral key. The prologue is `avibe.browser.v2`. Replaying a first flight in another stream produces a new response and different transport keys. Account authentication still requires the existing browser link challenge, proof and authorization. The pipe has no private-key output, raw DH, caller-selected suite or generic unseal operation.

## Pairing and registration

The pairing configuration writer records a retired epoch before publishing its replacement. Explicit reset records retirement under the same config lock even when the key file is missing or damaged. An older reset journal resumed after config was cleared also records its exact source fingerprint. The release switch, same-epoch retries, access Off, hostname changes and refused hosted unbinds do not retire an epoch. A durable retirement record gates both registration and use of an existing receipt. An attempted config restoration cannot bypass that record. Restoring the entire local state and config is outside the machine-rooted custody boundary.

The remote and loopback publishers share a dedicated registration lock across the paired PUT. They release the config lock before the helper call and the network call, then compare the request's full slot and scope again before applying its result. Each successful local receipt has an opaque identifier that survives an identical retry. `pairing_changed` and `key_version_conflict` invalidate the affected receipt and leave the encrypted key available for a new authority check. A fresh successful receipt gets a new identifier. A transient failure leaves a previously published receipt available. The Cloud request sends only the public key, version and the existing optional loopback port, authenticated by the established device credential. A PUT receipt does not prove possession or validate a stored ciphertext. Avault authenticates the ciphertext and checks the public key on each handshake.

Both listeners check the local registration before using a stream and before releasing queued tunnel bytes. They also check idle streams periodically and close them when retirement is observed. Abort consumes the handshake and clears cipher references and both queues. Controller admission, ticket attachment, holds and pending snapshot delivery use the same receipt identity and pairing state. Already released bytes cannot be recalled. Avault wipes the buffers it controls and uses the existing process memory hardening. Dependency internals and the Python transport have weaker memory lifetime guarantees than Rust-owned secret buffers.

## Development transition and publication

The account channel remains default off. An existing A1 development state stops registration until its operator confirms the ordinary reset and pairs again. This retires the old epoch and replaces the old file without importing or reading its private key. A normal upgrade with no A1 state continues on the existing pairing. A damaged slot stays closed independently of device reset. After the operator has confirmed retirement of the old pairing, they can remove only the damaged `state/browser-channel-key.json` from the instance data root in a local terminal and retry with the new pairing. They must preserve `state/browser-channel-retired/`. This repair does not restore the old registration or rotate a key on the same binding. A1 cannot parse an A2 state record.

1. Independently review both commits. Avault owns wrapping, fixed NK, the two commands and the known-answer fixture. Avibe owns the verified handoff, registration, retirement and stream admission. The fixture validates byte interoperability, refusal cases and synthetic store behavior.
2. Publish signed avault artifacts containing both commands. The Avibe release owner verifies the first actual compatible version and records the version and all six unpacked binary digests and sizes together. Synthetic test artifacts never enter the shipped digest table. Keep the channel off on any rollback target and retire old UI, controller and loopback processes before enabling it.
3. Verify the deployed Cloud registration contract, including `loopback_port` when it is advertised. The inspected `bad6c93c` source accepts only the two required fields. A branch with loopback support is not deployment evidence. Complete the remaining #5722 gates before enabling the release switch.
