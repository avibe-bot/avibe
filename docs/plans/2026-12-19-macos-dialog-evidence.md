# Passive macOS dialog evidence (#5771)

## Change contract

A native observation or related input refusal may have evidence of a blocking
modal surface. The driver associates a candidate with the requested application
and exact window using a single visible window stack and bounded AX structural
reads. Geometry and owner names alone do not establish the relationship. The
existing unresolved-window code remains a compatibility diagnostic and no longer
claims that a modal was proved.

A positive result includes `blocked_by_dialog` with the owner/category, kind,
nullable title, buttons and screenshot, and `next_action: human_action_required`.
The first revision supplies no dialog content or images. A known blocker cannot
publish new input tokens or capture bindings. The Controller also retires prior
admission for that exact window in the calling session. It preserves refusal
codes and does not infer action dispatch. The CLI and SDK expose the diagnostic.
A failed app window lookup makes one supplemental read using the existing
PID-scoped current-screen window query; old driver profiles remain valid.

This patch adds no input route, dialog operation, or automated continuation.
It depends on the shared read-only WindowServer enumeration and coarse owner
classification from the native desktop foundation. No separate enumeration,
tool profile expansion, or Windows driver changes are needed.

## Validation

- Pure native fixtures cover an app-modal alert, sheet ownership, ordinary
  overlap, distinct display bounds, ambiguous candidates, protected-category
  redaction and an unavailable/locked desktop.
- The ignored AppKit fixture test compares a harmless alert and attached sheet
  with ordinary windows and a floating panel. Run it only in an isolated GUI
  session that already has the necessary grants and fixture-owned runtime data.
- Controller, CLI and SDK tests verify the positive evidence through their
  existing wire paths, legacy failures, error preservation, removal of prior
  admission, one supplemental lookup and absence of input requests.
- The pinned archive and ordered macOS patch chain must apply cleanly with the
  unchanged managed tool metadata. Actual GUI evidence remains a separate
  isolated acceptance step; no test triggers real system permissions.
