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

The device registry retirement transaction writes the registry binding and pairing epoch to `state_meta` together. Direct re-pairing commits the fence before publishing the new configuration. A confirmed reset records the epoch in its retirement phase and fills it in during legacy journal recovery while the source configuration is still available. A failed fence leaves the new configuration unpublished and the reset at its current phase. A same-epoch re-pair retires the predecessor registry without retiring the epoch. Access Off, rename, instance kind changes and refused hosted unbinds do not retire the epoch.

All browser admission checks look up the current registry binding and epoch by primary key. A retired key or a failed lookup closes admission. An existing slot from a different epoch can only be replaced once that previous epoch is recorded as retired. An older reset journal that already cleared the source configuration may only have a registry retirement row. It covers same-binding snapshots, including earlier hostnames. A snapshot from before a session rotation can name a registry binding the old reset never retired, so restoring that configuration can still allow the earlier pairing. This matches the existing device channel boundary. A reset under A2 also records the epoch and covers those snapshots. Restoring both SQLite and configuration is outside the machine-rooted custody boundary.

The remote and loopback publishers share a dedicated registration lock across the paired PUT. They release the config lock for helper and network calls. Installing a receipt requires the same slot and current admission for the requested scope. Each successful receipt has an opaque identifier that survives an identical retry. A 409 clears only the receipt for the exact request snapshot, including when local admission is temporarily suspended. A successful reply received during suspension clears the old receipt if the server binding differs and leaves the new receipt unpublished. The encrypted key remains available for a new authority check. A transient failure leaves a previously published receipt available. If clearing cannot be written, the call returns unavailable and the next registration retries against the authority. Other processes can still accept the old receipt for the local handshake until the clear is persisted. Account use still requires the Cloud binding and online authorization to agree.

The Cloud request sends only the public key, version and the existing optional loopback port, authenticated by the established device credential. A PUT receipt does not prove possession or validate a stored ciphertext. Avault authenticates the ciphertext and checks the public key on each handshake.

Both listeners check the local registration before using a stream and before releasing queued tunnel bytes. They also check idle streams periodically and close them when retirement is observed. Abort consumes the handshake and clears cipher references and both queues. Controller admission, ticket attachment, holds and pending snapshot delivery use the same receipt identity and pairing state. Already released bytes cannot be recalled. Avault wipes the buffers it controls and uses the existing process memory hardening. Dependency internals and the Python transport have weaker memory lifetime guarantees than Rust-owned secret buffers.

## Development transition and publication

The account channel remains default off. An existing A1 development slot stays closed until its operator confirms the ordinary reset and pairs again. The reset deletes the slot during artifact cleanup without parsing it. The same reset handles damaged slots and development slots left by the superseded file-marker implementation. File markers from that implementation are not migrated. A normal upgrade with no A1 state continues on the existing pairing.

1. Independently review both commits. Avault owns wrapping, fixed NK, the two commands and the known-answer fixture. Avibe owns the verified handoff, registration, retirement and stream admission. The fixture validates byte interoperability, refusal cases and synthetic store behavior.
2. Publish signed avault artifacts containing both commands. The Avibe release owner verifies the first actual compatible version and records the version and all six unpacked binary digests and sizes together. Synthetic test artifacts never enter the shipped digest table. Keep the channel off on any rollback target and retire old UI, controller and loopback processes before enabling it.
3. Verify the deployed Cloud registration contract, including `loopback_port` when it is advertised. The inspected `bad6c93c` source accepts only the two required fields. A branch with loopback support is not deployment evidence. Complete the remaining #5722 gates before enabling the release switch.
