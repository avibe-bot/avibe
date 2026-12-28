# Desktop terminal entry (#6769, item 4)

A packaged Mac installation exposes `vibe` to agents through a versioned tree,
but a fresh login shell has neither a stable command nor its directory on PATH.
The existing take-over trampoline already follows the active runtime pointer.

- [x] Exercise the post-readiness publication and uninstall paths in an isolated
  user home. A new zsh login must find the same command across tree replacement.
- [x] Publish the existing trampoline without replacing any launcher. Keep script
  take-over and its backups authoritative. Only add a marked, reversible PATH
  block for default zsh when the login PATH lacks the directory.
- [x] Check collisions, profile preservation, shell execution, and cleanup.
  Run runtime-host and packaging checks.
- [ ] Verify the PR gates.
