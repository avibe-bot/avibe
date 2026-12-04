# Desktop Bot shortcuts

Contract: issue #4845, updated December 4, 2026.

- Desktop Workbench only: exact Command+Digit1–9 on Apple platforms, Ctrl+Digit1–9
  elsewhere, opens the permanent conversation of the corresponding Bot in the
  currently displayed sidebar order. The existing route authorization, draft
  lifecycle and composer autofocus remain the owners of navigation.
- The existing foreground-window/dialog/capture guard owns keyboard exclusion.
  Already-selected and absent targets are inert. Web, native child app windows,
  regular sessions, Agent sessions, and Option+digit Dock switching are unchanged.
- Both keyboard registration and the complete built-in Settings section use the
  existing `isDesktopShell()` marker, never a UA or viewport guess. Web and iOS
  register no Bot shortcuts and show no built-in section, including on devices
  reporting an Apple platform.
- Hold the command modifier alone for 500 ms to reveal the first nine numbers.
  Another key, release, blur or visibility change clears the hint. Tooltip and
  Settings expose the chords without an onboarding surface.
- Desktop custom action shortcuts cannot reserve these chords, including
  persisted action bindings and Desktop Mini capture controls.

Native menu choice: omitted. The shell builds native application/tray menus in
`desktop/src-tauri/src/lib.rs`, whereas the live Bot list and display order belong
to `BotsContext`. There is no existing Bot-menu synchronization contract. Adding
one would require new native IPC and focus/window ownership handling, not a
low-cost menu item. The optional menu is outside this UI-only change.

Validation: matcher/mapping, hold timing/cancellation, reservation/load behavior,
sidebar integration and Settings tests; UI build and lint; hermetic Desktop-width
browser captures in English/Chinese and light/dark themes, plus English/Chinese
Web and iOS-host settings captures proving the section is absent. Native macOS/Windows
keyboard delivery is checked on the official test release, not a local package.
