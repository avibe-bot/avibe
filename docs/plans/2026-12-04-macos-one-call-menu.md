# macOS one-call application menu commands

## Change contract

Enable the existing `invoke_menu` tool only in the new macOS Computer Use surface. A caller supplies the exact process/window and a localized title path. The driver makes that window key, resolves the live menu path, performs its native accessibility action, and attempts to restore the previous foreground/key window within the same invocation.

This partially addresses #3931. Previously delivered dialog diagnostics and Dock guidance remain. Right-click menu selection is deferred pending a separate preflight; existing click, keyboard, text, wheel, popup and foreground behavior is unchanged. The earlier multi-call menu-authority proposal is not included.

## Native boundary

- Reuse the existing exact-window activation and stable readiness checks. Before each menu action, recheck current menu-bar identity and exact target readiness after the path/state/action reads.
- Resolve only the target application's current native menu bar. Exclude the first raw menu-bar child by native identity, before transparent submenu traversal; exclude extras/status menu ownership.
- Require complete, typed and bounded relationship reads, one exact title match, and readable enabled evidence. A non-final node must positively expose a submenu before navigation. An AXPress action alone is not submenu evidence.
- Refuse unknown/lazy branch structure and leaf commands with remaining path segments before that node acts. Preserve exact matching and the original action preference after proof. No pixel/key fallback or automatic retry.
- Return the failing depth, bounded available titles and completeness/native diagnostics. Preserve uncertainty about any preceding preparation/navigation/command effect.
- Add macOS invoke_menu to the existing desktop coordinator classification. Keep the existing 29 tool memberships and Windows classification unchanged; retain the R1 authorization category shared with click. Route only new Mac invoke_menu through the existing desktop_input resource adapter and self-process protection. Describe its effective foreground delivery truthfully; the baseline matcher does not enforce delivery_mode_ceiling, and this change adds no such rule.

## Surface and compatibility

The new macOS policy/snapshot advertises the original 29 tool definitions plus invoke_menu. Windows retains its existing policy, snapshot and denied invoke_menu surface. Every released approved snapshot keeps its exact former 28- or 29-tool set; a new Runtime must not advertise a new command through an old helper snapshot.

The SDK exposes one window-bound method through its normal handle transport. The new command uses the existing session, observation and exact-window target admission, without element-action replay. Existing SDK methods and tool definitions are unchanged.

## Known by design

Restoration is an attempt and can fail. Success from an AX call is not confirmation that the application completed the requested command; observe its result. Input and application state across processes are not atomic.

The existing native blocking worker may outlive a cancelled async waiter, whose desktop lock can be released before the worker/restoration finishes. This change does not repair that existing lifetime behavior or claim cancellation prevents later native work. It does not introduce cross-call menu grants, new snapshot authority, a second input lock or keyboard restrictions on existing tools.

Not every custom/lazy menu exposes sufficient accessibility structure. Native AppKit fixture evidence, when executed in an authorized isolated Aqua session, is separate from signed Safari/Shortcuts acceptance. Default fixture skips and compile-only results are not GUI passes.

## Validation and delivery

Use the actual resolver/dispatch/restoration with fake native readers/effects for source identity, first-child aliases, nested branches, leaf-overrun refusal, ambiguous/disabled/unreadable nodes, focus/root changes, errors and restoration ordering. Use real registry concurrency/authorization consumers for the new membership. Verify the original native tool/emitter/store bytes and 29 metadata entries remain unchanged.

Consume platform policies, released snapshot sets, Python/Rust pins, SDK forwarding and error projection in focused tests. Regenerate the combined patch from the pinned upstream archive, verify both platform patch chains, and retain Windows native CI. Keep build-environment deviations explicit.

After independent exact-source review, open an English non-draft PR and require exact-head Codex review without findings, zero unresolved review threads, all applicable CI green and CLEAN merge state. Merge, signed release, installation and real-desktop acceptance require separate authorization. A same-class finding on two reviewed heads stops patching for a scope decision.
