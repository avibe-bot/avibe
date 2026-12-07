// Compiled with Lifecycle.swift by desktop/src-tauri/tests/show_entry_launcher.rs.
// Exits non-zero on the first failed expectation.
import Foundation

func expect(_ condition: Bool, _ message: String, line: Int = #line) {
    if !condition {
        FileHandle.standardError.write(Data("line \(line): \(message)\n".utf8))
        exit(1)
    }
}

/// Waits on a background queue so the watch runs as in the launcher, off this thread.
func exits(within seconds: Double, start: (DispatchQueue, @escaping () -> Void) -> HostWatch) -> (Bool, Int) {
    let queue = DispatchQueue(label: "host-watch-test")
    let done = DispatchSemaphore(value: 0)
    let count = Count()
    let watch = start(queue) {
        count.value += 1
        done.signal()
    }
    let fired = done.wait(timeout: .now() + seconds) == .success
    Thread.sleep(forTimeInterval: 0.2)
    withExtendedLifetime(watch) {}
    return (fired, queue.sync { count.value })
}

final class Count { var value = 0 }

func spawnHost() -> Process {
    let host = Process()
    host.executableURL = URL(fileURLWithPath: "/bin/sleep")
    host.arguments = ["30"]
    try! host.run()
    return host
}

@main
struct LifecycleTests {
    static func main() {
        // Crash: the host is killed without any message to the launcher.
        var host = spawnHost()
        var (fired, count) = exits(within: 3) { queue, onExit in
            let watch = HostWatch(pid: host.processIdentifier, queue: queue, onExit: onExit)
            kill(host.processIdentifier, SIGKILL)
            return watch
        }
        expect(fired && count == 1, "a crashed host ends the launcher once (fired \(fired), count \(count))")
        host.waitUntilExit()

        // Quit or managed handover: the old host process exits normally.
        host = spawnHost()
        (fired, count) = exits(within: 3) { queue, onExit in
            let watch = HostWatch(pid: host.processIdentifier, queue: queue, onExit: onExit)
            host.terminate()
            return watch
        }
        expect(fired && count == 1, "a quitting host ends the launcher once")
        host.waitUntilExit()

        // A host that exited before the watch began is still noticed.
        host = spawnHost()
        host.terminate()
        host.waitUntilExit()
        (fired, count) = exits(within: 3) { queue, onExit in
            HostWatch(pid: host.processIdentifier, queue: queue, onExit: onExit)
        }
        expect(fired && count == 1, "an already exited host ends the launcher once")

        // A live host keeps the launcher.
        host = spawnHost()
        (fired, _) = exits(within: 0.5) { queue, onExit in
            HostWatch(pid: host.processIdentifier, queue: queue, onExit: onExit)
        }
        expect(!fired, "a running host keeps the launcher")
        host.terminate()
        host.waitUntilExit()

        // The launch itself is never a hand-off: the first open activated Avibe.
        var policy = HandOff()
        expect(!policy.activated(at: 1), "activation before the first open completes")
        expect(!policy.reopened(at: 1), "reopen before the first open completes")
        policy.attach(active: true)
        expect(!policy.activated(at: 2), "the launch's own activation")
        policy.resigned()
        // \u{2318}Tab: an activation alone hands off.
        expect(policy.activated(at: 10), "\u{2318}Tab hands focus to the window")
        // Dock click: activation then reopen hand off once.
        expect(policy.activated(at: 20), "Dock click activation hands off")
        expect(!policy.reopened(at: 20.1), "the same Dock click's reopen does not hand off again")
        // A Dock click while the launcher kept activation is not a no-op.
        expect(policy.reopened(at: 30), "reopen on a still-active launcher hands off")

        // Launched in the background: the first user activation hands off.
        var background = HandOff()
        background.attach(active: false)
        expect(background.activated(at: 1), "first activation of a background launcher")

        print("show-entry lifecycle: ok")
    }
}
