# Voice hardware listener restart restoration

## Background

The voice hardware listener is a child of the Avibe Runtime. A managed Runtime
upgrade correctly terminates that child, but the replacement Runtime currently
has no durable record of whether the Owner wanted the listener running and
therefore cannot restore it.

## Change contract

### Intended behavior

- A successful explicit listener start records `desired_running=true` for that
  hardware model.
- A successful explicit listener stop records `desired_running=false`.
- Disabling the experiment or uninstalling the shared voice codec records the
  listener as not desired after every listener has stopped successfully.
- UI startup restores a listener only when the experiment is enabled, the
  plugin and codec are installed, the pairing exists and is confirmed,
  `desired_running` is true, and the plugin reports no live listener.
- Restore failures are logged and never delay UI availability or abort startup.
- Existing plugin liveness checks remain authoritative, including their
  treatment of stale `serve.lock` files.

### Released-state compatibility

Released installations have no `desired_running` key, so old data cannot
represent an explicit stop. For a missing key, startup lazily records `true`
only after it observes an enabled, installed model with a confirmed pairing.
This favors continuity for an already commissioned voice device: before this
change a listener that the Owner started kept running until the Runtime exited,
and the upgrade-induced process loss is the state this repair addresses.
Unpaired and unconfirmed installations remain off. Once this version handles
an explicit Start or Stop, the stored value is authoritative and the legacy
default is never applied again.

The setting uses `state_meta`, so this is an additive key-value expansion and
requires no table migration. Unknown/corrupt values fail closed as false.

### Boundaries

- Host state and UI-server startup lifecycle only.
- No firmware, device protocol, pairing flow, user-facing copy, or listener
  liveness implementation changes.

## Validation

- Storage and route tests cover durable Start/Stop intent.
- Startup reconciliation tests cover restoration, legacy defaulting, explicit
  stop, unpaired/unconfirmed states, already-running state, and non-fatal start
  failure.
- An isolated Runtime restart probe uses disposable `HOME`, `AVIBE_HOME`, XDG,
  and temporary directories plus loopback-only test ports; it never touches the
  daily instance or port 8766.
