# macOS managed file selection (#7545)

Chrome attaches a client Open sheet to the requesting window and uses a separate Apple service for the panel. The exact AX ancestry and the remote child’s CG window ownership bind both halves to the original window, even when two pickers overlap and share a service PID.

The driver will expose that proof as passive dialog evidence. The managed `select_file` tool will re-prove it, authenticate the live Apple service, check a one-operation private lease and file identity, and run the bounded Go To → selection verification → Open transaction under the desktop coordinator. Commit can only produce `handoff_unverified`; application readback, path settings, audit, and lease publication/revocation are in the separate Controller change. The driver owns pre-commit same-panel cleanup and reports uncertainty after an ambiguous commit or focus loss.

The shell negotiates `mac-file-picker-v1` as an additive capability over `mac-desktop-control-v2`. Previously accepted profile files and the Windows inventory retain their original bytes and names. A missing or revoked lease prevents native input, including when only the driver PR is present.

Validation covers proof and transaction invariants, the actual hosted tool inventory against its pin, old and new profile negotiation, and the genuine Open picker in an isolated Chrome for Testing profile. Combined acceptance uses the Controller's real lease and a non-ASCII fixture file, with application readback from the original HTML input.
