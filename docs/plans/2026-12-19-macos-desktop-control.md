# macOS desktop control

The signed-in instance Owner can opt in to desktop control from Settings → Computer Use, including remotely. The first product change admits the Owner's native desktop, web and mobile messages. Chat and scheduled definitions need their own verified origin and are separate. Ordinary Computer Use remains window scoped by default. Existing desktop capture policy and previously shipped tool profiles keep their original meaning.

## Change contract

The native driver owns coordinate conversion, window attributions, focus verification and event dispatch. The controller owns instance configuration, caller identity and policy admission. CLI and SDK callers use the same controller path. They cannot assert that they have enabled the setting, supply a protected origin list, or identify their own session.

The authenticated Workbench admission records the Owner's authority in private metadata on the immutable Delivery. The Controller requires every initial or possibly written input to prove the same Owner, and rechecks the remote session and role against the local authorization state. It gives only the eligible live Turn a desktop IPC credential. Script connections stay bound to that exact Turn and lose desktop access on an authority change. The JS kernel does not reuse state across desktop credentials.

A desktop observation contains the current visible window stack and a filtered screenshot for every active display. Only windows that pass capture admission enter the display image. Excluded windows keep their bounds and stack position, with their titles removed, so that they can still block a target behind them. The driver rechecks the stack, browser page evidence, secure input and the owner policy before returning any images; a stale-frame refresh follows the same path. Each image records its display ID, pixel dimensions and global bounds in logical points. Positions are pixels in a particular image.

Desktop input is bound to the calling session's recent frame. The driver verifies the pointer target or the focused window for keyboard input. It can act only on a window represented in the frame. A changed target triggers a guarded fresh observation; a refused input is never replayed. Multiple display layouts, independently scaled images and negative origins use the same conversion. WindowServer and event delivery do not offer a single atomic operation with capture. The driver checks again adjacent to dispatch and never reports successful dispatch as verified UI effect.

The native admission step refuses system consent, credential and Avibe surfaces. Visible system consent and credential windows and active Secure Event Input block desktop observation and input. Ordinary browser pages require a readable, verified AX page URL, and input must hit the document itself. A tab's URL cannot authorize the address bar, toolbar or tab strip. Avibe cloud, local Workbench and Show origins, Vault pages and browser-owned authentication surfaces are excluded. The server supplies the protected local origins through a trusted channel, and both configured and observed origins must use the canonical host. System consent and credential refusals have stable codes so later recovery can ask the owner to handle them.

Full desktop control does not support dragging. The controller and driver refuse all desktop drag requests as `desktop_drag_unsupported` before dispatch. Dragging uniquely holds a global mouse button down across admission checks. A failed check could leave the button down, while a cleanup event outside admission could reach a different target. Restore desktop dragging only when the full gesture requires no unguarded cleanup event. The existing window-scoped drag remains available.

Audit a desktop input locally with timestamp, session, action and the attributable window and position, where available. Do not log text being typed, URLs, screenshots or accessibility content. Turning off the setting removes desktop input admission from subsequent requests. Any action in progress is bounded and stops when admission or target changes can be observed.

## Delivery

1. Land the macOS native frame, attribution, input safety and isolated fixture validation without exposing desktop control in the existing managed tool profile.
2. Add a new macOS tool profile and default-off owner setting, wire CLI and SDK, and document the desktop and window paths. Prior profiles and Windows retain their existing contracts.

Validation uses synthetic window and display facts to exercise overlap, changed targets, focus changes, protected windows, mixed scale and negative display origins. Hosted and older tool inventories are checked against the packaged driver without starting a daemon. The controlled on-device trial uses a disposable instance in a clean Space with preexisting Avibe permissions, test-owned AppKit and TextEdit windows, a disposable Chrome for Testing profile, and a local page in a new private Safari window. The operator stops if a system prompt or the owner's window comes to the foreground. System privacy and credential cases use synthetic evidence only.
