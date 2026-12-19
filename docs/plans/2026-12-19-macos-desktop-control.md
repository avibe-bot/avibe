# macOS desktop control

The instance Owner can opt in to desktop control from Settings → Computer Use, including from the owner's own remote login. The switch applies to every active Turn on the instance, including IM and scheduled runs. Ordinary Computer Use remains window scoped by default. Previously shipped tool profiles keep their original meaning.

## Change contract

The native driver owns coordinate conversion, window attribution, focus verification and event dispatch. The controller owns instance configuration, caller identity and policy admission. CLI and SDK tool arguments do not supply the switch state, the protected origins, or caller authority. Agents must not change the setting or policy themselves.

The setting prevents accidental activation and unauthorized changes through Avibe's remote routes. A remote change requires the instance Owner's own signed-in session; a delegated `owner` role is insufficient. The switch is not a security boundary against an Agent already running with the Mac user's permissions.

The CLI and JavaScript SDK retain their existing Controller admission: a live Turn for a direct request and a connection bound to its originating Turn for a script. Desktop mode uses the instance setting after that admission. The Controller rechecks the switch with the driver pipe's write lock held, immediately before sending. The native driver independently checks the published config revision before returning an observation or dispatching input.

A desktop observation contains the current visible window stack and a filtered screenshot for every active display. Only windows that pass capture admission enter the display image. Excluded windows keep their bounds and stack position, with their titles removed, so that they can still block a target behind them. The driver rechecks the stack, browser page evidence, secure input and the owner policy before returning any images; a stale-frame refresh follows the same path. Each image records its display ID, pixel dimensions and global bounds in logical points. Positions are pixels in a particular image.

Desktop input is bound to the calling session's recent frame. The driver verifies the pointer target or the focused window for keyboard input. It can act only on a window represented in the frame. A changed target triggers a guarded fresh observation; a refused input is never replayed. Multiple display layouts, independently scaled images and negative origins use the same conversion. WindowServer and event delivery do not offer a single atomic operation with capture. The driver checks again adjacent to dispatch and never reports successful dispatch as verified UI effect.

The native admission step refuses system consent, credential and Avibe surfaces. Visible system consent and credential windows and active Secure Event Input block desktop observation and input. Ordinary browser pages require a readable, verified AX page URL, and input must hit the document itself. A tab's URL cannot authorize the address bar, toolbar or tab strip. The existing source exclusions and Vault screenshot redaction remain. The current source and process checks cannot reliably distinguish ordinary content from approval or permission controls in the same window. System consent and credential refusals have stable codes so later recovery can ask the owner to handle them.

Full desktop control does not support dragging. The controller and driver refuse all desktop drag requests as `desktop_drag_unsupported` before dispatch. Dragging uniquely holds a global mouse button down across admission checks. A failed check could leave the button down, while a cleanup event outside admission could reach a different target. Restore desktop dragging only when the full gesture requires no unguarded cleanup event. The existing window-scoped drag remains available.

Audit a desktop input locally with timestamp, session, action and the attributable window and position, where available. Do not log text being typed, URLs, screenshots or accessibility content. Turning off the setting removes desktop input admission from subsequent requests. Any action in progress is bounded and stops when admission or target changes can be observed.

## Delivery

1. Land the macOS native frame, attribution, input safety and isolated fixture validation without exposing desktop control in the existing managed tool profile.
2. Add a new macOS tool profile and default-off owner setting, wire CLI and SDK, and document the desktop and window paths. Prior profiles and Windows retain their existing contracts.

Validation uses synthetic window and display facts to exercise overlap, changed targets, focus changes, protected windows, mixed scale and negative display origins. Hosted and older tool inventories are checked against the packaged driver without starting a daemon. The controlled on-device trial uses a disposable instance in a clean Space with preexisting Avibe permissions, test-owned AppKit and TextEdit windows, a disposable Chrome for Testing profile, and a local page in a new private Safari window. The operator stops if a system prompt or the owner's window comes to the foreground. System privacy and credential cases use synthetic evidence only.
