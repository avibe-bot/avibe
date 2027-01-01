import Foundation
import Network

/// The two flags `network: 1` exposes to the instance page: nothing about the
/// network kind, name, or address leaves the App.
struct NetworkPathFlags: Equatable, Sendable {
    let isExpensive: Bool
    let isConstrained: Bool
}

/// What `network.status()` answers and `avibe:native:network.changed` carries
/// in `detail` (`docs/plans/ios-app.md` section 4).
struct NetworkStatus: Equatable, Sendable {
    let sequence: Int
    let expensive: Bool
    let constrained: Bool

    var jsonObject: [String: Any] {
        [
            "sequence": sequence,
            "expensive": expensive,
            "constrained": constrained,
        ]
    }

    /// Script that delivers `avibe:native:network.changed` to a document on
    /// `origin`. The shell checks the WebView's URL before sending, and the
    /// script re-checks `window.location.origin` in case navigation commits
    /// before execution.
    func eventScript(for origin: WebOrigin) -> String? {
        guard
            let data = try? JSONSerialization.data(
                withJSONObject: [
                    "origin": origin.serialized,
                    "detail": jsonObject,
                ],
                options: [.sortedKeys]
            ),
            let payload = String(data: data, encoding: .utf8)
        else {
            return nil
        }
        return """
        (() => {
          const event = \(payload);
          if (window.location.origin !== event.origin) return;
          window.dispatchEvent(new CustomEvent("avibe:native:network.changed", {
            detail: event.detail
          }));
        })();
        """
    }
}

/// Answers `network.status` for an instance origin, waiting up to two seconds
/// for the first path when none has arrived yet. `nil` when the asking origin
/// is no longer the selected runtime's.
typealias NetworkStatusProvider = @MainActor (WebOrigin) async -> NetworkStatus?

/// Foreground-only source of `NWPath.isExpensive` and `NWPath.isConstrained`.
/// Replaced in unit tests so nothing opens a live `NWPathMonitor`.
@MainActor
protocol NetworkPathMonitoring: AnyObject {
    func start(onUpdate: @escaping @MainActor (NetworkPathFlags) -> Void)
    func stop()
}

/// Live `NWPathMonitor` adapter that runs only while started (App in front).
/// Wraps cancellation in a non-isolated handle so `deinit` always cancels
/// without touching `@MainActor`-isolated mutable state.
@MainActor
final class SystemNetworkPathMonitor: NetworkPathMonitoring {
    private final class MonitorHandle {
        let id = UUID()
        let monitor = NWPathMonitor()

        deinit {
            monitor.cancel()
        }
    }

    private var active: MonitorHandle?

    func start(onUpdate: @escaping @MainActor (NetworkPathFlags) -> Void) {
        stop()
        let handle = MonitorHandle()
        let token = handle.id
        active = handle
        handle.monitor.pathUpdateHandler = { [weak self] path in
            let flags = NetworkPathFlags(
                isExpensive: path.isExpensive,
                isConstrained: path.isConstrained
            )
            MainActor.assumeIsolated {
                guard let self, self.active?.id == token else {
                    return
                }
                onUpdate(flags)
            }
        }
        handle.monitor.start(queue: .main)
    }

    func stop() {
        active = nil
    }
}

/// Owns the foreground-only `NWPathMonitor` for the `network: 1` bridge
/// capability:
/// - Runs only while the App is in front (`start()` at foreground launch and
///   return to front; `stop()` on background).
/// - Before the first path arrives (or after returning to front before a fresh
///   path arrives), `status()` waits at most `initialPathTimeout` (2 s), then
///   answers `expensive: true, constrained: false` so a slow start never
///   spends mobile data.
/// - Emits `onChange` only when `expensive` or `constrained` changes relative
///   to what was last exposed, with a strictly rising `sequence`.
@MainActor
final class NetworkStatusCoordinator {
    nonisolated static let initialPathTimeout: Duration = .seconds(2)
    nonisolated static let timeoutFallbackFlags = NetworkPathFlags(
        isExpensive: true,
        isConstrained: false
    )

    private let monitor: any NetworkPathMonitoring
    private let initialPathTimeout: Duration
    private let waitForTimeout: @MainActor (Duration) async -> Bool

    private var sequence = 0
    /// Real flags received during the current foreground session, or `nil`
    /// until the first path arrives after `start()`.
    private var currentFlags: NetworkPathFlags?
    /// Last real path flags published to subscribed documents, kept across
    /// background/foreground so a return emits a change whenever the real
    /// path changed (never overwritten by a per-call timeout/background
    /// fallback).
    private var lastPublishedFlags: NetworkPathFlags?
    /// Non-nil when a conservative timeout/background fallback was served
    /// since the last real path, so repeated fallbacks keep one sequence and
    /// a subsequent real path differing from the fallback still advances
    /// `sequence` and emits `onChange`.
    private var pendingFallbackFlags: NetworkPathFlags?
    private(set) var isRunning = false
    private var waiters: [UUID: CheckedContinuation<NetworkStatus, Never>] = [:]
    private var waiterTimeoutTasks: [UUID: Task<Void, Never>] = [:]

    var onChange: (@MainActor (NetworkStatus) -> Void)?

    init(
        monitor: (any NetworkPathMonitoring)? = nil,
        initialPathTimeout: Duration? = nil,
        waitForTimeout: (@MainActor (Duration) async -> Bool)? = nil
    ) {
        self.monitor = monitor ?? SystemNetworkPathMonitor()
        self.initialPathTimeout = initialPathTimeout ?? Self.initialPathTimeout
        self.waitForTimeout = waitForTimeout ?? { duration in
            do {
                try await Task.sleep(for: duration)
                return true
            } catch {
                return false
            }
        }
    }

    func start() {
        isRunning = true
        currentFlags = nil
        monitor.start { [weak self] flags in
            self?.handleUpdate(flags)
        }
    }

    func stop() {
        isRunning = false
        currentFlags = nil
        monitor.stop()
        if !waiters.isEmpty {
            let status = fallbackStatus(broadcast: false)
            resumeAllWaiters(with: status)
        }
    }

    func status() async -> NetworkStatus {
        if let flags = currentFlags {
            return NetworkStatus(
                sequence: sequence,
                expensive: flags.isExpensive,
                constrained: flags.isConstrained
            )
        }
        guard isRunning else {
            return fallbackStatus(broadcast: false)
        }
        let id = UUID()
        return await withTaskCancellationHandler {
            await withCheckedContinuation { (continuation: CheckedContinuation<NetworkStatus, Never>) in
                if let flags = currentFlags {
                    continuation.resume(
                        returning: NetworkStatus(
                            sequence: sequence,
                            expensive: flags.isExpensive,
                            constrained: flags.isConstrained
                        )
                    )
                    return
                }
                if Task.isCancelled {
                    let flags = Self.timeoutFallbackFlags
                    continuation.resume(
                        returning: NetworkStatus(
                            sequence: sequence,
                            expensive: flags.isExpensive,
                            constrained: flags.isConstrained
                        )
                    )
                    return
                }
                guard isRunning else {
                    continuation.resume(returning: fallbackStatus(broadcast: false))
                    return
                }
                waiters[id] = continuation
                let timeout = initialPathTimeout
                let wait = waitForTimeout
                waiterTimeoutTasks[id] = Task { @MainActor [weak self] in
                    let expired = await wait(timeout)
                    guard expired, let self else {
                        return
                    }
                    self.resolveWaiterOnTimeout(id: id)
                }
            }
        } onCancel: {
            Task { @MainActor in
                self.resolveWaiterOnCancel(id: id)
            }
        }
    }

    private func handleUpdate(_ flags: NetworkPathFlags) {
        guard isRunning else {
            return
        }
        currentFlags = flags
        let fallback = pendingFallbackFlags
        pendingFallbackFlags = nil

        if let previous = lastPublishedFlags {
            lastPublishedFlags = flags
            let changedFromReal = flags != previous
            let changedFromFallback = fallback != nil && flags != fallback
            if changedFromReal || changedFromFallback {
                sequence += 1
                let status = NetworkStatus(
                    sequence: sequence,
                    expensive: flags.isExpensive,
                    constrained: flags.isConstrained
                )
                resumeAllWaiters(with: status)
                onChange?(status)
            } else {
                let status = NetworkStatus(
                    sequence: sequence,
                    expensive: flags.isExpensive,
                    constrained: flags.isConstrained
                )
                resumeAllWaiters(with: status)
            }
        } else {
            lastPublishedFlags = flags
            if let fallback {
                if flags != fallback {
                    sequence += 1
                    let status = NetworkStatus(
                        sequence: sequence,
                        expensive: flags.isExpensive,
                        constrained: flags.isConstrained
                    )
                    resumeAllWaiters(with: status)
                    onChange?(status)
                } else {
                    let status = NetworkStatus(
                        sequence: sequence,
                        expensive: flags.isExpensive,
                        constrained: flags.isConstrained
                    )
                    resumeAllWaiters(with: status)
                }
            } else {
                // Very first baseline: establish sequence 1 and unblock any
                // pending `network.status()` calls without emitting a spurious
                // `network.changed` event.
                sequence += 1
                let status = NetworkStatus(
                    sequence: sequence,
                    expensive: flags.isExpensive,
                    constrained: flags.isConstrained
                )
                resumeAllWaiters(with: status)
            }
        }
    }

    private func fallbackStatus(broadcast: Bool) -> NetworkStatus {
        let flags = Self.timeoutFallbackFlags
        let shouldAdvance = pendingFallbackFlags == nil && lastPublishedFlags != flags
        if shouldAdvance {
            sequence += 1
        }
        pendingFallbackFlags = flags
        let status = NetworkStatus(
            sequence: sequence,
            expensive: flags.isExpensive,
            constrained: flags.isConstrained
        )
        if broadcast, isRunning, lastPublishedFlags != nil, shouldAdvance {
            onChange?(status)
        }
        return status
    }

    private func resumeAllWaiters(with status: NetworkStatus) {
        let pending = waiters
        waiters.removeAll()
        let tasks = waiterTimeoutTasks
        waiterTimeoutTasks.removeAll()
        for task in tasks.values {
            task.cancel()
        }
        for continuation in pending.values {
            continuation.resume(returning: status)
        }
    }

    private func resolveWaiterOnTimeout(id: UUID) {
        waiterTimeoutTasks.removeValue(forKey: id)
        guard let continuation = waiters.removeValue(forKey: id) else {
            return
        }
        continuation.resume(returning: fallbackStatus(broadcast: true))
    }

    private func resolveWaiterOnCancel(id: UUID) {
        waiterTimeoutTasks.removeValue(forKey: id)?.cancel()
        guard let continuation = waiters.removeValue(forKey: id) else {
            return
        }
        // A cancelled caller never receives the reply, so do not advance
        // `sequence` or overwrite `lastPublishedFlags` / `pendingFallbackFlags`.
        let flags = Self.timeoutFallbackFlags
        continuation.resume(
            returning: NetworkStatus(
                sequence: sequence,
                expensive: flags.isExpensive,
                constrained: flags.isConstrained
            )
        )
    }
}
