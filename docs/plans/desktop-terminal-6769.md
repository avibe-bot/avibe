# Desktop terminal entry (#6769, item 4)

A packaged Mac installation exposes `vibe` to agents through a versioned tree,
but a fresh login shell has neither a stable command nor its directory on PATH.
The existing take-over trampoline already follows the active runtime pointer.

- [x] Exercise the post-readiness publication and uninstall paths in an isolated
  user home. The same command must work across tree replacement.
- [x] Publish the existing trampoline without replacing any launcher. Keep script
  take-over and its backups authoritative. Leave shell files untouched.
- [x] Show the same copyable PATH command in Diagnostics, Doctor and the docs.
  Verify that a stale launcher explains how to remove it or reinstall Desktop.
- [x] Check collisions, shell execution, and cleanup.
  Run runtime-host and packaging checks.
- [ ] Verify the PR gates.
