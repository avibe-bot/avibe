import Network
import XCTest
@testable import Avibe

/// The public backend: which resolved addresses it may dial, and that it
/// dials exactly those, never after it was cancelled. A stand-in resolver and
/// a dial spy replace the system, so nothing here touches the network.
final class DirectPublicBackendTests: XCTestCase {
    private let authority = DirectAuthority(host: "instance.example")!

    // MARK: The address policy

    func testOnlyPublicUnicastAndFakeIPIPv4AddressesAreAllowed() {
        let allowed: [[UInt8]] = [
            [104, 16, 132, 229],
            [1, 1, 1, 1],
            [100, 63, 255, 255],
            [100, 128, 0, 1],
            [172, 15, 0, 1],
            [172, 32, 0, 1],
            [192, 169, 0, 1],
            [198, 20, 0, 1],
            [223, 255, 255, 255],
            // Fake-IP VPNs' range (benchmarking, 198.18.0.0/15): the VPN
            // carries the connection, and WebKit's TLS is end to end.
            [198, 18, 0, 1],
            [198, 19, 255, 255],
        ]
        let refused: [[UInt8]] = [
            [0, 0, 0, 0],
            [10, 0, 0, 1],
            [127, 0, 0, 1],
            [100, 64, 0, 1],
            [100, 127, 255, 255],
            [169, 254, 1, 1],
            [172, 16, 0, 1],
            [172, 31, 255, 255],
            [192, 168, 1, 20],
            [192, 0, 0, 1],
            [192, 0, 2, 1],
            [198, 51, 100, 1],
            [203, 0, 113, 1],
            [224, 0, 0, 1],
            [240, 0, 0, 1],
            [255, 255, 255, 255],
        ]
        for bytes in allowed {
            XCTAssertTrue(DirectPublicAddressPolicy.allowsIPv4(bytes), "\(bytes)")
        }
        for bytes in refused {
            XCTAssertFalse(DirectPublicAddressPolicy.allowsIPv4(bytes), "\(bytes)")
        }
        XCTAssertFalse(DirectPublicAddressPolicy.allowsIPv4([1, 1, 1]))
    }

    func testOnlyGlobalUnicastIPv6AddressesAreAllowedAndCarriedIPv4IsJudgedAsIPv4() {
        func v6(_ text: String) -> [UInt8] {
            var address = in6_addr()
            XCTAssertEqual(inet_pton(AF_INET6, text, &address), 1, text)
            return withUnsafeBytes(of: &address) { Array($0) }
        }
        let allowed = [
            "2606:4700::6810:84e5",
            "2a00:1450:4001::1",
            "::ffff:104.16.132.229",
            "64:ff9b::104.16.132.229",
            // A fake-IP VPN's address, IPv4-mapped.
            "::ffff:198.18.0.7",
        ]
        let refused = [
            "::",
            "::1",
            "fc00::1",
            "fd12:3456::1",
            "fe80::1",
            "ff02::1",
            "2001::1",
            "2001:db8::1",
            "2002:c0a8:0114::1",
            "::ffff:192.168.1.20",
            "::ffff:127.0.0.1",
            "64:ff9b::10.0.0.1",
            "64:ff9b::100.64.0.1",
            // A translator drops a non-global address (RFC 6052 section 3.1).
            "64:ff9b::198.18.0.7",
            "4000::1",
        ]
        for text in allowed {
            XCTAssertTrue(DirectPublicAddressPolicy.allowsIPv6(v6(text)), text)
        }
        for text in refused {
            XCTAssertFalse(DirectPublicAddressPolicy.allowsIPv6(v6(text)), text)
        }
        XCTAssertFalse(DirectPublicAddressPolicy.allowsIPv6(Array(repeating: 0x20, count: 15)))
    }

    // MARK: Opening

    func testARefusedAddressIsNeverDialledAndAnAllowedOneIsDialledExactlyOnPort443() async throws {
        let refused = DirectResolvedAddress(ipv4: [192, 168, 1, 20])!
        let loopback = DirectResolvedAddress(ipv6: Array(repeating: 0, count: 15) + [1])!
        let allowed = DirectResolvedAddress(ipv4: [104, 16, 132, 229])!
        let dialer = DialSpy()
        let backend = DirectPublicBackend(
            resolver: StandInResolver(.answer([refused, loopback, allowed])),
            dialer: dialer
        )

        let stream = try await backend.open(authority)

        XCTAssertEqual(dialer.dials, [Dial(address: allowed, port: 443)])
        XCTAssertTrue(stream === dialer.streams.first)
    }

    func testAHostWithOnlyRefusedAddressesIsNeverDialled() async throws {
        let dialer = DialSpy()
        let backend = DirectPublicBackend(
            resolver: StandInResolver(.answer([
                DirectResolvedAddress(ipv4: [10, 0, 0, 5])!,
                DirectResolvedAddress(ipv4: [127, 0, 0, 1])!,
            ])),
            dialer: dialer
        )

        do {
            _ = try await backend.open(authority)
            XCTFail("A host with no public address was opened.")
        } catch {
            XCTAssertEqual(error as? DirectPublicError, .noPublicAddress)
        }
        XCTAssertEqual(dialer.dials, [])
    }

    /// Each failure of the public leg is counted by its cause, for the
    /// rendezvous request's `public_faults`: what the refused addresses
    /// were, a failed resolution, a dial that timed out or failed. A
    /// success, or a cancellation, counts nothing.
    func testEveryPublicFailureIsCountedByItsCause() async throws {
        let faults = DirectPublicFaults()
        func open(_ resolver: StandInResolver, _ dialer: DialSpy = DialSpy(), attempt: TimeInterval = 3) async {
            let backend = DirectPublicBackend(
                resolver: resolver, dialer: dialer, connectSeconds: 1, attemptSeconds: attempt, faults: faults
            )
            _ = try? await backend.open(authority)
        }
        // A fake-IP address is dialled as IPv4 or IPv4-mapped; only behind
        // the NAT64 prefix is it refused, and counted as `address_benchmark`.
        let fake = DirectResolvedAddress(ipv6: [0x00, 0x64, 0xFF, 0x9B, 0, 0, 0, 0, 0, 0, 0, 0, 198, 18, 0, 7])!
        let secondFake = DirectResolvedAddress(ipv6: [0x00, 0x64, 0xFF, 0x9B, 0, 0, 0, 0, 0, 0, 0, 0, 198, 19, 1, 2])!
        let lan = DirectResolvedAddress(ipv4: [192, 168, 1, 20])!
        let documentation = DirectResolvedAddress(ipv4: [203, 0, 113, 9])!
        let edge = DirectResolvedAddress(ipv4: [104, 16, 132, 229])!

        await open(StandInResolver(.answer([fake, secondFake])))
        await open(StandInResolver(.answer([fake, lan])))
        await open(StandInResolver(.answer([documentation])))
        await open(StandInResolver(.answer([])))
        await open(StandInResolver(.answer([edge])), DialSpy(failing: [edge]))
        await open(StandInResolver(.answer([edge])), DialSpy(hanging: [edge]))
        await open(StandInResolver(.answer([edge])))
        // Six causes once each: the five first in the instance's order.
        let rows = faults.pending
        XCTAssertEqual(rows.map(\.cause), [.addressBenchmark, .addressPrivate, .addressOther, .dnsFailed, .connectTimeout])
        XCTAssertEqual(rows.map(\.count), [1, 1, 1, 1, 1])
        XCTAssertEqual(rows.first?.json, #"{"cause":"address_benchmark","count":1}"#)
        // Carried: those are done; the one left out comes next.
        faults.answered(rows)
        XCTAssertEqual(faults.pending.map(\.json), [#"{"cause":"connect_other","count":1}"#])
        // A failure counted meanwhile stays after its row is answered, and
        // two requests that carried the same counts mark them once.
        let sent = faults.pending
        await open(StandInResolver(.answer([edge])), DialSpy(failing: [edge]))
        faults.answered(sent)
        faults.answered(sent)
        XCTAssertEqual(faults.pending.map(\.json), [#"{"cause":"connect_other","count":1}"#])
    }

    /// The App's going around its listener is counted by reason, once per
    /// activation, until a request carried it.
    func testRouteFallbacksAreCountedByReason() {
        let fallbacks = DirectRouteFallbacks()
        XCTAssertEqual(fallbacks.pending, [])
        fallbacks.record(.retry)
        fallbacks.record(.openFailed)
        fallbacks.record(.openFailed)
        let rows = fallbacks.pending
        XCTAssertEqual(rows.map(\.json), [#"{"reason":"open_failed","count":2}"#, #"{"reason":"retry","count":1}"#])
        // Overlapping requests carried the same rows; one more counted
        // between their answers stays.
        fallbacks.record(.retry)
        fallbacks.answered(rows)
        fallbacks.answered(rows)
        XCTAssertEqual(fallbacks.pending.map(\.json), [#"{"reason":"retry","count":1}"#])
    }

    func testAFailedDialMovesOnToTheNextAllowedAddress() async throws {
        let first = DirectResolvedAddress(ipv4: [104, 16, 132, 229])!
        let second = DirectResolvedAddress(ipv4: [104, 16, 133, 229])!
        let dialer = DialSpy(failing: [first])
        let backend = DirectPublicBackend(
            resolver: StandInResolver(.answer([first, second])),
            dialer: dialer
        )

        _ = try await backend.open(authority)

        XCTAssertEqual(
            dialer.dials,
            [Dial(address: first, port: 443), Dial(address: second, port: 443)]
        )
    }

    func testAnAddressThatNeverAnswersLeavesTimeForTheNext() async throws {
        let first = DirectResolvedAddress(ipv6: [0x26, 0x06, 0x47, 0] + Array(repeating: 0, count: 11) + [1])!
        let second = DirectResolvedAddress(ipv4: [104, 16, 132, 229])!
        let dialer = DialSpy(hanging: [first])
        let backend = DirectPublicBackend(
            resolver: StandInResolver(.answer([first, second])),
            dialer: dialer,
            connectSeconds: 30,
            attemptSeconds: 0.3
        )

        let clock = ContinuousClock()
        let started = clock.now
        let stream = try await backend.open(authority)

        XCTAssertLessThan(clock.now - started, .seconds(10))
        XCTAssertEqual(
            dialer.dials,
            [Dial(address: first, port: 443), Dial(address: second, port: 443)]
        )
        XCTAssertTrue(stream === dialer.streams.last)
    }

    func testAnAnswerThatArrivesAfterCancellationIsNeverDialled() async throws {
        let resolver = StandInResolver(.gate)
        let dialer = DialSpy()
        let backend = DirectPublicBackend(resolver: resolver, dialer: dialer)

        let opening = Task {
            try await backend.open(self.authority)
        }
        try await eventually { resolver.isWaiting }
        opening.cancel()
        do {
            _ = try await opening.value
            XCTFail("A cancelled open returned a stream.")
        } catch {}
        // The lookup answers late, with an allowed address.
        resolver.openGate(with: [DirectResolvedAddress(ipv4: [104, 16, 132, 229])!])
        try await Task.sleep(for: .milliseconds(200))

        XCTAssertEqual(dialer.dials, [])
    }

    func testAStreamThatConnectsAfterCancellationIsClosedAndNotReturned() async throws {
        let dialer = DialSpy(ignoresCancellationFor: .milliseconds(300))
        let backend = DirectPublicBackend(
            resolver: StandInResolver(.answer([DirectResolvedAddress(ipv4: [104, 16, 132, 229])!])),
            dialer: dialer
        )

        let opening = Task {
            try await backend.open(self.authority)
        }
        try await eventually { dialer.dials.count == 1 }
        opening.cancel()
        do {
            _ = try await opening.value
            XCTFail("A cancelled open returned a stream.")
        } catch {}

        try await eventually { dialer.streams.count == 1 }
        try await eventually { dialer.streams[0].isCancelled }
    }

    // MARK: The real dialer

    /// A connection that is waiting (here: refused, as nothing listens yet)
    /// is not a failure. It keeps trying until the address answers.
    func testARealDialThatWaitsForItsAddressConnectsOnceTheAddressAnswers() async throws {
        let probe = try ControlListener(family: AF_INET, address: "127.0.0.1")
        let port = probe.socket.port
        probe.close()
        let address = try XCTUnwrap(DirectResolvedAddress(ipv4: [127, 0, 0, 1]))
        let results = Recorder<Bool>()
        let streams = Recorder<NWConnectionByteStream>()
        let dialing = Task {
            do {
                let stream = try await NetworkPublicDialer().dial(address, port: port)
                if let stream = stream as? NWConnectionByteStream {
                    streams.record(stream)
                }
                results.record(true)
            } catch {
                results.record(false)
            }
        }
        defer { dialing.cancel() }

        try await Task.sleep(for: .milliseconds(800))
        XCTAssertEqual(results.values, [], "The waiting dial ended before the address answered.")
        let late = try ControlListener(
            family: AF_INET,
            address: "127.0.0.1",
            port: port,
            reuseAddress: true
        )
        defer { late.close() }

        try await eventually(timeout: .seconds(10)) { !results.values.isEmpty }
        XCTAssertEqual(results.values, [true])
        streams.values.first?.cancel()
    }

    func testARealDialThatIsWaitingEndsWhenItsTaskIsCancelled() async throws {
        let probe = try ControlListener(family: AF_INET, address: "127.0.0.1")
        let port = probe.socket.port
        probe.close()
        let address = try XCTUnwrap(DirectResolvedAddress(ipv4: [127, 0, 0, 1]))
        let results = Recorder<Bool>()
        let dialing = Task {
            do {
                _ = try await NetworkPublicDialer().dial(address, port: port)
                results.record(true)
            } catch {
                results.record(false)
            }
        }

        try await Task.sleep(for: .milliseconds(500))
        dialing.cancel()

        try await eventually(timeout: .seconds(5)) { !results.values.isEmpty }
        XCTAssertEqual(results.values, [false])
    }

    func testTheWholeOpenIsBounded() async throws {
        let backend = DirectPublicBackend(
            resolver: StandInResolver(.gate),
            dialer: DialSpy(),
            connectSeconds: 0.2
        )

        do {
            _ = try await backend.open(authority)
            XCTFail("An open that never resolved returned.")
        } catch {
            XCTAssertEqual(error as? DirectConnectError, .timedOut)
        }
    }
}

private struct Dial: Equatable {
    let address: DirectResolvedAddress
    let port: UInt16
}

/// Answers at once, or waits for the test to open its gate. Either way it
/// returns promptly when its task is cancelled, as the protocol requires.
private final class StandInResolver: DirectHostResolving, @unchecked Sendable {
    enum Mode {
        case answer([DirectResolvedAddress])
        case gate
    }

    private let lock = NSLock()
    private let mode: Mode
    private var waiting: [DirectOnceAnswer<[DirectResolvedAddress]>] = []

    init(_ mode: Mode) {
        self.mode = mode
    }

    var isWaiting: Bool {
        lock.withLock { !waiting.isEmpty }
    }

    func openGate(with addresses: [DirectResolvedAddress]) {
        let answers = lock.withLock { waiting }
        for answer in answers {
            answer.resolve(with: .success(addresses))
        }
    }

    func resolve(_ host: String) async throws -> [DirectResolvedAddress] {
        switch mode {
        case .answer(let addresses):
            return addresses
        case .gate:
            let answer = DirectOnceAnswer<[DirectResolvedAddress]>()
            lock.withLock {
                waiting.append(answer)
            }
            return try await withTaskCancellationHandler {
                try await withCheckedThrowingContinuation { continuation in
                    answer.wait(with: continuation)
                }
            } onCancel: {
                answer.resolve(with: .failure(CancellationError()))
            }
        }
    }
}

/// Records every dial and hands back stand-in streams.
private final class DialSpy: DirectPublicDialing, @unchecked Sendable {
    struct Refused: Error {}

    private let lock = NSLock()
    private let failing: [DirectResolvedAddress]
    private let hanging: [DirectResolvedAddress]
    private let ignoresCancellationFor: Duration?
    private var recorded: [Dial] = []
    private var made: [StandInDirectStream] = []

    init(
        failing: [DirectResolvedAddress] = [],
        hanging: [DirectResolvedAddress] = [],
        ignoresCancellationFor: Duration? = nil
    ) {
        self.failing = failing
        self.hanging = hanging
        self.ignoresCancellationFor = ignoresCancellationFor
    }

    var dials: [Dial] {
        lock.withLock { recorded }
    }

    var streams: [StandInDirectStream] {
        lock.withLock { made }
    }

    func dial(_ address: DirectResolvedAddress, port: UInt16) async throws -> any DirectByteStream {
        lock.withLock {
            recorded.append(Dial(address: address, port: port))
        }
        if failing.contains(address) {
            throw Refused()
        }
        if hanging.contains(address) {
            // Waits, as a real dial does, until its task is cancelled.
            try await Task.sleep(for: .seconds(3600))
            throw Refused()
        }
        if let ignoresCancellationFor {
            // A connection that completes although its task was cancelled.
            let clock = ContinuousClock()
            let deadline = clock.now.advanced(by: ignoresCancellationFor)
            while clock.now < deadline {
                usleep(10_000)
            }
        }
        let stream = StandInDirectStream()
        lock.withLock {
            made.append(stream)
        }
        return stream
    }
}
