# Windows desktop control

The instance Owner can opt in to full desktop control on Windows x64 from Settings → Computer Use (`设置 › 电脑操作`), matching macOS's opt-in capability (`#5828`, `#5841`, `#5852`) and adding full-desktop dragging. Ordinary Computer Use remains window-scoped by default. Previously shipped Windows tool profiles (`policy.yaml` and `tools-windows-v0.31.0.json`) retain their original meaning and exact bytes.

## Change contract

The native Windows driver owns display enumeration, coordinate conversion, Z-order window attribution, focus verification, capture-side blanking, target integrity verification, and Win32 `SendInput` event dispatch. The controller owns instance configuration, caller identity, and policy admission. CLI and SDK tool arguments never supply the switch state, protected origins, or caller authority; Agents must not change the setting or policy themselves.

### Ordinary-user / Medium-integrity / UIPI boundary

Every guarantee established by `0002-windows-security-boundary.patch` remains 100% intact:

- Computer Use runs only with an ordinary-user, non-elevated, non-UIAccess process token at or below Medium integrity. Both observation and input recheck `ensure_driver_token_allowed()` and refuse elevated, UIAccess, above-Medium, or unreadable driver tokens as `administrator_runtime_refused`.
- There is no UAC elevation, no UIAccess worker, and no `cua-driver-uia` fallback.
- Both observation and input verify that the interactive desktop is available; a locked, secure (UAC/SAS), or unavailable desktop is refused cleanly as `desktop_unavailable`.
- Before dispatching any desktop input — clicks, moves, drags (both `from` and `to` endpoints), or keyboard actions — the driver verifies target window token integrity via `ensure_window_target_allowed(hwnd)`. Elevated targets and higher-integrity windows are naturally blocked by Windows UIPI and refused cleanly before dispatch as `protected_window` (`reason: "administrator"` or `"higher_integrity"`). Unverifiable window owners fail closed as `desktop_target_unverified`.

### Multi-monitor capture, coordinate mapping, and capture-side blanking

A desktop observation enumerates every active monitor (`EnumDisplayMonitors` + `GetMonitorInfoW`) and the visible, non-minimized, non-cloaked (`DwmGetWindowAttribute(DWMWA_CLOAKED)`) top-level window stack in canonical Win32 Z-order (`EnumWindows`). Click-through layered overlays (`WS_EX_LAYERED | WS_EX_TRANSPARENT`) are ignored for hit attribution, and the driver's own cursor overlay is excluded during capture.

Each display entry records a deterministic `id`, physical pixel dimensions (`width_px`, `height_px`), and global virtual-screen `bounds` (`x`, `y`, `width`, `height`), including negative monitor origins and mixed DPI layouts. Image-local `(display_id, x, y)` pixels convert to virtual-screen coordinates through each display's own transform (`bounds.x + x * bounds.width / width_px`) and normalize across the virtual desktop via `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK` (`virtualdesk::to_virtualdesk_absolute`).

Capture admission blanks Avibe's own windows from every screenshot before PNG encoding:

- Avibe's own native windows: Avibe Desktop (`avibe-desktop.exe`, `avibe.exe`), Avibe Vault (`avibe-vault.exe`), the embedded host PID (`CUA_DRIVER_EMBEDDED_HOST_PID`), and the driver's own PID.
- Browser windows (Chrome, Edge, Firefox, Brave, Opera, Vivaldi, Chromium, and Chromium-family/Gecko browsers) whose visible web document URL can be identified within a bounded UI Automation deadline as `*.avibe.bot`, `*.avibe.tech`, loopback on `protected_local_ports`, or any host-configured `protected_origins`.

Browser page blanking is best effort, matching macOS `#5852`: a browser window whose document URL cannot be identified in time is shown rather than blanked. Excluded windows keep their truthful `bounds` and `z_index` in the `windows` list with their `title` cleared so they still occlude targets behind them. The driver rechecks the visible window stack, browser page eligibility, and live owner policy before returning images; a stale-frame refresh follows the same path.

### Frame ownership, input dispatch, and full-desktop drag safety

Desktop input is bound to a single-use, session-owned `frame_id` (60-second expiry, retired on `session_end`). Supported actions are `click`, `double_click`, `right_click`, `move`, `drag`, `key`, `hotkey`, and `type`.

- Before dispatch, the driver rechecks the ordinary-user token, desktop availability, live policy file (`enabled`, `revision`, and bound `configuration_path` / `configuration_stamp`), frame expiry, live Z-order window attribution (or `GetForegroundWindow()` focus for keyboard actions), and target integrity (`ensure_window_target_allowed`).
- A changed target triggers a guarded fresh observation with `refusal.code = "desktop_target_changed"`; a refused input is never replayed.
- **Full-desktop `drag`:** accepts `from` and `to` display pixels (within one display or across displays/windows), optional `button` (`left` / `right` / `middle`, default `left`), bounded `steps` (`1..=200`, default `20`), and bounded `duration_ms` (`0..=10000`, default `500`). Both endpoints must pass attribution and window integrity checks before pressing the button. Only `to` may be bare desktop, and only if it was bare in the observation and remains bare on revalidation. Moving to `from` is separated from the single-event `MOUSEEVENTF_*DOWN` press, which immediately arms an RAII `MouseButtonGuard`. Whether the drag completes normally, encounters mid-drag policy revocation or desktop lock, hits a `SendInput` error, or unwinds on panic, the guard guarantees a single matching `MOUSEEVENTF_*UP` event so the mouse button can never be left stuck down.
- Because window inspection and `SendInput` delivery are separate OS operations, successful dispatch returns `effect: "unverifiable"` and never claims verified UI effect.

### Policy file and owner-private local audit

Registration of `get_avibe_desktop_state` and `avibe_desktop_input` requires all three conditions: embedded mode (`CUA_DRIVER_EMBEDDED=1`), a managed policy ceiling listing both tools (`desktop-control/policy-windows.yaml`), and an absolute `AVIBE_WINDOWS_DESKTOP_CONTROL_POLICY` path.

The driver opens the policy file, bound configuration file, and adjacent `desktop-input-audit.jsonl` with `FILE_FLAG_OPEN_REPARSE_POINT` (refusing symlinks/junctions), verifies regular disk file attributes, current-user SID ownership, and a non-null DACL granting access only to the current user, `SYSTEM`, and built-in `Administrators`. Before dispatching any input, the driver appends a durable (`sync_data`) audit line containing `unix_ms`, `session`, `action`, and target window/position metadata — never typed text, URLs, screenshots, or accessibility content — and refuses as `desktop_audit_unavailable` if the audit cannot be written.

### Windows UI/settings contract (Phase 2)

Owner's earlier decisions apply identically on Windows: a plain switch in Settings → Computer Use (`设置 › 电脑操作`), off by default, no dialog, the same two sentences, and only the instance Owner can change it (a delegated `owner` role is insufficient). Settings frames on Windows and the Agent-facing text about drag on both systems will go to Product for review before Phase 2 merges.

## Delivery

1. **Phase 1 (this PR — default-off native foundation):** Add this plan, ordered Windows patch `patches/0007-windows-desktop-control.patch` (applied after `0001` → `0002` on Windows only), `desktop-control/policy-windows.yaml` and `desktop-control/tools-windows-v0.31.0.json`, Windows manifest/provenance wiring in `sources.json` and `prepare-cua-driver.py`, and ordinary-user Windows native unit tests executed in hosted `windows-driver` CI. Keep released `policy.yaml`, `tools-windows-v0.31.0.json`, and all macOS patches untouched.
2. **Phase 2 (host, Settings UI, CLI, SDK, and Skill wiring):** Bundle `desktop-control/policy-windows.yaml` and `desktop-control/tools-windows-v0.31.0.json` in Windows Tauri resources, pass `AVIBE_WINDOWS_DESKTOP_CONTROL_POLICY` from the Windows Tauri host, publish the Windows desktop-control policy from `core/computer_desktop.py`, enable the plain owner-only Settings → Computer Use switch on Windows, wire CLI/SDK/Skill desktop drag & observation parity with macOS, and run interactive Windows GUI acceptance.

## Validation

Phase 1 exercises all existing 13 ordinary-user Windows security and elevated-target refusal tests plus 13 new native Windows desktop-control tests (26 total) under the disposable ordinary-user account in hosted `windows-driver` CI, covering: negative-origin and mixed-DPI pixel mapping, Z-order attribution and target drift, Avibe window and canonical URL blanking with negative controls, `CUIAutomation8` / `IUIAutomation2` bounded connection & transaction timeouts, opaque BGRA bitmap blanking, owner-only DACL / revision / required `configuration_stamp` policy enforcement, RAII `MouseButtonGuard` release across normal/interrupted/error/panic drag paths, drag bounds validation, durable owner-private audit logging, session-owned frame retirement and typing continuation tolerance, ordinary-user token enforcement, and hosted `mcp-wire` exact-set tool contract verification. Interactive multi-monitor capture, live browser UIA URL reading, and live drag delivery remain Phase 2 interactive Windows GUI acceptance items.
