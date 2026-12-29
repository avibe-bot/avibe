# Desktop instance switch recovery (#6937, PR2)

An accepted remote switch belongs to one Native generation. The bundled Instances view reads its target, phase, and recovery status from the existing revisioned Desktop client state. Workbench keeps the existing minimal projection. The phases are verifying account access, connecting to the verified remote, and loading Workbench. An explicit consent prompt pauses the machine clock until answered.

At 9 seconds of machine time the switch remains eligible to succeed and offers Try again and Back to this Mac/PC. A retry is scoped to the current selection and fences it before opening a fresh transaction; a return uses the existing native return-to-local action. At 45 seconds of machine time the attempt stops, and the existing 30-second page load timeout still applies. Closing, returning, signing out, and superseding a switch invalidate its listeners, callbacks, and temporary view before a newer selection can commit. A stale result cannot update a newer generation.

Retry remains available while Workbench is loading. Once Native starts replacing the old view, only Back remains available. Cancellation fences the attempt immediately; retirement of its temporary profile waits for any native child creation that has already started.

Test with a stalled authorization, a stalled navigation, explicit consent, late success, retry and return during an in-flight operation, and late replies or callbacks. Verify the native state and bridge projection plus the keyboard-accessible Instances actions outside the busy mask. Native Windows and macOS CI cover the platform adapters. This change builds on the early routing and its independent route deadlines in #6951; it does not change transport or account authority.
