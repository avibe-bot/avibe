# Codex Direct follows the local CLI

A relay with no first-party login used only the public fallback, so newly installed models could stay missing. The Direct picker should show the last valid, non-empty `codex debug models` list for the local configuration. It describes the CLI, not an entitlement check against the provider.

- Reuse the existing background refresh and per-setup snapshots. Keep picker reads local, user removals independent, and the public fallback until first success. Keep Hub, model selection, and other backends unchanged.
- Bind reads and publication to Codex home, configuration, stable credentials and provider environment. A changed setup must not inherit the old answer; OAuth renewal and CLI upgrades must not discard a good list.
- Follow additions and withdrawals together, even if the CLI silently returned its bundled list. Reject malformed, failed and filtered-empty answers. Show declared effort levels, including Persistent, without extending protocol defaults.

Validation: the existing first-party fixture cannot reproduce the skipped relay probe, the subset guard rejecting replacements, or stale menus after a header/profile change. Exercise these through the background writer and picker, verify the vocabulary mirrors and defaults, and check `turn/start` against a real CLI and a loopback-only Responses fixture.
