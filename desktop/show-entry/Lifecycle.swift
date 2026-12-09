// Launcher lifetime rules, kept free of AppKit so they can be tested alone.
// Rules: docs/plans/4972-show-launcher-running.md.
import Foundation

/// Calls `onExit` once when the host process exits, including when it is
/// already gone by the time the watch starts. It watches the process itself,
/// so a crash, a quit and a managed handover all end the launcher.
final class HostWatch {
    private let source: DispatchSourceProcess
    private var fired = false

    init(pid: pid_t, queue: DispatchQueue = .main, onExit: @escaping () -> Void) {
        source = DispatchSource.makeProcessSource(identifier: pid, eventMask: .exit, queue: queue)
        let fire: () -> Void = { [unowned self] in
            if !self.fired {
                self.fired = true
                onExit()
            }
        }
        source.setEventHandler(handler: fire)
        source.resume()
        // A process that exited before the source was registered never fires.
        if kill(pid, 0) != 0 && errno == ESRCH {
            queue.async(execute: fire)
        }
    }

    deinit { source.cancel() }
}

/// When activating the launcher (Dock click or ⌘Tab) should hand focus to the
/// Show's window in Avibe. The launch itself is not a hand-off: the first open
/// already activates Avibe. A Dock click delivers both an activation and a
/// reopen; they produce one hand-off.
struct HandOff {
    static let interval: TimeInterval = 0.5
    private var attached = false
    private var armed = false
    private var last = -TimeInterval.infinity

    /// The first open reached the host. An inactive launcher is armed at once;
    /// an active one is armed when it first resigns to Avibe.
    mutating func attach(active: Bool) {
        attached = true
        if !active { armed = true }
    }

    mutating func resigned() {
        if attached { armed = true }
    }

    mutating func activated(at now: TimeInterval) -> Bool {
        decide(at: now, reopen: false)
    }

    /// A Dock click while the launcher is still active (Avibe did not take
    /// activation) must not be a no-op, so a reopen does not need arming.
    mutating func reopened(at now: TimeInterval) -> Bool {
        decide(at: now, reopen: true)
    }

    private mutating func decide(at now: TimeInterval, reopen: Bool) -> Bool {
        guard attached, armed || reopen, now - last >= HandOff.interval else { return false }
        last = now
        return true
    }
}
