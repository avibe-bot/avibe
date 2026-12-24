# Controller IPC: same check as on Windows

Keep the Unix socket, its private mode and `VIBE_INTERNAL_DISPATCH_SOCKET`.
Publish a fresh bearer and instance ID with each listener, in an owner-only
`<socket>.ipc/endpoint.json`. Replace it atomically before readiness; retire
only the owning generation. The directory travels with the socket, even when
it is on a different volume from the Avibe home. Windows keeps its TCP format.

Use the same check as on Windows for HTTP and streams, including health.
Resolve on each new request or reconnect, check the response instance and
keep current service-unavailable and unknown-outcome handling. Never replay
an ambiguous submission. The stdlib CLI shares discovery with the Python
client. The Node clients use their existing private bootstrap. Device voice
keeps its named host operation.

## Callers of earlier versions

- A verified Unix socket without a descriptor supports a controller of an
  earlier version. Invalid descriptors are not absent ones.
- Only an absent Authorization header on a Unix connection can use the
  bridge. Require the owner's peer uid. Match the resolved executable's
  filename against `python*` or `node*`; an unavailable executable identity
  with a verified owner uid also qualifies. This identifies a runtime, not
  the script or version it runs. Windows does not use this bridge.
- Consider removal no earlier than the second stable release after this
  ships, only with evidence that no earlier callers survive or launch on
  supported upgrade paths, including skipped releases. Prove a cold cut
  and the installed client versions, not just elapsed time or a restart.
  Replace the pinned earlier Python workload in the RC performance harness
  through its own baseline change before retiring the bridge.

## Verification

Exercise both transports, missing versus invalid credentials, both upgrade
orders, descriptor replacement and stream reconnection. Existing TCP tests
cannot detect a Unix client that omits the header; check real requests at
the fast CLI, Node and device boundaries. Check a Turn calling the CLI across
renewal, compare cold `vibe who` and run the ordinary Agent commands with
isolated state on macOS and Linux.
