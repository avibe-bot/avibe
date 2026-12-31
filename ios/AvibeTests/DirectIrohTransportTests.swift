import Network
import UIKit
import XCTest
@testable import Avibe

/// The direct transport against a stand-in for the iroh binding
/// (docs/plans/remote-direct-ios-transport.md). These are tests of the
/// App's logic; they do not qualify iroh, a network, or a device.
@MainActor
final class DirectIrohTransportTests: XCTestCase {
    // MARK: Before a path

    func testNothingExistsBeforeAnAcceptedReadyAnswer() async throws {
        let harness = Harness()
        XCTAssertEqual(harness.log.all, [])
        XCTAssertFalse(harness.network.isWatching)

        // The instance has no endpoint: the key is made, nothing is bound.
        harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 60))
        harness.select()
        try await eventually("the answer is taken") { harness.scheduler.pending == [60] }
        XCTAssertEqual(
            harness.rendezvous.requests,
            [.init(selection: harness.selection, clientEndpointID: harness.engine.key.endpointID)]
        )
        XCTAssertTrue(harness.network.isWatching)

        // An answer for another instance.
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(client: harness.engine.key.endpointID, instanceID: "inst_2")
        )
        XCTAssertTrue(harness.scheduler.fire(60))
        try await eventually("the answer is rejected") { harness.scheduler.pending == [0.25] }

        // An answer whose only addresses the App may not dial.
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(
                client: harness.engine.key.endpointID,
                addresses: [
                    ["kind": "lan", "address": "8.8.8.8:53"],
                    ["kind": "lan", "address": "127.0.0.1:51234"],
                    ["kind": "ipv6", "address": "[fe80::1]:51234"],
                ]
            )
        )
        XCTAssertTrue(harness.scheduler.fire(0.25))
        try await eventually("the answer is rejected") { harness.scheduler.pending == [1] }

        // An answer admitted for another client's endpoint.
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(client: DirectIrohFixtures.instanceEndpoint)
        )
        XCTAssertTrue(harness.scheduler.fire(1))
        try await eventually("the answer is rejected") { harness.scheduler.pending == [5] }

        XCTAssertEqual(harness.rendezvous.requests.count, 4)
        XCTAssertEqual(harness.log.all, ["key"])
        XCTAssertEqual(harness.reports, [.answeredWithoutLink])
    }

    func testAHostThatIsNotADNSNameIsNeverAskedFor() async throws {
        let harness = Harness()
        for host in ["192.168.1.20", "alice-app.avibe.bot:443", "Alice-app.avibe.bot", "a b", ""] {
            harness.transport.select(
                DirectIrohSelection(
                    number: 9,
                    instanceID: DirectIrohFixtures.instanceID,
                    host: host,
                    storeIdentifier: UUID()
                )
            ) { _ in }
        }
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(harness.rendezvous.requests, [])
        XCTAssertEqual(harness.log.all, [])
        XCTAssertEqual(harness.scheduler.pending, [])
    }

    func testFailuresBackOffAndAPageThatIsStillLoadingIsAskedAgainSoon() async throws {
        let harness = Harness()
        harness.rendezvous.fail(DirectRendezvousFetchError.pageNotReady)
        harness.select()
        try await eventually("the page is asked again soon") { harness.scheduler.pending == [0.5] }

        var waits: [TimeInterval] = []
        var last: TimeInterval = 0.5
        let failures: [Error] = [
            DirectRendezvousFetchError.failed,
            DirectRendezvousFetchError.refused(status: 401),
            DirectRendezvousFetchError.failed,
            DirectIrohTestError.scripted,
            DirectRendezvousFetchError.refused(status: 403),
            DirectRendezvousFetchError.failed,
            DirectRendezvousFetchError.failed,
        ]
        for failure in failures {
            let asked = harness.rendezvous.requests.count
            harness.rendezvous.fail(failure)
            XCTAssertTrue(harness.scheduler.fire(last))
            try await eventually("the next attempt is set") {
                harness.rendezvous.requests.count == asked + 1 && harness.scheduler.pending.count == 1
            }
            last = harness.scheduler.pending[0]
            waits.append(last)
        }
        XCTAssertEqual(waits, [0.25, 1, 5, 15, 60, 300, 300])
        XCTAssertEqual(harness.log.all, ["key"])
    }

    // MARK: Finding a path

    func testAReadyAnswerIsDialledProbedAndOnlyThenReportedUsable() async throws {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        let connection = harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:7", client: harness.engine.key.endpointID)
        )

        harness.select()
        try await eventually("the instance is dialled") { endpoint.dials.count == 1 }
        // Bound and dialling, and not usable before the probe is answered.
        XCTAssertEqual(harness.reports, [])
        XCTAssertEqual(harness.engine.secrets, [harness.engine.key.secret])
        XCTAssertEqual(
            endpoint.dials,
            [
                .init(
                    endpointID: DirectIrohFixtures.instanceEndpoint,
                    addresses: ["192.168.1.20:51234", "[fd12:0:0:0:0:0:0:1]:51234"],
                    relayURL: nil,
                    alpn: Data("avibe-direct/1".utf8)
                ),
            ]
        )

        endpoint.connection.resolve(connection)
        try await eventually("the path is reported") {
            harness.reports == [.usable(generation: "boot:7")]
        }
        XCTAssertEqual(
            connection.streams[0].send.written,
            Data("CONNECT alice-app.avibe.bot:443 HTTP/1.1\r\nHost: alice-app.avibe.bot:443\r\n\r\n".utf8)
        )
        // The probe's stream carried nothing and is abandoned.
        try await eventually("the probe's stream is abandoned") {
            harness.log.count(of: "reset") == 1 && harness.log.count(of: "stop") == 1
        }
        XCTAssertEqual(Array(harness.log.all.prefix(4)), ["key", "bind", "connect", "open"])
        // The answer is asked again before its admission ends, it runs out
        // by itself if never renewed, and a path that stays up clears the
        // failure count.
        XCTAssertEqual(harness.scheduler.pending.sorted(), [30, 240, 300])
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        XCTAssertEqual(harness.log.count(of: "endpoint.close"), 0)
    }

    func testAnotherIdentityOrARefusedProbeIsClosedAndNeverUsable() async throws {
        let harness = Harness()

        // A peer that proved another identity.
        let first = harness.engine.prepare()
        first.connection.resolve(
            DirectIrohFakeConnection(
                log: harness.log,
                remote: harness.engine.key.endpointID,
                answers: [DirectIrohFakeConnection.established]
            )
        )
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        harness.select()
        try await eventually("the wrong peer is closed") {
            harness.log.count(of: "connection.close") == 1
                && harness.log.count(of: "endpoint.close") == 1
                && harness.scheduler.pending == [0.25]
        }
        XCTAssertEqual(harness.log.count(of: "open"), 0)

        // The right peer, whose ingress refuses this host.
        let second = harness.engine.prepare()
        second.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.refused]))
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        XCTAssertTrue(harness.scheduler.fire(0.25))
        try await eventually("the refused path is closed") {
            harness.log.count(of: "connection.close") == 2
                && harness.log.count(of: "endpoint.close") == 2
                && harness.scheduler.pending == [1]
        }

        // A peer that ends the stream without an answer.
        let third = harness.engine.prepare()
        third.connection.resolve(harness.makeConnection(answers: [Data()]))
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        XCTAssertTrue(harness.scheduler.fire(1))
        try await eventually("the silent path is closed") {
            harness.log.count(of: "connection.close") == 3 && harness.scheduler.pending == [5]
        }
        XCTAssertEqual(harness.reports, Array(repeating: .answeredWithoutLink, count: 3))
    }

    // MARK: A link that connects and carries nothing

    /// The third dial in a row that connects and whose probe gets no `200`
    /// is followed by a wait of a minute, and the next one by five, whatever
    /// asks meanwhile: a new selection of the instance, a return to the
    /// foreground, an update of the same network, the ladder. Nothing is
    /// asked of the instance while it lasts.
    func testLinksThatConnectAndCarryNothingAreDialledAgainOnlyAfterAWait() async throws {
        let harness = Harness()
        func dialThatCarriesNothing() {
            harness.engine.prepare().connection.resolve(
                harness.makeConnection(answers: [DirectIrohFakeConnection.refused])
            )
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        }

        dialThatCarriesNothing()
        harness.select()
        try await eventually("the first is closed") {
            harness.log.count(of: "connection.close") == 1 && harness.scheduler.pending == [0.25]
        }
        dialThatCarriesNothing()
        XCTAssertTrue(harness.scheduler.fire(0.25))
        try await eventually("the second is closed") {
            harness.log.count(of: "connection.close") == 2 && harness.scheduler.pending == [1]
        }
        // The third: not the ladder's five seconds, a minute.
        dialThatCarriesNothing()
        XCTAssertTrue(harness.scheduler.fire(1))
        try await eventually("the third is closed, and the next waits a minute") {
            harness.log.count(of: "connection.close") == 3 && harness.scheduler.pending == [60]
        }
        let asked = harness.rendezvous.requests.count
        XCTAssertEqual(asked, 3)

        // What restarts the ladder does not end the wait.
        harness.clock.now += 10
        harness.select(DirectIrohFixtures.selection(2))
        XCTAssertEqual(harness.scheduler.pending, [50])
        harness.clock.now += 10
        harness.notifications.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        harness.notifications.post(name: UIApplication.willEnterForegroundNotification, object: nil)
        XCTAssertEqual(harness.scheduler.pending, [40])
        harness.clock.now += 10
        harness.network.change()
        XCTAssertTrue(harness.scheduler.fire(0.5))
        XCTAssertEqual(harness.scheduler.pending, [30])
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(harness.rendezvous.requests.count, asked)
        XCTAssertEqual(harness.log.count(of: "bind"), 3)

        // The wait is over: one dial. It carries nothing either, and the
        // next waits five minutes, though the ladder began again.
        dialThatCarriesNothing()
        harness.clock.now += 30
        XCTAssertTrue(harness.scheduler.fire(30))
        try await eventually("the fourth is closed, and the next waits five minutes") {
            harness.log.count(of: "connection.close") == 4 && harness.scheduler.pending == [300]
        }
        XCTAssertEqual(harness.rendezvous.requests.count, asked + 1)
    }

    /// An answer that was asked for while the third such dial was still
    /// under way arrives after the wait began: it is not dialled either.
    func testAnAnswerAskedForBeforeTheWaitBeganIsNotDialled() async throws {
        let harness = Harness()
        for wait in [0.25, 1] {
            harness.engine.prepare().connection.resolve(
                harness.makeConnection(answers: [DirectIrohFakeConnection.refused])
            )
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
            if wait == 0.25 {
                harness.select()
            } else {
                XCTAssertTrue(harness.scheduler.fire(0.25))
            }
            try await eventually("the link is closed") { harness.scheduler.pending == [wait] }
        }
        // The third dial does not end yet, and its answer's refresh comes
        // due meanwhile: the rendezvous is asked, and does not answer yet.
        let third = harness.engine.prepare()
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        XCTAssertTrue(harness.scheduler.fire(1))
        try await eventually("the instance is dialled") { third.dials.count == 1 }
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the rendezvous is asked meanwhile") {
            harness.rendezvous.requests.count == 4 && harness.rendezvous.held.count == 1
        }
        // The dial connects and carries nothing: the wait begins.
        third.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.refused]))
        try await eventually("the third is closed, and the next waits a minute") {
            harness.log.count(of: "connection.close") == 3 && harness.scheduler.pending == [60]
        }
        // Now the answer asked for before arrives.
        harness.rendezvous.held[0].resolve(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        try await Task.sleep(nanoseconds: 100_000_000)
        XCTAssertEqual(harness.log.count(of: "bind"), 3)
        XCTAssertEqual(harness.scheduler.pending, [60])
        XCTAssertEqual(harness.rendezvous.requests.count, 4)
    }

    /// Another network ends the wait at once: another interface, or other
    /// addresses. So does a dial that passes; and a dial that never
    /// connected is not one of the three.
    func testAnotherNetworkOrALinkThatAnswersEndsTheWait() async throws {
        let harness = Harness()
        @discardableResult
        func dial(answering answer: Data) -> DirectIrohFakeConnection {
            let connection = harness.makeConnection(answers: [answer])
            harness.engine.prepare().connection.resolve(connection)
            harness.rendezvous.answer(DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID))
            return connection
        }
        dial(answering: DirectIrohFakeConnection.refused)
        harness.select()
        try await eventually("the first is closed") { harness.scheduler.pending == [0.25] }
        // One that does not connect at all: the ladder goes on, the count
        // of links that carried nothing does not.
        harness.engine.prepare().connection.fail()
        harness.rendezvous.answer(DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID))
        XCTAssertTrue(harness.scheduler.fire(0.25))
        try await eventually("no connection") { harness.scheduler.pending == [1] }
        dial(answering: DirectIrohFakeConnection.refused)
        XCTAssertTrue(harness.scheduler.fire(1))
        try await eventually("the second is closed") { harness.scheduler.pending == [5] }
        dial(answering: DirectIrohFakeConnection.refused)
        XCTAssertTrue(harness.scheduler.fire(5))
        try await eventually("the third is closed, and the next waits a minute") {
            harness.scheduler.pending == [60]
        }
        let asked = harness.rendezvous.requests.count

        // The same network reporting something else about itself: still held.
        harness.network.change()
        XCTAssertTrue(harness.scheduler.fire(0.5))
        XCTAssertEqual(harness.scheduler.pending, [60])
        // Another network: asked at once, and this link answers.
        let connection = dial(answering: DirectIrohFakeConnection.established)
        harness.network.networkIdentity = Data([2])
        harness.network.change()
        XCTAssertTrue(harness.scheduler.fire(0.5))
        try await eventually("the path comes up on the other network") {
            harness.reports.last == .usable(generation: "boot:1")
        }
        XCTAssertEqual(harness.rendezvous.requests.count, asked + 1)

        // It answered: the count starts again. Lost, then two links that
        // carry nothing are followed by the ladder only.
        dial(answering: DirectIrohFakeConnection.refused)
        connection.drop()
        try await eventually("the rendezvous is asked again") { harness.scheduler.pending.contains(0.25) }
        XCTAssertTrue(harness.scheduler.fire(0.25))
        try await eventually("the first after the loss is closed") { harness.scheduler.pending.contains(1) }
        dial(answering: DirectIrohFakeConnection.refused)
        XCTAssertTrue(harness.scheduler.fire(1))
        try await eventually("the ladder, not a wait") { harness.scheduler.pending.contains(5) }
        XCTAssertFalse(harness.scheduler.pending.contains(60))
    }

    func testADialThatDoesNotAnswerEndsAtItsBoundAndALateConnectionIsClosed() async throws {
        var timing = Harness.patientTiming
        timing.dialSeconds = 0.05
        let harness = Harness(timing: timing)
        let endpoint = harness.engine.prepare()
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))

        harness.select()
        // Closing the endpoint is what ends the dial the binding still runs.
        try await eventually("the endpoint is closed at the bound") {
            harness.log.count(of: "endpoint.close") == 1 && harness.scheduler.pending == [0.25]
        }

        // The binding's dial succeeds after all: too late.
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the late connection is closed") {
            harness.log.count(of: "connection.close") == 1
        }
        XCTAssertEqual(harness.log.count(of: "open"), 0)
        XCTAssertEqual(harness.reports, [.answeredWithoutLink])
    }

    func testDeselectEndsADialAtOnceAndWhatArrivesLateIsClosed() async throws {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        harness.select()
        try await eventually("the instance is dialled") { endpoint.dials.count == 1 }

        harness.transport.deselect()
        try await eventually("the endpoint is closed") {
            harness.log.count(of: "endpoint.close") == 1
        }
        XCTAssertFalse(harness.network.isWatching)
        XCTAssertEqual(harness.scheduler.pending, [])

        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the late connection is closed") {
            harness.log.count(of: "connection.close") == 1
        }
        XCTAssertEqual(harness.log.count(of: "open"), 0)
        XCTAssertEqual(harness.reports, [])
        XCTAssertEqual(harness.scheduler.pending, [])
    }

    func testAnAnswerThatArrivesAfterDeselectChangesNothing() async throws {
        let harness = Harness()
        harness.select()
        try await eventually("the rendezvous is asked") { harness.rendezvous.held.count == 1 }

        harness.transport.deselect()
        harness.rendezvous.held[0].resolve(
            DirectIrohFixtures.ready(client: harness.engine.key.endpointID)
        )
        try await Task.sleep(nanoseconds: 100_000_000)
        XCTAssertEqual(harness.log.all, ["key"])
        XCTAssertEqual(harness.scheduler.pending, [])

        // The same for an answer to the previous selection.
        harness.select(DirectIrohFixtures.selection(2))
        try await eventually("the rendezvous is asked again") { harness.rendezvous.held.count == 2 }
        harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 120))
        harness.select(DirectIrohFixtures.selection(3))
        try await eventually("the new selection is answered") { harness.scheduler.pending == [120] }
        harness.rendezvous.held[1].resolve(
            DirectIrohFixtures.ready(client: harness.engine.key.endpointID)
        )
        try await Task.sleep(nanoseconds: 100_000_000)
        XCTAssertEqual(harness.log.all, ["key"])
        XCTAssertEqual(harness.scheduler.pending, [120])
    }

    // MARK: A live path

    func testAClosedConnectionIsLostItsStreamsEndAndTheRendezvousIsAskedAgain() async throws {
        let harness = Harness()
        let connection = try await harness.bringUp(generation: "boot:1")
        let stream = try await harness.transport.openStream(for: harness.tag("boot:1"))
        let reading = Task<Data?, Error> {
            try await stream.read(maxLength: 16)
        }
        try await eventually("the relay is reading") { harness.log.count(of: "read") == 2 }

        // The instance's idle timeout, or the sidecar ending the admission.
        connection.drop()
        try await eventually("the loss is reported") {
            harness.reports == [.usable(generation: "boot:1"), .lost(.idle)]
        }
        let outcome = await directIrohOutcome(of: reading)
        XCTAssertEqual(Self.failure(of: outcome) as? DirectIrohError, .cancelled)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        try await eventually("the endpoint is closed") {
            harness.log.count(of: "endpoint.close") == 1
        }
        // The refresh and the stability timer went with the path.
        XCTAssertEqual(harness.scheduler.pending, [0.25])
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 9)) }

        // A path that keeps failing soon after it comes up backs off: the
        // failure count is cleared only by a path that stays up.
        let again = try await harness.bringUp(generation: "boot:1", firing: 0.25)
        again.drop()
        try await eventually("the second loss is reported") { harness.reports.count == 4 }
        XCTAssertEqual(harness.scheduler.pending, [1])

        let stable = try await harness.bringUp(generation: "boot:1", firing: 1)
        XCTAssertTrue(harness.scheduler.fire(30))
        stable.drop()
        try await eventually("the third loss is reported") { harness.reports.count == 6 }
        XCTAssertEqual(harness.scheduler.pending, [0.25])
    }

    func testANetworkChangeIsVerifyingThenUsableOnTheSamePathOrLost() async throws {
        let harness = Harness()
        // What each stream of the connection reads first, in the order the
        // streams open: the dial's probe, a relay, the first verification,
        // another relay, and the second verification.
        let connection = try await harness.bringUp(
            generation: "boot:1",
            answers: [
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.refused,
            ]
        )
        let relay = try await harness.transport.openStream(for: harness.tag("boot:1", path: 4))

        // Updates the monitor ignored as no change are counted with it.
        harness.network.ignoredUpdates = 7
        XCTAssertEqual(
            harness.transport.pathCounts,
            DirectPathCounts(dials: 1, pathUpdatesIgnored: 7)
        )

        harness.network.change()
        harness.network.change()
        // Reported at once and once; probed when the network is quiet.
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
        XCTAssertEqual(
            harness.transport.pathCounts,
            DirectPathCounts(verifications: 1, dials: 1, pathUpdates: 2, pathUpdatesIgnored: 7)
        )
        XCTAssertEqual(harness.scheduler.pending.filter { $0 == 0.5 }, [0.5])
        XCTAssertEqual(connection.streams.count, 2)
        // Nothing new opens while the path is being verified.
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 5)) }

        // The probe answers on the same connection: usable again, nothing
        // closed, and the rendezvous asked again.
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID)
        )
        let asked = harness.rendezvous.requests.count
        XCTAssertTrue(harness.scheduler.fire(0.5))
        try await eventually("the path is usable again") {
            harness.reports == [
                .usable(generation: "boot:1"),
                .verifying,
                .usable(generation: "boot:1"),
            ] && harness.rendezvous.requests.count == asked + 1
                && harness.scheduler.pending.contains(240)
        }
        XCTAssertEqual(harness.log.count(of: "bind"), 1)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        XCTAssertEqual(
            harness.transport.pathCounts,
            DirectPathCounts(
                verifications: 1, probesAfterPathUpdate: 1, dials: 1, pathUpdates: 2, pathUpdatesIgnored: 7
            )
        )
        // A tag from before the change is stale; a newer one opens.
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 4)) }
        _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 5))
        // The relay opened before the change is still there.
        try await relay.write(Data("x".utf8))

        // The next change finds the path dead.
        harness.network.change()
        XCTAssertTrue(harness.scheduler.fire(0.5))
        try await eventually("the loss is reported and the rendezvous asked at once") {
            harness.reports.last == .lost(.networkChange) && harness.rendezvous.requests.count == asked + 2
        }
        XCTAssertEqual(harness.reports.count, 5)
        XCTAssertEqual(harness.reports[3], .verifying)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        await assertCancelled { try await relay.write(Data("x".utf8)) }
        let counts = harness.transport.pathCounts
        XCTAssertEqual(counts.verifications, 2)
        XCTAssertEqual(counts.probesAfterPathUpdate, 2)
        XCTAssertEqual(counts.pathUpdates, 3)

        // The counts speak for one selection: a new one, or none, starts
        // from nothing, and from what the monitor had ignored by then.
        harness.transport.deselect()
        XCTAssertEqual(harness.transport.pathCounts, .zero)
    }

    // MARK: Which network path updates are changes

    private func snapshot(
        status: DirectIrohNetworkSnapshot.Status = .satisfied,
        interfaces: [(String, DirectIrohNetworkSnapshot.InterfaceKind)] = [("en0", .wifi), ("pdp_ip0", .cellular)],
        ipv4: Bool = true,
        ipv6: Bool = true,
        dns: Bool = true,
        gateways: [String] = ["192.0.2.1"],
        addresses: [DirectIrohInterfaceAddress]
    ) -> DirectIrohNetworkSnapshot {
        DirectIrohNetworkSnapshot(
            status: status,
            interfaces: interfaces.map { DirectIrohNetworkSnapshot.Interface(name: $0.0, kind: $0.1) },
            supportsIPv4: ipv4,
            supportsIPv6: ipv6,
            supportsDNS: dns,
            gateways: gateways,
            addresses: addresses
        )
    }

    private func address(_ interface: String, _ bytes: [UInt8]) -> DirectIrohInterfaceAddress {
        DirectIrohInterfaceAddress(interface: interface, family: bytes.count == 4 ? .ipv4 : .ipv6, bytes: bytes)
    }

    /// Sixteen bytes: `prefix`, zeros, then `last`.
    private func ipv6(_ prefix: [UInt8], _ last: UInt8) -> [UInt8] {
        var bytes = prefix
        bytes.append(contentsOf: [UInt8](repeating: 0, count: 15 - prefix.count))
        bytes.append(last)
        return bytes
    }

    /// An IPv6 link-local address (fe80::/10).
    private func linkLocal(_ last: UInt8) -> [UInt8] {
        ipv6([0xFE, 0x80], last)
    }

    /// Which network this is, for a wait before the next dial: the
    /// interfaces that are up and their routable addresses, and nothing
    /// else. Addresses here are from the documentation ranges.
    func testTheNetworksIdentityIsItsInterfacesAndTheirRoutableAddresses() {
        let wifi = address("en0", [192, 0, 2, 10])
        let cell = address("pdp_ip0", ipv6([0x20, 0x01, 0x0D, 0xB8], 7))
        let base = DirectIrohNetworkIdentity.digest(of: [wifi, cell])
        // The order they are read in, the same one twice, loopback and
        // link-local addresses change nothing.
        XCTAssertEqual(DirectIrohNetworkIdentity.digest(of: [cell, wifi, wifi]), base)
        XCTAssertEqual(
            DirectIrohNetworkIdentity.digest(of: [
                wifi, cell, address("lo0", [127, 0, 0, 1]), address("lo0", ipv6([], 1)),
                address("en0", linkLocal(9)), address("utun3", linkLocal(4)), address("en0", [169, 254, 3, 4]),
            ]),
            base
        )
        // Another address on the same interface, an interface gone, one
        // more (a VPN with a routable address), or the same address on
        // another interface: another network.
        XCTAssertNotEqual(DirectIrohNetworkIdentity.digest(of: [address("en0", [192, 0, 2, 11]), cell]), base)
        XCTAssertNotEqual(DirectIrohNetworkIdentity.digest(of: [cell]), base)
        XCTAssertNotEqual(DirectIrohNetworkIdentity.digest(of: [wifi, cell, address("utun4", [198, 18, 0, 1])]), base)
        XCTAssertNotEqual(DirectIrohNetworkIdentity.digest(of: [address("en1", [192, 0, 2, 10]), cell]), base)
        XCTAssertNotEqual(DirectIrohNetworkIdentity.digest(of: []), base)
    }

    /// Every change that can matter to the path is seen, and what cannot is
    /// not. Addresses here are from the documentation ranges.
    func testANetworkSnapshotDiffersForEveryChangeThatMattersAndForNoOther() {
        let wifi = address("en0", [192, 0, 2, 10])
        let wifiV6 = address("en0", ipv6([0x20, 0x01, 0x0D, 0xB8], 1))
        let cellular = address("pdp_ip0", [198, 51, 100, 7])
        // The system's own tunnel: a link-local address only.
        let systemTunnel = address("utun0", linkLocal(9))
        let base = snapshot(addresses: [wifi, wifiV6, cellular, systemTunnel])

        // The same facts read again, in another order: the same network.
        XCTAssertEqual(snapshot(addresses: [systemTunnel, cellular, wifiV6, wifi, wifi]), base)
        // Interfaces that carry nothing of the path: an AirDrop link, a
        // second cellular context, another system tunnel.
        XCTAssertEqual(
            snapshot(addresses: [
                wifi, wifiV6, cellular, systemTunnel,
                address("awdl0", linkLocal(4)),
                address("llw0", linkLocal(5)),
                address("pdp_ip1", [203, 0, 113, 9]),
                address("utun3", linkLocal(6)),
            ]),
            base
        )

        // Wi-Fi to cellular, and back.
        let onCellular = snapshot(interfaces: [("pdp_ip0", .cellular)], addresses: [cellular, systemTunnel])
        XCTAssertNotEqual(onCellular, base)
        XCTAssertEqual(snapshot(addresses: [wifi, wifiV6, cellular, systemTunnel]), base)
        // The order of preference alone: cellular took the default route.
        XCTAssertNotEqual(
            snapshot(interfaces: [("pdp_ip0", .cellular), ("en0", .wifi)], addresses: [wifi, wifiV6, cellular, systemTunnel]),
            base
        )
        // An address added to the same interface, removed from it, replaced.
        XCTAssertNotEqual(
            snapshot(addresses: [wifi, wifiV6, cellular, systemTunnel, address("en0", [192, 0, 2, 11])]),
            base
        )
        XCTAssertNotEqual(snapshot(addresses: [wifi, cellular, systemTunnel]), base)
        XCTAssertNotEqual(
            snapshot(addresses: [address("en0", [192, 0, 2, 99]), wifiV6, cellular, systemTunnel]),
            base
        )
        // The same address on another interface is another network.
        XCTAssertNotEqual(
            snapshot(addresses: [address("pdp_ip0", [192, 0, 2, 10]), wifiV6, cellular, systemTunnel]),
            base
        )
        // A VPN on: a tunnel interface with a routable address, whether or
        // not it takes the default route. And off again.
        let splitVPN = snapshot(addresses: [wifi, wifiV6, cellular, systemTunnel, address("utun4", [100, 64, 0, 2])])
        XCTAssertNotEqual(splitVPN, base)
        let fullVPN = snapshot(
            interfaces: [("utun4", .other), ("en0", .wifi), ("pdp_ip0", .cellular)],
            addresses: [wifi, wifiV6, cellular, systemTunnel, address("utun4", [10, 8, 0, 2])]
        )
        XCTAssertNotEqual(fullVPN, base)
        XCTAssertNotEqual(fullVPN, splitVPN)
        XCTAssertNotEqual(
            snapshot(addresses: [wifi, wifiV6, cellular, systemTunnel, address("ipsec0", [198, 51, 100, 40])]),
            base
        )
        // No path, a gateway, and what the path carries.
        XCTAssertNotEqual(snapshot(status: .unsatisfied, interfaces: [], addresses: []), base)
        XCTAssertNotEqual(snapshot(gateways: ["192.0.2.254"], addresses: [wifi, wifiV6, cellular, systemTunnel]), base)
        XCTAssertNotEqual(snapshot(ipv6: false, addresses: [wifi, wifiV6, cellular, systemTunnel]), base)
        XCTAssertNotEqual(snapshot(ipv4: false, addresses: [wifi, wifiV6, cellular, systemTunnel]), base)
        XCTAssertNotEqual(snapshot(dns: false, addresses: [wifi, wifiV6, cellular, systemTunnel]), base)

        // Only digests are kept: 32 bytes each, whatever was read.
        XCTAssertEqual(base.addressDigest.count, 32)
        XCTAssertEqual(base.gatewayDigest.count, 32)
        XCTAssertEqual(snapshot(status: .unsatisfied, interfaces: [], gateways: [], addresses: []).addressDigest.count, 32)
    }

    /// The first reading is the path as it is; after it, only a reading
    /// that differs from the one before is a change.
    func testOnlyAReadingThatDiffersFromTheOneBeforeIsANetworkChange() {
        let wifi = address("en0", [192, 0, 2, 10])
        let cellular = address("pdp_ip0", [198, 51, 100, 7])
        let onWifi = snapshot(addresses: [wifi, cellular])
        let onCellular = snapshot(interfaces: [("pdp_ip0", .cellular)], addresses: [cellular])
        var filter = DirectIrohNetworkChangeFilter()

        XCTAssertEqual(filter.observe(onWifi), .baseline)
        for _ in 0..<20 {
            XCTAssertEqual(filter.observe(onWifi), .unchanged)
        }
        XCTAssertEqual(filter.observe(onCellular), .changed)
        XCTAssertEqual(filter.observe(onCellular), .unchanged)
        XCTAssertEqual(filter.observe(onWifi), .changed)
        // A watch started again begins from what it then reads.
        filter.reset()
        XCTAssertEqual(filter.observe(onCellular), .baseline)
        XCTAssertEqual(filter.observe(onCellular), .unchanged)
    }

    /// On this host's real network, with the system's own monitor: reading
    /// the same path twice gives the same snapshot, and a monitor that is
    /// started reports no change for the path as it finds it. This shows
    /// the reading is stable on a real system; it is not a network switch.
    func testTheRealPathReadTwiceIsTheSameNetworkAndStartingReportsNoChange() async throws {
        XCTAssertFalse(DirectIrohInterfaceAddress.system().isEmpty, "the loopback at least")

        let first = Recorder<DirectIrohNetworkSnapshot>()
        let system = NWPathMonitor()
        system.pathUpdateHandler = { path in
            first.record(DirectIrohNetworkSnapshot(path: path, addresses: DirectIrohInterfaceAddress.system()))
            first.record(DirectIrohNetworkSnapshot(path: path, addresses: DirectIrohInterfaceAddress.system()))
        }
        system.start(queue: .main)
        defer {
            system.cancel()
        }
        try await eventually("the system reports its path") { first.values.count >= 2 }
        XCTAssertEqual(first.values[0], first.values[1])

        let monitor = DirectIrohPathMonitor()
        let changes = Recorder<Int>()
        monitor.start { changes.record(1) }
        defer {
            monitor.stop()
        }
        // Long enough for the monitor's first update, which the system
        // delivered above within the same wait. Nothing can be awaited for
        // "no change was reported", so this is a wait and not a barrier.
        try await Task.sleep(nanoseconds: 500_000_000)
        // A second, identical update from the system in that time would be
        // ignored and counted, which is the behaviour and not a failure.
        XCTAssertEqual(changes.values, [])
    }

    func testANetworkChangeBeforeAnyPathStartsOver() async throws {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        harness.select()
        try await eventually("the instance is dialled") { endpoint.dials.count == 1 }

        harness.network.change()
        try await eventually("the dial of the old network is closed") {
            harness.log.count(of: "endpoint.close") == 1
        }
        XCTAssertEqual(harness.scheduler.pending, [0.5])
        XCTAssertEqual(harness.reports, [])

        harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 90))
        XCTAssertTrue(harness.scheduler.fire(0.5))
        try await eventually("the rendezvous is asked on the new network") {
            harness.rendezvous.requests.count == 2 && harness.scheduler.pending == [90]
        }
    }

    func testAFailedCandidateProbesThePathAndOnlyADeadPathIsLost() async throws {
        let harness = Harness()
        let connection = try await harness.bringUp(
            generation: "boot:1",
            answers: [
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.refused,
            ]
        )

        // A failure for another selection or generation is not this path's.
        harness.transport.pathDidFail(
            for: DirectIrohStreamTag(
                selection: DirectIrohFixtures.selection(2),
                rendezvousGeneration: "boot:1",
                pathGeneration: 1
            )
        )
        harness.transport.pathDidFail(for: harness.tag("boot:0"))
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(connection.streams.count, 1)

        // The path answers: the candidate was refused or slow. Nothing is
        // reported, and further failures do not probe again at once.
        harness.transport.pathDidFail(for: harness.tag("boot:1"))
        harness.transport.pathDidFail(for: harness.tag("boot:1"))
        try await eventually("the path is probed once") {
            connection.streams.count == 2 && harness.scheduler.pending.contains(1)
        }
        harness.transport.pathDidFail(for: harness.tag("boot:1"))
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(connection.streams.count, 2)
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])

        // Later the path is dead.
        XCTAssertTrue(harness.scheduler.fire(1))
        harness.transport.pathDidFail(for: harness.tag("boot:1"))
        try await eventually("the loss is reported") {
            harness.reports == [.usable(generation: "boot:1"), .lost(.probeTimeout)]
        }
        XCTAssertEqual(connection.streams.count, 3)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        XCTAssertEqual(harness.scheduler.pending, [0.25])
    }

    /// A path waiting on probation is asked whether it still answers: never
    /// two probes at a time, a pass reports nothing and is in no count, and
    /// a probe that fails is a loss.
    func testAWaitingPathIsProbedOneAtATimeAndOnlyAFailedProbeIsALoss() async throws {
        let harness = Harness()
        let connection = try await harness.bringUp(
            generation: "boot:1",
            answers: [
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.refused,
            ]
        )
        let counts = harness.transport.pathCounts

        harness.transport.probeWaitingPath()
        harness.transport.probeWaitingPath()
        try await eventually("the path is probed once") { connection.streams.count == 2 }
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(connection.streams.count, 2)
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        XCTAssertEqual(harness.transport.pathCounts, counts)

        // Asked again once the first has ended: this time nothing answers.
        try await eventually("the loss is reported") {
            harness.transport.probeWaitingPath()
            return harness.reports == [.usable(generation: "boot:1"), .lost(.probeTimeout)]
        }
        XCTAssertEqual(connection.streams.count, 3)
    }

    /// A failed probe names its cause in the contract's order: a close the
    /// instance sent first; then the network change whose probe it was,
    /// whatever the connection says of its own end; otherwise that end, or
    /// that nothing answered.
    func testAFailedProbeNamesItsCauseInTheContractsOrder() async throws {
        let afterANetworkChange: [(String, DirectLossCause)] = [
            ("timed out", .networkChange),
            ("closed by peer: admission ended (code 1)", .revocation),
        ]
        for (text, expected) in afterANetworkChange {
            let harness = Harness()
            let connection = try await harness.bringUp(
                generation: "boot:1",
                answers: [DirectIrohFakeConnection.established, DirectIrohFakeConnection.refused]
            )
            connection.endUnannounced(text)
            harness.network.change()
            XCTAssertTrue(harness.scheduler.fire(0.5), text)
            try await eventually("the loss is reported: \(text)") {
                harness.reports.last == .lost(expected)
            }
        }

        // A probe of a waiting path, on a connection that has timed out.
        let harness = Harness()
        let connection = try await harness.bringUp(
            generation: "boot:1",
            answers: [DirectIrohFakeConnection.established, DirectIrohFakeConnection.refused]
        )
        connection.endUnannounced("timed out")
        harness.transport.probeWaitingPath()
        try await eventually("the loss is reported") {
            harness.reports == [.usable(generation: "boot:1"), .lost(.idle)]
        }
    }

    /// The cause of a loss is the connection's own: a close the instance
    /// sent is told apart from a path that went quiet, also while a probe
    /// of it is under way, and is reported once.
    func testAConnectionTheInstanceClosedIsLostWithItsOwnCause() async throws {
        let revoked = Harness()
        let first = try await revoked.bringUp(generation: "boot:1")
        first.drop("closed by peer: admission ended (code 1)")
        try await eventually("the revocation is reported") {
            revoked.reports == [.usable(generation: "boot:1"), .lost(.revocation)]
        }

        let harness = Harness()
        let connection = try await harness.bringUp(generation: "boot:1")
        harness.transport.probeWaitingPath()
        try await eventually("the probe is under way") { connection.streams.count == 2 }
        connection.drop("closed by peer: idle (code 2)")
        try await eventually("the close is reported") {
            harness.reports == [.usable(generation: "boot:1"), .lost(.closedByPeer)]
        }
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(harness.reports.count, 2)
    }

    func testARefreshKeepsTheSameGenerationAndRetiresAReplacedOne() async throws {
        let harness = Harness()
        _ = try await harness.bringUp(generation: "boot:1")
        let relay = try await harness.transport.openStream(for: harness.tag("boot:1"))

        // The same generation: the admission is extended, nothing changes.
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID)
        )
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the answer is asked again later") {
            harness.rendezvous.requests.count == 2 && harness.scheduler.pending.contains(240)
        }
        XCTAssertEqual(harness.log.count(of: "bind"), 1)
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])

        // A refresh that fails keeps the path and is tried again soon.
        harness.rendezvous.fail(DirectRendezvousFetchError.failed)
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the refresh is tried again soon") {
            harness.rendezvous.requests.count == 3 && harness.scheduler.pending.contains(15)
        }
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])

        // A new generation: the old path is retired first, then the new one
        // is dialled and reported.
        let endpoint = harness.engine.prepare()
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:2", client: harness.engine.key.endpointID)
        )
        XCTAssertTrue(harness.scheduler.fire(15))
        try await eventually("the new generation is reported") {
            harness.reports == [
                .usable(generation: "boot:1"),
                .lost(.superseded),
                .usable(generation: "boot:2"),
            ]
        }
        XCTAssertEqual(harness.log.count(of: "bind"), 2)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        await assertCancelled { try await relay.write(Data("x".utf8)) }
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 9)) }
        _ = try await harness.transport.openStream(for: harness.tag("boot:2", path: 9))

        // The instance withdraws its endpoint.
        harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 60))
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the withdrawal is reported") {
            harness.reports == [.usable(generation: "boot:1"), .lost(.superseded), .usable(generation: "boot:2"), .lost(.notReady), .answeredWithoutLink]
        }
        XCTAssertEqual(harness.log.count(of: "connection.close"), 2)
        XCTAssertEqual(harness.scheduler.pending, [60])
    }

    // MARK: The public-relay owner trial

    private static let relayA = ["policy": "public-trial-v1", "url": "https://aps1-1.relay.n0.iroh.link./"]
    private static let relayB = ["policy": "public-trial-v1", "url": "https://use1-1.relay.n0.iroh.link./"]

    func testARelayOnlyAnswerIsDialledThroughThePinnedMapAndNothingElse() async throws {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(
                generation: "boot:1", client: harness.engine.key.endpointID, addresses: [], relay: Self.relayA
            )
        )
        harness.select()
        try await eventually("the relayed path is reported") {
            harness.reports == [.usable(generation: "boot:1")]
        }
        // The endpoint is bound with the pinned map, and the instance's
        // address is the answer's relay and nothing else.
        XCTAssertEqual(harness.engine.relayMaps, [DirectTrialRelay.publicTrialRelayURLs])
        XCTAssertEqual(
            endpoint.dials,
            [.init(
                endpointID: DirectIrohFixtures.instanceEndpoint,
                addresses: [],
                relayURL: "https://aps1-1.relay.n0.iroh.link./",
                alpn: Data("avibe-direct/1".utf8)
            )]
        )
    }

    func testEachAttemptIsRecordedByFamilyAndTheLivePathIsRead() async throws {
        let harness = Harness()
        // A failed attempt: the endpoint is bound, its own candidates read
        // before it closes.
        let failed = harness.engine.prepare()
        failed.localFamilies = DirectAddressFamilies(ipv4: 1, ipv6: 2)
        failed.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.refused]))
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID, relay: Self.relayA)
        )
        harness.select()
        try await eventually("the attempt fails") { harness.scheduler.pending == [0.25] }
        XCTAssertEqual(harness.transport.pathDiagnostics, DirectPathDiagnostics(current: nil, attempts: [
            DirectDialAttempt(offered: DirectAddressFamilies(ipv4: 1, ipv6: 1), offeredRelay: true,
                              local: DirectAddressFamilies(ipv4: 1, ipv6: 2), path: nil),
        ]))

        // A usable one, through the relay, later upgraded to IPv6.
        let endpoint = harness.engine.prepare()
        endpoint.localFamilies = DirectAddressFamilies(ipv4: 1, ipv6: 1)
        let connection = harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        connection.selectedPath = .relay
        endpoint.connection.resolve(connection)
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(
                generation: "boot:1", client: harness.engine.key.endpointID, addresses: [], relay: Self.relayA
            )
        )
        XCTAssertTrue(harness.scheduler.fire(0.25))
        try await eventually("the path comes up") { harness.reports == [.answeredWithoutLink, .usable(generation: "boot:1")] }
        XCTAssertEqual(harness.transport.pathDiagnostics.attempts.last, DirectDialAttempt(
            offered: DirectAddressFamilies(), offeredRelay: true,
            local: DirectAddressFamilies(ipv4: 1, ipv6: 1), path: .relay
        ))
        XCTAssertEqual(harness.transport.pathDiagnostics.current, .relay)
        connection.selectedPath = .ipv6
        XCTAssertEqual(harness.transport.pathDiagnostics.current, .ipv6)
        XCTAssertEqual(
            harness.transport.pathDiagnostics.attempts.last?.jsonObject["result"] as? String,
            "relay"
        )

        // Only the last few are kept.
        XCTAssertLessThanOrEqual(harness.transport.pathDiagnostics.attempts.count, DirectPathDiagnostics.attemptLimit)

        // The history speaks for one selection: a new one, or none, starts empty.
        harness.transport.deselect()
        XCTAssertEqual(harness.transport.pathDiagnostics, .empty)
    }

    /// The selected path's class and round trip are read with its kind, and
    /// kept only while the two readings agree.
    func testTheSelectedPathsClassAndRoundTripAreReadWithItsKind() async throws {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        let connection = harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        connection.selectedPath = .ipv4
        connection.selectedPathDetail = DirectSelectedPath(kind: .ipv4, local: false, rttMs: 85)
        endpoint.connection.resolve(connection)
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID, relay: Self.relayA)
        )
        harness.select()
        try await eventually("the path comes up") { harness.reports == [.usable(generation: "boot:1")] }
        XCTAssertEqual(harness.transport.pathDiagnostics.current, .ipv4)
        XCTAssertEqual(
            harness.transport.pathDiagnostics.selected,
            DirectSelectedPath(kind: .ipv4, local: false, rttMs: 85)
        )

        // The two readings disagree (the path moved between them): no class.
        connection.selectedPath = .ipv6
        XCTAssertEqual(harness.transport.pathDiagnostics.current, .ipv6)
        XCTAssertNil(harness.transport.pathDiagnostics.selected)

        harness.transport.deselect()
        XCTAssertNil(harness.transport.pathDiagnostics.selected)
    }

    /// Brings a relayed path up on a stand-in connection whose selected
    /// path is named `relay one`.
    private func relayedPath() async throws -> (Harness, DirectIrohFakeConnection) {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        let connection = harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        connection.selectedPath = .relay
        connection.selectedPathIdentity = "relay one"
        connection.selectedPathDetail = DirectSelectedPath(kind: .relay, local: nil, rttMs: 90, relayRegion: "euc1")
        endpoint.connection.resolve(connection)
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(
                generation: "boot:1", client: harness.engine.key.endpointID, addresses: [], relay: Self.relayA
            )
        )
        harness.select()
        try await eventually("the path comes up") { harness.reports == [.usable(generation: "boot:1")] }
        return (harness, connection)
    }

    /// The mark a measurement fences on (`DirectPathMark`), at the
    /// transport's side of the binding. Every observation is a read of the
    /// connection made then. A report of the watch after which the selected
    /// path is the one it was changes nothing, whatever that report was
    /// made about and however late it comes. A read that finds another
    /// path selected changes the mark, another path of the same kind
    /// included, and it stays changed if the path changes back.
    func testThePathsMarkChangesOnlyWhenAReadFindsAnotherPathSelected() async throws {
        // No connection: nothing to mark.
        XCTAssertNil(Harness().transport.markedPath)
        let (harness, connection) = try await relayedPath()
        let mark = { try XCTUnwrap(harness.transport.markedPath).mark }

        // The path moves to another relay. The binding made a report while
        // the first relay was selected, and has not delivered it yet.
        connection.selectedPathIdentity = "relay two"
        // A measurement begins: read twice with nothing in between, the
        // same mark.
        let baseline = try mark()
        XCTAssertEqual(try mark(), baseline)
        // Now that earlier report is delivered. The path is read afresh
        // for it and is the second relay, as at the baseline: no change.
        connection.deliverEarlierReport(of: .relay)
        XCTAssertEqual(try mark(), baseline)

        // Other paths are opened and closed; the selected one stays.
        connection.reportOtherPaths()
        XCTAssertEqual(try mark(), baseline)
        connection.reportOtherPaths()
        connection.reportOtherPaths()
        XCTAssertEqual(try mark(), baseline)

        // A real change after the baseline, reported: the first relay
        // again. The same kind, another path. The mark has changed at
        // once, before the main actor has heard of the report.
        connection.movePath(to: .relay, identity: "relay one")
        let afterReport = try mark()
        XCTAssertNotEqual(afterReport, baseline)
        XCTAssertEqual(try mark(), afterReport)

        // Each of two changes reported one after the other counts: out to
        // an address and back, the path is the one it was and the mark is
        // not.
        connection.movePath(to: .ipv6, identity: "address a")
        connection.movePath(to: .relay, identity: "relay one")
        let outAndBack = try mark()
        XCTAssertEqual(outAndBack.moves, afterReport.moves + 2)

        // Found by a read, with no report yet: another relay again.
        connection.selectedPathIdentity = "relay two"
        let afterRead = try mark()
        XCTAssertEqual(afterRead.moves, outAndBack.moves + 1)
        // The report of that change, when it comes, is no second change.
        connection.reportOtherPaths()
        XCTAssertEqual(try mark(), afterRead)
        // Back by a read: it stays a change for every mark taken before.
        connection.selectedPathIdentity = "relay one"
        let back = try mark()
        for earlier in [baseline, afterReport, outAndBack, afterRead] {
            XCTAssertNotEqual(back, earlier)
        }

        // No path selected: no mark, and the one after it is a new one.
        connection.selectedPath = nil
        connection.selectedPathIdentity = nil
        XCTAssertNil(harness.transport.markedPath)
        connection.selectedPath = .relay
        connection.selectedPathIdentity = "relay one"
        XCTAssertNotEqual(try mark(), back)

        // The connection is given up: nothing to mark.
        harness.transport.deselect()
        XCTAssertNil(harness.transport.markedPath)
    }

    /// The labels a measurement gives its leg are read with the mark, in
    /// the one observation: they are the marked path's, also while the
    /// controller has not been told of a move yet.
    func testAMarkedPathsLabelsAreReadWithItsMark() async throws {
        let (harness, connection) = try await relayedPath()
        let relayed = try XCTUnwrap(harness.transport.markedPath)
        XCTAssertEqual(relayed.path, DirectSelectedPath(kind: .relay, local: nil, rttMs: 90, relayRegion: "euc1"))

        // The connection reaches an address on the same network. Nothing
        // has been reported: the next read has the new path's labels with
        // the new mark.
        connection.selectedPath = .ipv4
        connection.selectedPathIdentity = "address a"
        connection.selectedPathDetail = DirectSelectedPath(kind: .ipv4, local: true, rttMs: 3)
        let direct = try XCTUnwrap(harness.transport.markedPath)
        XCTAssertNotEqual(direct.mark, relayed.mark)
        XCTAssertEqual(direct.path, DirectSelectedPath(kind: .ipv4, local: true, rttMs: 3))
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        // The same path a moment later: the same mark, whatever its round
        // trip is now.
        connection.selectedPathDetail = DirectSelectedPath(kind: .ipv4, local: true, rttMs: 9)
        XCTAssertEqual(try XCTUnwrap(harness.transport.markedPath).mark, direct.mark)

        harness.transport.deselect()
    }

    /// The same at a measurement's sampling, fenced on the transport's mark
    /// as `measurementLink` fences it: reports about other paths while a
    /// leg runs, and a report made before the leg began, keep every sample;
    /// another path selected ends the leg with what was timed before it.
    func testALegKeepsItsSamplesThroughReportsAboutOtherPathsAndEndsWhenAnotherIsSelected() async throws {
        let (harness, connection) = try await relayedPath()
        let transport = harness.transport
        let sample = DirectMeasure.Sample(elapsed: .milliseconds(20), healthy: true, counts: true)
        let far = { ContinuousClock.now.advanced(by: .seconds(30)) }

        // The path moved before the leg; the report made before that move
        // is still to come.
        connection.selectedPathIdentity = "relay two"
        let steady = try XCTUnwrap(transport.markedPath).mark
        let kept = await DirectMeasure.sample(
            limits: .standard,
            end: far(),
            unchanged: { _ in await MainActor.run { transport.markedPath?.mark == steady } }
        ) { index in
            if index == 1 {
                // During the first timed request: that earlier report.
                connection.deliverEarlierReport(of: .relay)
            }
            // Another path opened and closed during every request.
            connection.reportOtherPaths()
            connection.reportOtherPaths()
            return sample
        }
        XCTAssertEqual(kept.times.count, DirectMeasure.samples)
        XCTAssertNil(kept.error)

        let before = try XCTUnwrap(transport.markedPath).mark
        XCTAssertEqual(before, steady)
        let ended = await DirectMeasure.sample(
            limits: .standard,
            end: far(),
            unchanged: { _ in await MainActor.run { transport.markedPath?.mark == before } }
        ) { index in
            if index == 3 {
                // During the third timed request: another relay.
                connection.movePath(to: .relay, identity: "relay one")
            }
            return sample
        }
        XCTAssertEqual(ended.times.count, 2)
        XCTAssertEqual(ended.error, .failed)

        harness.transport.deselect()
    }

    /// The answer a path was admitted under runs out by the clock. The
    /// timer that then ends the path runs a turn of the main actor later,
    /// or much later when that actor is busy, and until it has the
    /// transport still calls the path usable and its open streams carry.
    /// A measurement's observation reads the clock itself: no mark from
    /// the deadline on, and a request answered across it is not counted.
    func testAMarkedPathEndsAtItsAnswersDeadlineByTheClockBeforeTheTimerHasRun() async throws {
        let (harness, _) = try await relayedPath()
        let transport = harness.transport
        let clock = harness.clock
        let sample = DirectMeasure.Sample(elapsed: .milliseconds(20), healthy: true, counts: true)

        // Just short of the deadline: marked, and the same mark.
        let before = try XCTUnwrap(transport.markedPath).mark
        clock.now += 299
        XCTAssertEqual(transport.markedPath?.mark, before)

        // A leg begins. During its third timed request the deadline
        // passes. The timer is not fired: nothing has told the transport,
        // which still reads its path as live and has reported nothing.
        let ended = await DirectMeasure.sample(
            limits: .standard,
            end: ContinuousClock.now.advanced(by: .seconds(30)),
            unchanged: { _ in await MainActor.run { transport.markedPath?.mark == before } }
        ) { index in
            if index == 3 {
                clock.now += 1
            }
            return sample
        }
        XCTAssertEqual(ended.times.count, 2)
        XCTAssertEqual(ended.error, .failed)
        XCTAssertNil(transport.markedPath)
        XCTAssertEqual(transport.pathDiagnostics.current, .relay)
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        // Asking changed nothing: the timer is still to run, and when it
        // does it ends the path as it always has.
        XCTAssertEqual(harness.scheduler.pending.filter { $0 == 300 }, [300])
        XCTAssertTrue(harness.scheduler.fire(300))
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
        XCTAssertNil(transport.markedPath)

        harness.transport.deselect()
    }

    /// Only the class of the far end's address leaves the binding: local
    /// (private, shared address space, unique-local, link-local) or not. Zero round trip is
    /// "not measured".
    func testASelectedPathIsClassedByItsRemoteAddressAndNeverKeepsIt() {
        let local = [
            "10.0.0.7:4433", "172.16.1.2:1", "172.31.255.255:1", "192.168.1.20:52000", "169.254.3.4:1",
            "[fd7a:115c:a1e0::1]:4433", "[fc00::1]:1", "[fe80::1%en0]:4433", "[FE80::abcd]:1",
            "[::ffff:192.168.1.2]:1", "100.64.0.1:1", "100.127.255.1:41641",
        ]
        for address in local {
            XCTAssertTrue(DirectSelectedPath.isLocalNetwork(socketAddress: address), address)
        }
        let global = [
            "203.0.113.5:4433", "172.32.0.1:1", "172.15.0.1:1", "100.63.255.1:1", "100.128.0.1:1", "8.8.8.8:53",
            "[2001:db8::1]:4433", "[::1]:1", "[::ffff:8.8.8.8]:1", "[fec0::1]:1", "not-an-address",
        ]
        for address in global {
            XCTAssertFalse(DirectSelectedPath.isLocalNetwork(socketAddress: address), address)
        }

        XCTAssertEqual(
            DirectSelectedPath(isRelay: false, isIp: true, remoteAddress: "[fe80::1]:4433", rttMs: 3),
            DirectSelectedPath(kind: .ipv6, local: true, rttMs: 3)
        )
        XCTAssertEqual(
            DirectSelectedPath(isRelay: false, isIp: true, remoteAddress: "203.0.113.5:4433", rttMs: 0),
            DirectSelectedPath(kind: .ipv4, local: false, rttMs: nil)
        )
        XCTAssertEqual(
            DirectSelectedPath(isRelay: true, isIp: false, remoteAddress: "https://relay.example/", rttMs: 140),
            DirectSelectedPath(kind: .relay, local: nil, rttMs: 140)
        )
        XCTAssertNil(DirectSelectedPath(isRelay: false, isIp: false, remoteAddress: "custom", rttMs: 5))
    }

    private func prefixMask(bits: Int, length: Int) -> [UInt8] {
        var mask = [UInt8](repeating: 0, count: length)
        var remaining = bits
        for index in 0..<length {
            if remaining >= 8 {
                mask[index] = 0xFF
                remaining -= 8
            } else if remaining > 0 {
                mask[index] = UInt8(0xFF) &<< (8 - remaining)
                remaining = 0
            } else {
                break
            }
        }
        return mask
    }

    /// A global IPv6 (or IPv4) peer on the same on-link prefix as an up,
    /// running, non-loopback, non-tunnel, non-point-to-point local interface
    /// is classed `local` so the page shows 局域网直连 and `DirectPathUse`
    /// records `lan`. A peer on another global prefix stays `global`/`punched`.
    func testGlobalIPv6OnSameOnLinkPrefixIsLocalAndFeedsPathUseAndStatusScope() throws {
        let localV6Prefix: [UInt8] = [0x20, 0x01, 0x0D, 0xB8, 0x00, 0x01, 0x00, 0x02]
        let en0V6 = DirectLocalInterface(
            name: "en0",
            family: .ipv6,
            address: ipv6(localV6Prefix, 1),
            netmask: prefixMask(bits: 64, length: 16)
        )
        let bridgeV6 = DirectLocalInterface(
            name: "bridge0",
            family: .ipv6,
            address: ipv6([0x20, 0x01, 0x0D, 0xB8, 0x00, 0x03], 1),
            netmask: prefixMask(bits: 48, length: 16)
        )
        let en0V4Public = DirectLocalInterface(
            name: "en0",
            family: .ipv4,
            address: [203, 0, 113, 2],
            netmask: prefixMask(bits: 24, length: 4)
        )
        let en1V4Public16 = DirectLocalInterface(
            name: "en1",
            family: .ipv4,
            address: [198, 51, 100, 2],
            netmask: prefixMask(bits: 16, length: 4)
        )

        // Same /64 on en0 -> local, DirectPathUse == .lan, path_scope == "local".
        let samePrefix = try XCTUnwrap(
            DirectSelectedPath(
                isRelay: false,
                isIp: true,
                remoteAddress: "[2001:db8:1:2::5]:4433",
                rttMs: 4,
                localInterfaces: { [en0V6] }
            )
        )
        XCTAssertEqual(samePrefix, DirectSelectedPath(kind: .ipv6, local: true, rttMs: 4))
        XCTAssertEqual(DirectPathUse.Path(kind: samePrefix.kind, local: samePrefix.local), .lan)
        let localStatus = DirectPathStatus(preferred: .direct, sequence: 1, closure: 0, path: samePrefix.kind, selected: samePrefix)
        XCTAssertEqual(localStatus.jsonObject["path_scope"] as? String, "local")

        // Zone-qualified remote on the same /64 -> local.
        XCTAssertTrue(
            DirectSelectedPath.isLocalNetwork(
                socketAddress: "[2001:db8:1:2::9%en0]:4433",
                localInterfaces: { [en0V6] }
            )
        )

        // Bridge member with /48 (minimum allowed IPv6 prefix length) -> local.
        XCTAssertTrue(
            DirectSelectedPath.isLocalNetwork(
                socketAddress: "[2001:db8:3:99::5]:4433",
                localInterfaces: { [bridgeV6] }
            )
        )

        // Another global prefix -> global, DirectPathUse == .punched, path_scope == "global".
        let otherPrefix = try XCTUnwrap(
            DirectSelectedPath(
                isRelay: false,
                isIp: true,
                remoteAddress: "[2001:db8:1:3::5]:4433",
                rttMs: 32,
                localInterfaces: { [en0V6] }
            )
        )
        XCTAssertEqual(otherPrefix, DirectSelectedPath(kind: .ipv6, local: false, rttMs: 32))
        XCTAssertEqual(DirectPathUse.Path(kind: otherPrefix.kind, local: otherPrefix.local), .punched)
        let globalStatus = DirectPathStatus(preferred: .direct, sequence: 1, closure: 0, path: otherPrefix.kind, selected: otherPrefix)
        XCTAssertEqual(globalStatus.jsonObject["path_scope"] as? String, "global")

        // Relay stays relay (local == nil).
        let relay = try XCTUnwrap(
            DirectSelectedPath(
                isRelay: true,
                isIp: false,
                remoteAddress: "https://relay.example/",
                rttMs: 120,
                localInterfaces: {
                    XCTFail("relay classification should not walk local interfaces")
                    return [en0V6]
                }
            )
        )
        XCTAssertEqual(relay, DirectSelectedPath(kind: .relay, local: nil, rttMs: 120))
        XCTAssertEqual(DirectPathUse.Path(kind: relay.kind, local: relay.local), .relay)

        // Link-local, ULA, private IPv4, CGNAT stay local without needing interfaces.
        for inherentlyLocal in [
            "[fe80::1]:4433", "[fd7a:115c:a1e0::1]:4433", "[fc00::1]:4433",
            "192.168.1.20:52000", "10.0.0.7:4433", "172.16.1.2:4433",
            "169.254.3.4:4433", "100.64.0.1:4433", "[::ffff:192.168.1.2]:4433",
        ] {
            var walked = false
            XCTAssertTrue(
                DirectSelectedPath.isLocalNetwork(
                    socketAddress: inherentlyLocal,
                    localInterfaces: {
                        walked = true
                        return []
                    }
                ),
                inherentlyLocal
            )
            XCTAssertFalse(walked, "inherently local address should not walk interfaces: \(inherentlyLocal)")
        }

        // Public IPv4 without matching local global IPv4 prefix stays global.
        XCTAssertFalse(
            DirectSelectedPath.isLocalNetwork(
                socketAddress: "203.0.113.5:4433",
                localInterfaces: { [en0V6] }
            )
        )
        // Public IPv4 on the same /24 or /16 global prefix (including IPv4-mapped) becomes local.
        XCTAssertTrue(
            DirectSelectedPath.isLocalNetwork(
                socketAddress: "203.0.113.5:4433",
                localInterfaces: { [en0V4Public] }
            )
        )
        XCTAssertTrue(
            DirectSelectedPath.isLocalNetwork(
                socketAddress: "[::ffff:203.0.113.5]:4433",
                localInterfaces: { [en0V4Public] }
            )
        )
        XCTAssertTrue(
            DirectSelectedPath.isLocalNetwork(
                socketAddress: "198.51.200.9:4433",
                localInterfaces: { [en1V4Public16] }
            )
        )
        XCTAssertFalse(
            DirectSelectedPath.isLocalNetwork(
                socketAddress: "198.52.0.1:4433",
                localInterfaces: { [en1V4Public16] }
            )
        )
    }

    /// Tunnel/VPN/relay interface names, point-to-point flags, down or
    /// non-running interfaces, loopback, short or non-contiguous netmasks, and
    /// non-global local addresses never turn a global peer into `local`.
    func testOnLinkPrefixIgnoresTunnelPointToPointDownLoopbackShortMaskAndNonGlobalLocal() {
        let localV6 = ipv6([0x20, 0x01, 0x0D, 0xB8, 0x00, 0x01, 0x00, 0x02], 1)
        let mask64 = prefixMask(bits: 64, length: 16)
        let remoteV6 = "[2001:db8:1:2::5]:4433"

        // Every excluded tunnel/VPN/relay interface prefix stays global even with matching /64.
        for tunnelName in [
            "utun0", "UTUN3", "ipsec0", "ppp0", "tun0", "tap0",
            "wg0", "gif0", "stf0", "awdl0", "llw0",
        ] {
            let iface = DirectLocalInterface(
                name: tunnelName,
                family: .ipv6,
                address: localV6,
                netmask: mask64
            )
            XCTAssertFalse(
                DirectSelectedPath.isLocalNetwork(socketAddress: remoteV6, localInterfaces: { [iface] }),
                "excluded interface \(tunnelName) must stay global"
            )
        }

        // Point-to-point interface (even on en0) stays global.
        let p2p = DirectLocalInterface(
            name: "en0",
            family: .ipv6,
            address: localV6,
            netmask: mask64,
            isPointToPoint: true
        )
        XCTAssertFalse(DirectSelectedPath.isLocalNetwork(socketAddress: remoteV6, localInterfaces: { [p2p] }))

        // Down or not-running interfaces stay global.
        let downNotUp = DirectLocalInterface(
            name: "en0",
            family: .ipv6,
            address: localV6,
            netmask: mask64,
            isUp: false,
            isRunning: true
        )
        let upNotRunning = DirectLocalInterface(
            name: "en0",
            family: .ipv6,
            address: localV6,
            netmask: mask64,
            isUp: true,
            isRunning: false
        )
        XCTAssertFalse(
            DirectSelectedPath.isLocalNetwork(
                socketAddress: remoteV6,
                localInterfaces: { [downNotUp, upNotRunning] }
            )
        )

        // Loopback interface stays global.
        let loopback = DirectLocalInterface(
            name: "lo0",
            family: .ipv6,
            address: localV6,
            netmask: mask64,
            isLoopback: true
        )
        XCTAssertFalse(DirectSelectedPath.isLocalNetwork(socketAddress: remoteV6, localInterfaces: { [loopback] }))

        // Netmask shorter than minimum (/47, /32, /0 for IPv6; /15, /0 for IPv4),
        // non-contiguous netmask, or empty netmask stays global.
        for shortBits in [0, 32, 47] {
            let shortV6 = DirectLocalInterface(
                name: "en0",
                family: .ipv6,
                address: localV6,
                netmask: prefixMask(bits: shortBits, length: 16)
            )
            XCTAssertFalse(
                DirectSelectedPath.isLocalNetwork(socketAddress: remoteV6, localInterfaces: { [shortV6] }),
                "IPv6 /\(shortBits) must stay global"
            )
        }
        let nonContiguousV6 = DirectLocalInterface(
            name: "en0",
            family: .ipv6,
            address: localV6,
            netmask: [0xFF, 0xFF, 0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0, 0, 0, 0, 0, 0, 0, 0]
        )
        let emptyMaskV6 = DirectLocalInterface(
            name: "en0",
            family: .ipv6,
            address: localV6,
            netmask: []
        )
        XCTAssertFalse(
            DirectSelectedPath.isLocalNetwork(
                socketAddress: remoteV6,
                localInterfaces: { [nonContiguousV6, emptyMaskV6] }
            )
        )
        for shortV4Bits in [0, 8, 15] {
            let shortV4 = DirectLocalInterface(
                name: "en0",
                family: .ipv4,
                address: [203, 0, 113, 2],
                netmask: prefixMask(bits: shortV4Bits, length: 4)
            )
            XCTAssertFalse(
                DirectSelectedPath.isLocalNetwork(socketAddress: "203.0.113.5:4433", localInterfaces: { [shortV4] }),
                "IPv4 /\(shortV4Bits) must stay global"
            )
        }

        // Non-global local addresses (link-local, ULA, private IPv4) or non-global remotes
        // (::1, fec0::1, ff02::1) never match via the on-link rule.
        let nonGlobalLocals = [
            DirectLocalInterface(name: "en0", family: .ipv6, address: ipv6([0xFE, 0xC0], 1), netmask: mask64),
            DirectLocalInterface(name: "en0", family: .ipv6, address: ipv6([], 1), netmask: prefixMask(bits: 128, length: 16)),
            DirectLocalInterface(name: "en0", family: .ipv4, address: [127, 0, 0, 1], netmask: prefixMask(bits: 24, length: 4)),
        ]
        for nonGlobalRemote in ["[fec0::5]:4433", "[::1]:4433", "[ff02::1]:4433", "127.0.0.2:4433"] {
            XCTAssertFalse(
                DirectSelectedPath.isLocalNetwork(socketAddress: nonGlobalRemote, localInterfaces: { nonGlobalLocals }),
                nonGlobalRemote
            )
        }

        // System walk sanity check: pin exact Darwin getifaddrs/sa_len netmask
        // layout on lo0 (truncated sa_len=5 for IPv4 /8 -> [0xFF, 0, 0, 0],
        // and full /128 -> 16 x 0xFF when ::1 is present).
        let systemInterfaces = DirectLocalInterface.system()
        let lo0V4 = systemInterfaces.first {
            $0.isUp && $0.isLoopback && $0.family == .ipv4 && $0.address == [127, 0, 0, 1]
        }
        XCTAssertEqual(lo0V4?.netmask, [0xFF, 0, 0, 0])
        if let lo0V6 = systemInterfaces.first(where: {
            $0.isUp && $0.isLoopback && $0.family == .ipv6 && $0.address == ipv6([], 1)
        }) {
            XCTAssertEqual(lo0V6.netmask, [UInt8](repeating: 0xFF, count: 16))
        }
    }

    func testAChangeOfTheConnectionsPathIsReportedOnceAndOnlyWhileThePathIsLive() async throws {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        let connection = harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        connection.selectedPath = .relay
        endpoint.connection.resolve(connection)
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(
                generation: "boot:1", client: harness.engine.key.endpointID, addresses: [], relay: Self.relayA
            )
        )
        harness.select()
        try await eventually("the path comes up") { harness.reports == [.usable(generation: "boot:1")] }

        // A stream opened while the connection still runs through the relay.
        let early = try await harness.transport.openStream(for: harness.tag("boot:1"))

        // The relayed connection reaches a direct address: reported once.
        connection.movePath(to: .ipv4)
        connection.movePath(to: .ipv4)
        try await eventually("the upgrade is reported") {
            harness.reports == [.usable(generation: "boot:1"), .pathChanged(.ipv4)]
        }
        XCTAssertEqual(harness.transport.pathDiagnostics.current, .ipv4)
        // The change is a migration inside the one connection: nothing was
        // closed, the stream opened before it still carries bytes, and new
        // streams open on the same connection.
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        try await early.write(Data("still".utf8))
        _ = try await harness.transport.openStream(for: harness.tag("boot:1"))
        XCTAssertEqual(harness.engine.bound.count, 1)
        connection.movePath(to: .relay)
        try await eventually("the way back is reported") {
            harness.reports.last == .pathChanged(.relay)
        }
        XCTAssertEqual(harness.reports.count, 3)

        // Once the selection ends the watch is stopped, and a late change of
        // the old connection is reported to nobody.
        harness.transport.deselect()
        try await eventually("the watch is stopped") { harness.log.count(of: "watch.stop") == 1 }
        connection.movePath(to: .ipv6)
        try await Task.sleep(nanoseconds: 100_000_000)
        XCTAssertEqual(harness.reports.count, 3)
    }

    func testAnAnswerWithoutAKnownRelayBindsNoRelayAtAll() async throws {
        let harness = Harness()
        _ = try await harness.bringUp(
            generation: "boot:1",
            relay: ["policy": "public-trial-v2", "url": "https://aps1-1.relay.n0.iroh.link./"]
        )
        XCTAssertEqual(harness.engine.relayMaps, [[]])
        XCTAssertNil(harness.engine.bound[0].dials[0].relayURL)
    }

    func testAChangedRelayRetiresThePathAndALateDialForTheOldOneInstallsNothing() async throws {
        let harness = Harness()
        // Relay A and addresses, under boot:1.
        _ = try await harness.bringUp(generation: "boot:1", relay: Self.relayA)
        let old = try await harness.transport.openStream(for: harness.tag("boot:1"))

        // Relay B, same key and addresses, under the next generation: the
        // path is retired, then dialled again through B.
        let second = harness.engine.prepare()
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:2", client: harness.engine.key.endpointID, relay: Self.relayB)
        )
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("relay B is dialled") { second.dials.count == 1 }
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .lost(.superseded)])
        XCTAssertEqual(second.dials[0].relayURL, "https://use1-1.relay.n0.iroh.link./")
        await assertCancelled { try await old.write(Data("x".utf8)) }

        // The relay is withdrawn (B to null) while B's dial is still under
        // way: B's dial is given up, and what it produces late is closed.
        let third = harness.engine.prepare()
        third.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:3", client: harness.engine.key.endpointID)
        )
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the path without a relay comes up") {
            harness.reports == [.usable(generation: "boot:1"), .lost(.superseded), .usable(generation: "boot:3")]
        }
        second.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("B's late connection is closed") {
            harness.log.count(of: "connection.close") == 2
        }
        XCTAssertEqual(
            harness.engine.relayMaps,
            [DirectTrialRelay.publicTrialRelayURLs, DirectTrialRelay.publicTrialRelayURLs, []]
        )
        XCTAssertNil(third.dials[0].relayURL)
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:2", path: 9)) }
        _ = try await harness.transport.openStream(for: harness.tag("boot:3", path: 9))
    }

    func testARelayDialHasItsOwnLongerBoundAndADirectDialKeepsItsOwn() async throws {
        XCTAssertEqual(DirectIrohTiming().dialSeconds, 1.5)
        XCTAssertEqual(DirectIrohTiming().relayDialSeconds, 5)

        var timing = Harness.patientTiming
        timing.dialSeconds = 0.05
        let harness = Harness(timing: timing)
        let endpoint = harness.engine.prepare()
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(
                generation: "boot:1", client: harness.engine.key.endpointID, addresses: [], relay: Self.relayA
            )
        )
        harness.select()
        try await eventually("the instance is dialled through the relay") { endpoint.dials.count == 1 }
        // Well past the direct bound: the relay dial is still waiting.
        try await Task.sleep(nanoseconds: 300_000_000)
        XCTAssertEqual(harness.log.count(of: "endpoint.close"), 0)
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the relayed path is reported") {
            harness.reports == [.usable(generation: "boot:1")]
        }
    }

    func testARelayChangeUnderTheSameGenerationIsNotARenewal() async throws {
        let harness = Harness()
        _ = try await harness.bringUp(generation: "boot:1", relay: Self.relayA)
        // A policy-only or URL-only change the instance should have given a
        // new generation: the App still treats it as a new offer.
        let next = harness.engine.prepare()
        next.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID, relay: Self.relayB)
        )
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the path is retired and dialled again") {
            harness.reports == [.usable(generation: "boot:1"), .lost(.superseded), .usable(generation: "boot:1")]
        }
        XCTAssertEqual(harness.log.count(of: "bind"), 2)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
    }

    func testARelayOnlyAnswerThatIsWithdrawnEndsThePathAndThePublicOriginStays() async throws {
        let harness = Harness()
        _ = try await harness.bringUp(generation: "boot:1", addresses: [], relay: Self.relayA)
        // The instance has neither a relay nor an address any more.
        harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 60))
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the withdrawal is reported") {
            harness.reports == [.usable(generation: "boot:1"), .lost(.notReady), .answeredWithoutLink]
        }
        XCTAssertEqual(harness.scheduler.pending, [60])
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 9)) }
    }

    func testAnAnswerForAnotherInstanceNeitherBringsAPathUpNorTakesOneDown() async throws {
        let harness = Harness()
        _ = try await harness.bringUp(generation: "boot:1")
        let relay = try await harness.transport.openStream(for: harness.tag("boot:1"))

        // "No direct path", said for another instance and for another host.
        harness.rendezvous.answer(DirectIrohFixtures.unavailable(instanceID: "inst_2"))
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the refresh counts as failed") {
            harness.rendezvous.requests.count == 2 && harness.scheduler.pending.contains(15)
        }
        harness.rendezvous.answer(DirectIrohFixtures.unavailable(hostname: "bob-app.avibe.bot"))
        XCTAssertTrue(harness.scheduler.fire(15))
        try await eventually("the refresh counts as failed") {
            harness.rendezvous.requests.count == 3 && harness.scheduler.pending.contains(15)
        }

        // The selected instance's path is untouched, and its deadline too.
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        XCTAssertEqual(harness.scheduler.pending.filter { $0 == 300 }, [300])
        try await relay.write(Data("x".utf8))
        _ = try await harness.transport.openStream(for: harness.tag("boot:1"))
    }

    // MARK: The answer's lifetime

    func testAnAnswerIsNotUsedPastItsLifetimeAndOnlyANewAnswerRenewsIt() async throws {
        let harness = Harness()
        // What each stream reads first: the dial's probe, a relay, and the
        // probe after the renewal.
        let connection = try await harness.bringUp(
            generation: "boot:1",
            answers: [
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
            ]
        )
        let relay = try await harness.transport.openStream(for: harness.tag("boot:1", path: 2))

        // Every refresh fails. A failed refresh extends nothing.
        harness.rendezvous.fail(DirectRendezvousFetchError.failed)
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the refresh is tried again") {
            harness.rendezvous.requests.count == 2 && harness.scheduler.pending.contains(15)
        }
        harness.rendezvous.fail(DirectRendezvousFetchError.refused(status: 401))
        XCTAssertTrue(harness.scheduler.fire(15))
        try await eventually("the refresh is tried again") {
            harness.rendezvous.requests.count == 3 && harness.scheduler.pending.contains(15)
        }
        XCTAssertEqual(harness.scheduler.pending.filter { $0 == 300 }, [300])
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])

        // The answer runs out: new connections leave the path at once.
        harness.clock.now += 300
        XCTAssertTrue(harness.scheduler.fire(300))
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 3)) }

        // Nothing is probed under it: not for a failed candidate, and not
        // for a network change, which asks the rendezvous again instead.
        harness.transport.pathDidFail(for: harness.tag("boot:1", path: 3))
        harness.network.change()
        harness.rendezvous.fail(DirectRendezvousFetchError.failed)
        XCTAssertTrue(harness.scheduler.fire(0.5))
        try await eventually("the rendezvous is asked again") {
            harness.rendezvous.requests.count == 4 && harness.scheduler.pending.contains(15)
        }
        XCTAssertEqual(connection.streams.count, 2)
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
        // What the path already carries is not closed on the phone's timing.
        try await relay.write(Data("x".utf8))
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)

        // A newly accepted answer of the same generation renews it. The
        // path is probed, and only then usable again, on the same connection.
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID)
        )
        XCTAssertTrue(harness.scheduler.fire(15))
        try await eventually("the path is usable again") {
            harness.reports == [
                .usable(generation: "boot:1"),
                .verifying,
                .usable(generation: "boot:1"),
            ]
        }
        XCTAssertEqual(connection.streams.count, 3)
        XCTAssertEqual(harness.log.count(of: "bind"), 1)
        XCTAssertTrue(harness.scheduler.pending.contains(240))
        XCTAssertEqual(harness.scheduler.pending.filter { $0 == 300 }, [300])
        _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 3))
        try await relay.write(Data("y".utf8))

        // Run out again, and this time the connection ends. Whatever it
        // says of its end (here an idle time-out), the lease had run out
        // first: it did not die of its path.
        harness.clock.now += 300
        XCTAssertTrue(harness.scheduler.fire(300))
        XCTAssertEqual(harness.reports.count, 4)
        connection.drop()
        try await eventually("the loss is reported") {
            harness.reports.count == 5 && harness.reports.last == .lost(.leaseExpired)
        }
        await assertCancelled { try await relay.write(Data("z".utf8)) }
    }

    func testAnAnswerCountsFromWhenItWasAskedForAndOneThatArrivesTooLateIsNotAccepted() async throws {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        endpoint.connection.resolve(
            harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        )
        harness.select()
        try await eventually("the rendezvous is asked") { harness.rendezvous.held.count == 1 }

        // The answer arrives 100 seconds after it was asked for. The
        // instance issued it at some point in between, so its five minutes
        // are counted from the request: 200 seconds are left, and the
        // refresh is due in 140.
        harness.clock.now += 100
        harness.rendezvous.held[0].resolve(
            DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID)
        )
        try await eventually("the path comes up") {
            harness.reports == [.usable(generation: "boot:1")]
        }
        XCTAssertEqual(harness.scheduler.pending.sorted(), [30, 140, 200])

        // A refresh whose answer arrives after its own span is no answer.
        // By then the first answer has run out too, although its timer has
        // not fired: the path stops being usable, and the late answer does
        // not renew it, so nothing is probed.
        XCTAssertTrue(harness.scheduler.fire(140))
        try await eventually("the refresh is asked") { harness.rendezvous.held.count == 2 }
        harness.clock.now += 300
        harness.rendezvous.held[1].resolve(
            DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID)
        )
        try await eventually("the late answer is not accepted") {
            harness.scheduler.pending.contains(15)
        }
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
        XCTAssertEqual(harness.log.count(of: "open"), 1)
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1")) }

        // The same before any path: an answer that arrives too late is
        // never dialled.
        let second = Harness()
        second.select()
        try await eventually("the rendezvous is asked") { second.rendezvous.held.count == 1 }
        second.clock.now += 300
        second.rendezvous.held[0].resolve(
            DirectIrohFixtures.ready(generation: "boot:1", client: second.engine.key.endpointID)
        )
        try await eventually("the late answer is not accepted") {
            second.scheduler.pending == [0.25]
        }
        XCTAssertEqual(second.log.all, ["key"])
    }

    func testAnAnswerThatRunsOutWhileItIsDialledIsGivenUp() async throws {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        harness.select()
        try await eventually("the instance is dialled") { endpoint.dials.count == 1 }

        harness.clock.now += 300
        XCTAssertTrue(harness.scheduler.fire(300))
        try await eventually("the dial is closed") {
            harness.log.count(of: "endpoint.close") == 1
        }
        XCTAssertEqual(harness.scheduler.pending, [0.25])
        XCTAssertEqual(harness.reports, [])
    }

    // MARK: The lease is the clock's, not its timer's

    func testALeaseTheClockHasPassedIsNotUsedAlthoughItsTimerHasNotFired() async throws {
        let harness = Harness()
        let connection = try await harness.bringUp(generation: "boot:1")
        let relay = try await harness.transport.openStream(for: harness.tag("boot:1", path: 2))

        // A timer that fires before the deadline changes nothing.
        XCTAssertTrue(harness.scheduler.fire(300))
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        XCTAssertEqual(harness.scheduler.pending.filter { $0 == 300 }, [300])
        _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 2))

        // The clock passes the deadline. No timer fires.
        harness.clock.now += 300
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])

        // The next thing asked of the path finds the lease run out: no
        // stream, no probe for a failed candidate, none for a network
        // change, and `verifying` is reported at that moment.
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 3)) }
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
        harness.transport.pathDidFail(for: harness.tag("boot:1", path: 3))
        harness.network.change()
        harness.rendezvous.fail(DirectRendezvousFetchError.failed)
        let asked = harness.rendezvous.requests.count
        XCTAssertTrue(harness.scheduler.fire(0.5))
        try await eventually("the rendezvous is asked instead") {
            harness.rendezvous.requests.count == asked + 1 && harness.scheduler.pending.contains(15)
        }
        XCTAssertEqual(connection.streams.count, 3)
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])

        // What the path already carries stays, and the timer that fires
        // at last finds nothing left to do.
        try await relay.write(Data("x".utf8))
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        XCTAssertTrue(harness.scheduler.fire(300))
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
        XCTAssertEqual(harness.scheduler.pending.filter { $0 == 300 }, [])
    }

    func testNoStageOfADialStartsAfterItsLeaseRanOut() async throws {
        // In each case the clock passes the deadline while one stage is in
        // the binding, and the lease's timer does not fire. The stage ends
        // well, and the next one must not start.

        // The bind ends late: no connect.
        do {
            let harness = Harness()
            let gate = harness.engine.holdBinds()
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
            harness.select()
            try await eventually("the bind reaches the binding") { harness.log.count(of: "bind") == 1 }

            harness.clock.now += 300
            gate.resolve(())
            try await eventually("the endpoint is closed") {
                harness.log.count(of: "endpoint.close") == 1 && harness.scheduler.pending == [0.25]
            }
            try await Task.sleep(nanoseconds: 50_000_000)
            XCTAssertEqual(harness.log.count(of: "connect"), 0)
            XCTAssertEqual(harness.log.count(of: "open"), 0)
            XCTAssertEqual(harness.reports, [])
        }
        // The connect ends late: no probe is opened.
        do {
            let harness = Harness()
            let endpoint = harness.engine.prepare()
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
            harness.select()
            try await eventually("the instance is dialled") { endpoint.dials.count == 1 }

            harness.clock.now += 300
            endpoint.connection.resolve(
                harness.makeConnection(answers: [DirectIrohFakeConnection.established])
            )
            try await eventually("the late path is closed") {
                harness.log.count(of: "connection.close") == 1
                    && harness.log.count(of: "endpoint.close") == 1
                    && harness.scheduler.pending == [0.25]
            }
            try await Task.sleep(nanoseconds: 50_000_000)
            XCTAssertEqual(harness.log.count(of: "open"), 0)
            XCTAssertEqual(harness.log.count(of: "write"), 0)
            XCTAssertEqual(harness.reports, [])
        }
        // The probe's stream opens late: no CONNECT is written on it.
        do {
            let harness = Harness()
            let endpoint = harness.engine.prepare()
            let connection = harness.makeConnection(answers: [DirectIrohFakeConnection.established])
            let gate = connection.holdNextOpen()
            endpoint.connection.resolve(connection)
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
            harness.select()
            try await eventually("the probe's open reaches the binding") {
                harness.log.count(of: "open") == 1
            }

            harness.clock.now += 300
            gate.resolve(())
            try await eventually("the late stream and the path are closed") {
                harness.log.count(of: "reset") == 1
                    && harness.log.count(of: "connection.close") == 1
                    && harness.log.count(of: "endpoint.close") == 1
                    && harness.scheduler.pending == [0.25]
            }
            try await Task.sleep(nanoseconds: 50_000_000)
            XCTAssertEqual(harness.log.count(of: "write"), 0)
            XCTAssertEqual(harness.log.count(of: "read"), 0)
            XCTAssertEqual(harness.reports, [])
        }
    }

    func testAStageThatWasSetGoingStartsNothingOnceItsDialHasEnded() async throws {
        // In each case the bind's task is under way and has not reached
        // the binding: it is held where it asks whether it may start. The
        // dial ends meanwhile. The lease is still good for minutes, so only
        // the dial's ending keeps the bind from starting.
        var impatient = Harness.patientTiming
        impatient.bindSeconds = 0.05

        // The dial's own bound ends it, and then the instance withdraws.
        do {
            let harness = Harness(timing: impatient)
            let hold = harness.clock.holdNextBackgroundRead()
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
            harness.select()
            try await hold.reached.wait()
            try await eventually("the dial gives up and sets its retry") {
                harness.scheduler.pending == [0.25]
            }
            harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 90))
            XCTAssertTrue(harness.scheduler.fire(0.25))
            try await eventually("the instance's wait is kept") { harness.scheduler.pending == [90] }

            hold.release()
            try await Task.sleep(nanoseconds: 150_000_000)
            XCTAssertEqual(harness.log.all, ["key"])
            XCTAssertEqual(harness.reports, [.answeredWithoutLink, .answeredWithoutLink])
            XCTAssertEqual(harness.scheduler.pending, [90])
        }
        // The dial's own bound ends it, and then the selection ends.
        do {
            let harness = Harness(timing: impatient)
            let hold = harness.clock.holdNextBackgroundRead()
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
            harness.select()
            try await hold.reached.wait()
            try await eventually("the dial gives up and sets its retry") {
                harness.scheduler.pending == [0.25]
            }
            harness.transport.deselect()

            hold.release()
            try await Task.sleep(nanoseconds: 150_000_000)
            XCTAssertEqual(harness.log.all, ["key"])
            XCTAssertEqual(harness.scheduler.pending, [])
        }
        // The dial is still waiting for its bind when the instance
        // withdraws, and when the App goes to the background.
        do {
            let harness = Harness()
            let hold = harness.clock.holdNextBackgroundRead()
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
            harness.select()
            try await hold.reached.wait()
            harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 90))
            XCTAssertTrue(harness.scheduler.fire(240))
            try await eventually("the instance's wait is kept") { harness.scheduler.pending == [90] }

            hold.release()
            try await Task.sleep(nanoseconds: 150_000_000)
            XCTAssertEqual(harness.log.all, ["key"])
            XCTAssertEqual(harness.reports, [.answeredWithoutLink])
        }
        do {
            let harness = Harness()
            let hold = harness.clock.holdNextBackgroundRead()
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
            harness.select()
            try await hold.reached.wait()
            harness.notifications.post(name: UIApplication.didEnterBackgroundNotification, object: nil)

            hold.release()
            try await Task.sleep(nanoseconds: 150_000_000)
            XCTAssertEqual(harness.log.all, ["key"])
            XCTAssertEqual(harness.scheduler.pending, [])
        }
    }

    func testARenewalWhileAProbeIsUnderWayReplacesTheProbeAndKeepsThePath() async throws {
        // A probe for a failed candidate.
        do {
            let harness = Harness()
            // What each stream reads first, in the order the streams open:
            // the dial's probe, a relay, and the replacement probe. The
            // first probe's stream opens last, and late.
            let connection = try await harness.bringUp(
                generation: "boot:1",
                answers: [
                    DirectIrohFakeConnection.established,
                    DirectIrohFakeConnection.established,
                    DirectIrohFakeConnection.established,
                ]
            )
            try await eventually("the dial's probe is abandoned") {
                harness.log.count(of: "reset") == 1
            }
            let relay = try await harness.transport.openStream(for: harness.tag("boot:1", path: 2))
            let gate = connection.holdNextOpen()
            harness.transport.pathDidFail(for: harness.tag("boot:1", path: 2))
            try await eventually("the probe's open reaches the binding") {
                harness.log.count(of: "open") == 3
            }

            // Inside the first lease, an answer of the same generation is
            // accepted. The probe under way is retired with the lease it
            // ran under, and the same question is asked under the new one.
            harness.clock.now += 100
            harness.rendezvous.answer(
                DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID)
            )
            XCTAssertTrue(harness.scheduler.fire(240))
            try await eventually("the replacement probe is answered") {
                harness.log.count(of: "open") == 4 && harness.scheduler.pending.contains(1)
            }

            // The clock passes the first lease's deadline, inside the
            // second. The first probe's stream opens at last: it is
            // abandoned, nothing more of that probe starts, and its end is
            // no verdict on the path.
            harness.clock.now += 250
            gate.resolve(())
            try await eventually("the late stream is abandoned") {
                harness.log.count(of: "reset") == 3
            }
            try await Task.sleep(nanoseconds: 100_000_000)
            XCTAssertEqual(harness.log.count(of: "write"), 2)
            XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
            XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
            try await relay.write(Data("x".utf8))
            _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 2))
        }
        // A probe after a network change.
        do {
            let harness = Harness()
            // The dial's probe, then the replacement probe.
            let connection = try await harness.bringUp(
                generation: "boot:1",
                answers: [
                    DirectIrohFakeConnection.established,
                    DirectIrohFakeConnection.established,
                ]
            )
            try await eventually("the dial's probe is abandoned") {
                harness.log.count(of: "reset") == 1
            }
            let gate = connection.holdNextOpen()
            harness.network.change()
            XCTAssertTrue(harness.scheduler.fire(0.5))
            try await eventually("the verification reaches the binding") {
                harness.log.count(of: "open") == 2
            }

            harness.clock.now += 100
            harness.rendezvous.answer(
                DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID)
            )
            XCTAssertTrue(harness.scheduler.fire(240))
            try await eventually("the replacement verification passes") {
                harness.reports == [
                    .usable(generation: "boot:1"),
                    .verifying,
                    .usable(generation: "boot:1"),
                ]
            }

            harness.clock.now += 250
            gate.resolve(())
            try await eventually("the late stream is abandoned") {
                harness.log.count(of: "reset") == 3
            }
            try await Task.sleep(nanoseconds: 100_000_000)
            XCTAssertEqual(harness.reports.count, 3)
            XCTAssertEqual(harness.log.count(of: "write"), 2)
            XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
            XCTAssertEqual(connection.streams.count, 3)
        }
    }

    func testNoStageOfADialStartsAfterItWasWithdrawn() async throws {
        // The instance withdraws its endpoint while the bind is in the
        // binding. The bind ends well afterwards: nothing follows it.
        do {
            let harness = Harness()
            let gate = harness.engine.holdBinds()
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
            harness.select()
            try await eventually("the bind reaches the binding") { harness.log.count(of: "bind") == 1 }

            harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 90))
            XCTAssertTrue(harness.scheduler.fire(240))
            try await eventually("the instance's wait is kept") { harness.scheduler.pending == [90] }
            gate.resolve(())
            try await eventually("the late endpoint is closed") {
                harness.log.count(of: "endpoint.close") == 1
            }
            try await Task.sleep(nanoseconds: 50_000_000)
            XCTAssertEqual(harness.log.count(of: "connect"), 0)
            XCTAssertEqual(harness.reports, [.answeredWithoutLink])
            XCTAssertEqual(harness.scheduler.pending, [90])
        }
        // The selection ends while the bind is in the binding.
        do {
            let harness = Harness()
            let gate = harness.engine.holdBinds()
            harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
            harness.select()
            try await eventually("the bind reaches the binding") { harness.log.count(of: "bind") == 1 }

            harness.transport.deselect()
            gate.resolve(())
            try await eventually("the late endpoint is closed") {
                harness.log.count(of: "endpoint.close") == 1
            }
            try await Task.sleep(nanoseconds: 50_000_000)
            XCTAssertEqual(harness.log.count(of: "connect"), 0)
            XCTAssertEqual(harness.scheduler.pending, [])
        }
    }

    func testAProbeAndAnOpenThatWereDueStartNothingOnceTheLeaseRanOut() async throws {
        // A probe that was set going, and has not reached the binding when
        // the clock passes the deadline.
        do {
            let harness = Harness()
            let connection = try await harness.bringUp(generation: "boot:1")
            harness.network.change()
            // The timer starts the probe's task; the clock moves before
            // that task runs.
            XCTAssertTrue(harness.scheduler.fire(0.5))
            harness.clock.now += 300
            try await Task.sleep(nanoseconds: 100_000_000)
            XCTAssertEqual(connection.streams.count, 1)
            XCTAssertEqual(harness.log.count(of: "open"), 1)
            XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
            XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        }
        // A stream that was admitted on the main actor, and whose open has
        // not reached the binding when the clock passes the deadline: the
        // admission reads the clock once, and the clock moves right after.
        do {
            let harness = Harness()
            let connection = try await harness.bringUp(generation: "boot:1")
            let relay = try await harness.transport.openStream(for: harness.tag("boot:1"))
            XCTAssertEqual(connection.streams.count, 2)

            harness.clock.advance(by: 300, afterReads: 1)
            await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1")) }
            XCTAssertEqual(harness.clock.now, 1_300)
            XCTAssertEqual(connection.streams.count, 2)
            XCTAssertEqual(harness.log.count(of: "open"), 2)
            // The relay that was already there is untouched.
            try await relay.write(Data("x".utf8))
            XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        }
    }

    func testAProbeThatEndsAfterTheLeaseRanOutReportsNothing() async throws {
        let harness = Harness()
        // The dial's probe, then the verification's.
        let connection = try await harness.bringUp(
            generation: "boot:1",
            answers: [
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
            ]
        )
        try await eventually("the dial's probe is abandoned") {
            harness.log.count(of: "reset") == 1
        }
        let gate = connection.holdNextOpen()
        harness.network.change()
        XCTAssertTrue(harness.scheduler.fire(0.5))
        try await eventually("the verification reaches the binding") {
            harness.log.count(of: "open") == 2
        }

        // The clock passes the deadline while the probe is under way, and
        // the probe then passes.
        harness.clock.now += 300
        gate.resolve(())
        try await eventually("the probe has ended") { harness.log.count(of: "reset") == 2 }
        try await Task.sleep(nanoseconds: 100_000_000)
        // Its stream opened late, so no CONNECT was written on it: the
        // only one is the dial's.
        XCTAssertEqual(harness.log.count(of: "write"), 1)
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 9)) }
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
    }

    func testAStreamThatOpensAfterTheLeaseRanOutIsAbandoned() async throws {
        let harness = Harness()
        let connection = try await harness.bringUp(generation: "boot:1")
        try await eventually("the probe's stream is abandoned") {
            harness.log.count(of: "reset") == 1
        }
        let gate = connection.holdNextOpen()
        let opening = Task<DirectIrohByteStream, Error> {
            try await harness.transport.openStream(for: harness.tag("boot:1"))
        }
        try await eventually("the open reaches the binding") { harness.log.count(of: "open") == 2 }

        harness.clock.now += 300
        gate.resolve(())
        let outcome = await directIrohOutcome(of: opening)
        XCTAssertEqual(Self.failure(of: outcome) as? DirectIrohError, .stale)
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
        try await eventually("the late stream is abandoned") {
            harness.log.count(of: "reset") == 2
        }
    }

    func testAnAnswerAfterTheClockPassedTheLeaseRenewsOnlyThroughAProbe() async throws {
        // A fresh answer of the same generation: its timer never fired.
        let harness = Harness()
        let connection = try await harness.bringUp(
            generation: "boot:1",
            answers: [
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
            ]
        )
        harness.clock.now += 300
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID)
        )
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the path is probed and usable again") {
            harness.reports == [
                .usable(generation: "boot:1"),
                .verifying,
                .usable(generation: "boot:1"),
            ]
        }
        XCTAssertEqual(connection.streams.count, 2)
        XCTAssertEqual(harness.log.count(of: "bind"), 1)
        XCTAssertEqual(harness.rendezvous.requests.count, 2)

        // A refresh that fails after the clock passed the lease.
        let failing = Harness()
        _ = try await failing.bringUp(generation: "boot:1")
        failing.clock.now += 300
        failing.rendezvous.fail(DirectRendezvousFetchError.failed)
        XCTAssertTrue(failing.scheduler.fire(240))
        try await eventually("the refresh is tried again") {
            failing.rendezvous.requests.count == 2 && failing.scheduler.pending.contains(15)
        }
        XCTAssertEqual(failing.reports, [.usable(generation: "boot:1"), .verifying])
        XCTAssertEqual(failing.log.count(of: "open"), 1)
    }

    func testAnAnswerAcceptedDuringADialReplacesItAndTheOldDialIsClosed() async throws {
        let harness = Harness()
        let first = harness.engine.prepare()
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        harness.select()
        try await eventually("the instance is dialled") { first.dials.count == 1 }

        // The refresh comes round while the first dial is still under way.
        let second = harness.engine.prepare()
        second.connection.resolve(
            harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        )
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the new answer's path comes up") {
            harness.reports == [.usable(generation: "boot:1")]
        }
        try await eventually("the first dial's endpoint is closed") {
            harness.log.count(of: "endpoint.close") == 1
        }

        // What the first dial still produces is closed, not used.
        first.connection.resolve(
            harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        )
        try await eventually("the first dial's connection is closed") {
            harness.log.count(of: "connection.close") == 1
        }
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        XCTAssertEqual(harness.log.count(of: "bind"), 2)
        // The first dial never borrowed the second answer: it opened no
        // probe of its own. The one open is the second dial's.
        XCTAssertEqual(harness.log.count(of: "open"), 1)
        XCTAssertEqual(harness.scheduler.pending.sorted(), [30, 240, 300])
        _ = try await harness.transport.openStream(for: harness.tag("boot:1"))
    }

    func testAnUnavailableAnswerDuringADialEndsTheDial() async throws {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        harness.select()
        try await eventually("the instance is dialled") { endpoint.dials.count == 1 }

        // The refresh comes round while the dial is still under way, and
        // the instance has withdrawn its endpoint.
        harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 90))
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the dial is closed and the instance's wait is kept") {
            harness.log.count(of: "endpoint.close") == 1 && harness.scheduler.pending == [90]
        }

        // What the dial still produces is closed, never reported.
        endpoint.connection.resolve(
            harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        )
        try await eventually("the late connection is closed") {
            harness.log.count(of: "connection.close") == 1
        }
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(harness.reports, [.answeredWithoutLink])
        XCTAssertEqual(harness.scheduler.pending, [90])
    }

    func testARefreshThatFailsDuringADialLeavesTheDialAndItsLease() async throws {
        let harness = Harness()
        let endpoint = harness.engine.prepare()
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: harness.engine.key.endpointID))
        harness.select()
        try await eventually("the instance is dialled") { endpoint.dials.count == 1 }

        harness.rendezvous.fail(DirectRendezvousFetchError.failed)
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the refresh is tried again soon") {
            harness.rendezvous.requests.count == 2 && harness.scheduler.pending.sorted() == [15, 300]
        }
        // The same for an answer that is not accepted: one for another
        // instance.
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(client: harness.engine.key.endpointID, instanceID: "inst_2")
        )
        XCTAssertTrue(harness.scheduler.fire(15))
        try await eventually("the refresh is tried again soon") {
            harness.rendezvous.requests.count == 3 && harness.scheduler.pending.sorted() == [15, 300]
        }
        XCTAssertEqual(harness.log.count(of: "endpoint.close"), 0)
        XCTAssertEqual(harness.log.count(of: "bind"), 1)

        endpoint.connection.resolve(
            harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        )
        try await eventually("the dial's path comes up") {
            harness.reports == [.usable(generation: "boot:1")]
        }
        XCTAssertEqual(harness.scheduler.pending.sorted(), [15, 30, 300])
    }

    // MARK: Streams

    func testAStreamOpensOnlyUnderCurrentTags() async throws {
        let harness = Harness()
        let connection = try await harness.bringUp(generation: "boot:1")

        let stream = try await harness.transport.openStream(for: harness.tag("boot:1", path: 3))
        XCTAssertEqual(connection.streams.count, 2)
        try await stream.write(Data("abc".utf8))
        XCTAssertEqual(connection.streams[1].send.written, Data("abc".utf8))

        // Another selection, another generation.
        await assertStale {
            _ = try await harness.transport.openStream(
                for: DirectIrohStreamTag(
                    selection: DirectIrohFixtures.selection(2),
                    rendezvousGeneration: "boot:1",
                    pathGeneration: 3
                )
            )
        }
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:0", path: 3)) }
        XCTAssertEqual(connection.streams.count, 2)

        // After the selection ends, nothing opens.
        harness.transport.deselect()
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 3)) }
        await assertCancelled { try await stream.write(Data("x".utf8)) }
        XCTAssertEqual(connection.streams.count, 2)
    }

    func testAStreamThatOpensAfterItsPathEndedIsAbandonedNotReturned() async throws {
        let harness = Harness()
        let connection = try await harness.bringUp(generation: "boot:1")
        let gate = connection.holdNextOpen()
        // The probe's own stream is abandoned first.
        try await eventually("the probe's stream is abandoned") {
            harness.log.count(of: "reset") == 1
        }
        let resets = 1

        let opening = Task<DirectIrohByteStream, Error> {
            try await harness.transport.openStream(for: harness.tag("boot:1"))
        }
        try await eventually("the open reaches the binding") { harness.log.count(of: "open") == 2 }

        harness.transport.deselect()
        gate.resolve(())
        let outcome = await directIrohOutcome(of: opening)
        XCTAssertEqual(Self.failure(of: outcome) as? DirectIrohError, .stale)
        try await eventually("the late stream is abandoned") {
            harness.log.count(of: "reset") == resets + 1
        }
    }

    func testAStreamThatOpensAcrossANetworkChangeOfItsPathIsAbandoned() async throws {
        let harness = Harness()
        // What each stream reads first, in the order the streams open: the
        // dial's probe, a relay, and the verification's probe. The held
        // stream opens last.
        let connection = try await harness.bringUp(
            generation: "boot:1",
            answers: [
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
            ]
        )
        try await eventually("the probe's stream is abandoned") {
            harness.log.count(of: "reset") == 1
        }
        let relay = try await harness.transport.openStream(for: harness.tag("boot:1", path: 6))
        let gate = connection.holdNextOpen()
        let opening = Task<DirectIrohByteStream, Error> {
            try await harness.transport.openStream(for: harness.tag("boot:1", path: 7))
        }
        try await eventually("the open reaches the binding") { harness.log.count(of: "open") == 3 }

        // The network changes and the same path verifies again, all while
        // the binding is still opening the stream.
        harness.network.change()
        XCTAssertTrue(harness.scheduler.fire(0.5))
        try await eventually("the path is usable again") {
            harness.reports == [
                .usable(generation: "boot:1"),
                .verifying,
                .usable(generation: "boot:1"),
            ]
        }

        // The stream was asked under a tag from before the change: it is
        // abandoned although its path is usable again.
        gate.resolve(())
        let outcome = await directIrohOutcome(of: opening)
        XCTAssertEqual(Self.failure(of: outcome) as? DirectIrohError, .stale)
        try await eventually("the late stream is abandoned") {
            harness.log.count(of: "reset") == 3
        }
        XCTAssertEqual(connection.streams.count, 4)
        // The relay that was already there is untouched, and a tag from
        // after the change opens.
        try await relay.write(Data("x".utf8))
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 8))
    }

    func testAStreamThatOpensAcrossTheRenewalOfItsAnswerIsAbandoned() async throws {
        let harness = Harness()
        // The dial's probe, a relay, and the probe after the renewal.
        let connection = try await harness.bringUp(
            generation: "boot:1",
            answers: [
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
            ]
        )
        try await eventually("the probe's stream is abandoned") {
            harness.log.count(of: "reset") == 1
        }
        let relay = try await harness.transport.openStream(for: harness.tag("boot:1", path: 6))
        let gate = connection.holdNextOpen()
        let opening = Task<DirectIrohByteStream, Error> {
            try await harness.transport.openStream(for: harness.tag("boot:1", path: 7))
        }
        try await eventually("the open reaches the binding") { harness.log.count(of: "open") == 3 }

        // The answer runs out and is renewed on the same connection, all
        // while the binding is still opening the stream.
        harness.clock.now += 300
        XCTAssertTrue(harness.scheduler.fire(300))
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .verifying])
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:1", client: harness.engine.key.endpointID)
        )
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the path is usable again") {
            harness.reports == [
                .usable(generation: "boot:1"),
                .verifying,
                .usable(generation: "boot:1"),
            ]
        }
        XCTAssertEqual(harness.log.count(of: "bind"), 1)

        gate.resolve(())
        let outcome = await directIrohOutcome(of: opening)
        XCTAssertEqual(Self.failure(of: outcome) as? DirectIrohError, .stale)
        try await eventually("the late stream is abandoned") {
            harness.log.count(of: "reset") == 3
        }
        XCTAssertEqual(connection.streams.count, 4)
        try await relay.write(Data("x".utf8))
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 8))
    }

    func testACancelledOpenEndsAtOnceAndItsLateStreamIsAbandoned() async throws {
        let harness = Harness()
        let connection = try await harness.bringUp(generation: "boot:1")
        let gate = connection.holdNextOpen()
        // The probe's own stream is abandoned first.
        try await eventually("the probe's stream is abandoned") {
            harness.log.count(of: "reset") == 1
        }
        let resets = 1

        let opening = Task<DirectIrohByteStream, Error> {
            try await harness.transport.openStream(for: harness.tag("boot:1"))
        }
        try await eventually("the open reaches the binding") { harness.log.count(of: "open") == 2 }

        // The binding grants no stream; the caller's bound passes.
        opening.cancel()
        let outcome = await directIrohOutcome(of: opening)
        XCTAssertTrue(Self.failure(of: outcome) is CancellationError)

        gate.resolve(())
        try await eventually("the late stream is abandoned") {
            harness.log.count(of: "reset") == resets + 1
        }
        // The path is untouched.
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
    }

    func testPathGenerationsAreComparedWithinOneSelectionOnly() async throws {
        let harness = Harness()
        // The dial's probe, a relay, and the verification's probe.
        _ = try await harness.bringUp(
            generation: "boot:1",
            answers: [
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
                DirectIrohFakeConnection.established,
            ]
        )
        _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 50))
        harness.network.change()
        XCTAssertTrue(harness.scheduler.fire(0.5))
        try await eventually("the path is usable again") { harness.reports.count == 3 }
        // Within the selection, a tag from before the change is stale.
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1", path: 50)) }
        let old = harness.tag("boot:9", path: 99)

        // Another runtime opens. Nothing is assumed about how its tags are
        // numbered: a low number opens, and a tag of the selection before
        // does not, whatever its number.
        let endpoint = harness.engine.prepare()
        endpoint.connection.resolve(
            harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        )
        harness.rendezvous.answer(
            DirectIrohFixtures.ready(generation: "boot:9", client: harness.engine.key.endpointID)
        )
        harness.select(DirectIrohFixtures.selection(2))
        try await eventually("the new selection's path comes up") {
            harness.reports.last == .usable(generation: "boot:9") && harness.reports.count == 4
        }
        _ = try await harness.transport.openStream(for: harness.tag("boot:9", path: 0))
        await assertStale { _ = try await harness.transport.openStream(for: old) }
    }

    // MARK: Losses are reported first

    /// Every loss of a live path is reported before any of its streams or
    /// its connection is closed: whoever hears the report closes and counts
    /// the relays the path carried in that turn, and a stream closed first
    /// would look to it as one that ended on its own.
    func testALossIsReportedBeforeItsStreamsAndItsConnectionAreClosed() async throws {
        enum Loss: CaseIterable {
            case background
            case unavailable
            case replacement
            case connectionClosed
        }
        for loss in Loss.allCases {
            let harness = Harness()
            let connection = try await harness.bringUp(generation: "boot:1")
            let stream = try await harness.transport.openStream(for: harness.tag("boot:1"))
            switch loss {
            case .background:
                harness.notifications.post(
                    name: UIApplication.didEnterBackgroundNotification,
                    object: nil
                )
            case .unavailable:
                harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 60))
                XCTAssertTrue(harness.scheduler.fire(240), "\(loss)")
            case .replacement:
                harness.engine.prepare().connection.resolve(
                    harness.makeConnection(answers: [DirectIrohFakeConnection.established])
                )
                harness.rendezvous.answer(
                    DirectIrohFixtures.ready(generation: "boot:2", client: harness.engine.key.endpointID)
                )
                XCTAssertTrue(harness.scheduler.fire(240), "\(loss)")
            case .connectionClosed:
                connection.drop()
            }
            try await eventually("the loss is reported: \(loss)") {
                harness.reports.count >= 2
            }
            // The background says so: the App handles it as its own. Every
            // other loss carries its own cause.
            let expected: DirectIrohReport
            switch loss {
            case .background: expected = .lostToBackground
            case .unavailable: expected = .lost(.notReady)
            case .replacement: expected = .lost(.superseded)
            case .connectionClosed: expected = .lost(.idle)
            }
            XCTAssertEqual(harness.reports[1], expected, "\(loss)")
            // Nothing of the path was closed when the loss was reported.
            XCTAssertEqual(
                harness.logAtReports[1].filter { $0 == "connection.close" },
                [],
                "\(loss)"
            )
            // Then all of it was.
            XCTAssertEqual(harness.log.count(of: "connection.close"), 1, "\(loss)")
            await assertCancelled { try await stream.write(Data("x".utf8)) }
        }
    }

    /// Whatever the report of a loss leads to, in its own turn, owns what
    /// it started: the transport closes the lost path and does nothing
    /// more. A return to the foreground keeps its watch and its request,
    /// another selection keeps its own, and an answer for the old selection
    /// schedules nothing.
    func testWhatALossReportLeadsToIsNotUndoneByTheLoss() async throws {
        enum Reentry: CaseIterable {
            case foregroundFromBackground
            case foregroundAndAnotherSelectionFromBackground
            case anotherSelectionFromAnUnavailableAnswer
        }
        for reentry in Reentry.allCases {
            let harness = Harness()
            _ = try await harness.bringUp(generation: "boot:1")
            let asked = harness.rendezvous.requests.count
            harness.onReport = { [unowned harness] report in
                guard report == .lost(.notReady) || report == .lostToBackground else {
                    return
                }
                harness.onReport = nil
                switch reentry {
                case .foregroundFromBackground:
                    harness.notifications.post(
                        name: UIApplication.willEnterForegroundNotification,
                        object: nil
                    )
                case .foregroundAndAnotherSelectionFromBackground:
                    harness.notifications.post(
                        name: UIApplication.willEnterForegroundNotification,
                        object: nil
                    )
                    harness.select(DirectIrohFixtures.selection(2))
                case .anotherSelectionFromAnUnavailableAnswer:
                    harness.select(DirectIrohFixtures.selection(2))
                }
            }
            switch reentry {
            case .foregroundFromBackground, .foregroundAndAnotherSelectionFromBackground:
                harness.notifications.post(
                    name: UIApplication.didEnterBackgroundNotification,
                    object: nil
                )
            case .anotherSelectionFromAnUnavailableAnswer:
                harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 60))
                XCTAssertTrue(harness.scheduler.fire(240), "\(reentry)")
            }
            try await eventually("the request after the report is made: \(reentry)") {
                harness.rendezvous.requests.count == asked + (reentry == .anotherSelectionFromAnUnavailableAnswer ? 2 : 1)
            }
            // The lost path is closed, once.
            XCTAssertEqual(harness.log.count(of: "connection.close"), 1, "\(reentry)")
            // The work the report started is still there.
            XCTAssertTrue(harness.network.isWatching, "\(reentry)")
            XCTAssertEqual(
                harness.rendezvous.requests.last?.selection,
                reentry == .foregroundFromBackground
                    ? DirectIrohFixtures.selection(1)
                    : DirectIrohFixtures.selection(2),
                "\(reentry)"
            )
            XCTAssertEqual(harness.rendezvous.held.count, 1, "\(reentry)")
            // The old answer's "ask again in 60 seconds" was not scheduled.
            XCTAssertFalse(harness.scheduler.pending.contains(60), "\(reentry)")
        }
    }

    // MARK: The background

    func testNothingLivesInTheBackground() async throws {
        let harness = Harness()
        _ = try await harness.bringUp(generation: "boot:1")
        let stream = try await harness.transport.openStream(for: harness.tag("boot:1"))

        harness.notifications.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1"), .lostToBackground])
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        try await eventually("the endpoint is closed") {
            harness.log.count(of: "endpoint.close") == 1
        }
        XCTAssertFalse(harness.network.isWatching)
        XCTAssertEqual(harness.scheduler.pending, [])
        await assertCancelled { try await stream.write(Data("x".utf8)) }

        // A selection made in the background waits for the foreground.
        let asked = harness.rendezvous.requests.count
        harness.select(DirectIrohFixtures.selection(2))
        harness.network.change()
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(harness.rendezvous.requests.count, asked)
        XCTAssertEqual(harness.scheduler.pending, [])

        harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 60))
        harness.notifications.post(name: UIApplication.willEnterForegroundNotification, object: nil)
        try await eventually("the rendezvous is asked on the return") {
            harness.rendezvous.requests.count == asked + 1 && harness.scheduler.pending == [60]
        }
        XCTAssertEqual(harness.rendezvous.requests.last?.selection, DirectIrohFixtures.selection(2))
        XCTAssertTrue(harness.network.isWatching)
        XCTAssertEqual(harness.log.count(of: "bind"), 1)
    }

    func testATransportCreatedInTheBackgroundDoesNothingUntilTheForeground() async throws {
        let harness = Harness(isInBackground: true)
        harness.select()
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(harness.rendezvous.requests, [])
        XCTAssertEqual(harness.log.all, [])
        XCTAssertFalse(harness.network.isWatching)

        harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 60))
        harness.notifications.post(name: UIApplication.willEnterForegroundNotification, object: nil)
        try await eventually("the rendezvous is asked") { harness.scheduler.pending == [60] }
        XCTAssertEqual(harness.log.all, ["key"])
    }

    // MARK: The kept key

    func testTheKeptKeyOfTheAccountAndInstanceIsSentAndBoundAndALaunchKeyOnlyWhereNoneCanBeRead() async throws {
        let kept = DirectIrohLaunchKey(
            secret: Data(repeating: 9, count: 32),
            endpointID: DirectEndpointID(bytes: Data(repeating: 0xEE, count: 32))!
        )
        var asked: [DirectIrohSelection] = []
        var readable = true
        let harness = Harness(keptKey: { selection in
            asked.append(selection)
            return readable ? kept : nil
        })
        let selection = DirectIrohSelection(
            number: 1,
            instanceID: DirectIrohFixtures.selection(1).instanceID,
            host: DirectIrohFixtures.selection(1).host,
            storeIdentifier: DirectIrohFixtures.selection(1).storeIdentifier,
            accountID: "acct_1"
        )
        let endpoint = harness.engine.prepare()
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: kept.endpointID))
        harness.select(selection)
        try await eventually("the instance is dialled") { endpoint.dials.count == 1 }
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        // The kept key, for this selection's account and instance: asked for, sent, and bound.
        // No key was made for the launch.
        XCTAssertEqual(asked.map(\.accountID), ["acct_1"])
        XCTAssertEqual(harness.rendezvous.requests.map(\.clientEndpointID), [kept.endpointID])
        XCTAssertEqual(harness.engine.secrets, [kept.secret])
        XCTAssertFalse(harness.log.all.contains("key"))

        // A renewal names the key the connection was made with, whatever the Keychain can give by
        // then: the admission it extends is that key's.
        readable = false
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: kept.endpointID))
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the answer is asked again") { harness.rendezvous.requests.count == 2 }
        XCTAssertEqual(harness.rendezvous.requests.map(\.clientEndpointID), [kept.endpointID, kept.endpointID])
        XCTAssertEqual(asked.count, 1)
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])

        // Another selection while the Keychain cannot be read (the iPhone is locked): the key of
        // this launch, as before.
        harness.transport.deselect()
        harness.rendezvous.answer(DirectIrohFixtures.unavailable(retryAfterSeconds: 60))
        harness.select(selection)
        try await eventually("the instance is asked with the launch key") {
            harness.rendezvous.requests.last?.clientEndpointID == harness.engine.key.endpointID
        }
        XCTAssertTrue(harness.log.all.contains("key"))
    }

    // MARK: The remembered endpoint

    /// The App's memory as the transport sees it, with the public name's
    /// answer held until the test gives it.
    @MainActor
    private final class Memory {
        static let kept = DirectIrohLaunchKey(
            secret: Data(repeating: 9, count: 32),
            endpointID: DirectEndpointID(bytes: Data(repeating: 0xEE, count: 32))!
        )
        static let tag = String(repeating: "1f", count: 16)
        static let remembered = DirectRendezvousOffer(
            generation: "boot:1",
            endpointID: DirectIrohFixtures.instanceEndpoint,
            addresses: [DirectCandidateAddress.admit(kind: "lan", address: "192.168.1.20:51234")!],
            relay: nil,
            lifetimeSeconds: 300,
            isLasting: true,
            signIn: tag
        )
        static let otherEndpoint = DirectEndpointID(bytes: Data(repeating: 0xBC, count: 32))!

        var offer: DirectRendezvousOffer?
        /// The public name said yes for `offer` within the last quarter of an hour.
        var recently = false
        var unconfirmed = false
        /// The endpoint a path from memory has carried to since the public name's last yes
        /// for it. Kept with the keys: it is here after the path, the stay and the process.
        var mark: DirectEndpointID?
        /// Whether the mark can be written (the Keychain is open).
        var canMark = true
        /// Whether the Keychain can be read at all.
        var readable = true
        /// Whether the page's store is the one in use, so that it can be cleaned.
        var canClean = true
        private(set) var events: [String] = []
        private(set) var asked: [DirectIrohPending<DirectHomeConfirmation>] = []

        var seam: DirectIrohMemory {
            DirectIrohMemory(
                remembered: { [unowned self] _ in
                    self.offer.map { DirectIrohRemembered(offer: $0, confirmedRecently: self.recently) }
                },
                remember: { [unowned self] _, offer in
                    self.events.append("remember \(offer.generation)")
                    self.offer = offer
                    return self.unconfirmed
                },
                forget: { [unowned self] _ in
                    self.events.append("forget")
                    self.offer = nil
                },
                reject: { [unowned self] _, endpointID in
                    self.events.append("reject")
                    if self.offer?.endpointID == endpointID {
                        self.offer = nil
                    }
                },
                carried: { [unowned self] _ in
                    guard self.readable else {
                        return .unreadable
                    }
                    return self.mark.map { .endpoint($0) } ?? .nothing
                },
                carrying: { [unowned self] _, endpointID in
                    guard self.canMark, self.mark == nil || self.mark == endpointID else {
                        self.events.append("mark refused")
                        return false
                    }
                    self.events.append("mark")
                    self.mark = endpointID
                    return true
                },
                unmark: { [unowned self] _, endpointID in
                    self.events.append("unmark")
                    if self.mark == endpointID {
                        self.mark = nil
                    }
                },
                confirm: { [unowned self] host, endpointID in
                    await self.ask(host, endpointID)
                },
                confirmed: { [unowned self] _, endpointID in
                    self.events.append("confirmed")
                    if self.mark == endpointID {
                        self.mark = nil
                    }
                },
                dialledLocally: { [unowned self] in self.events.append("local") },
                fault: { [unowned self] fault, source in self.events.append("fault \(fault.rawValue) \(source.rawValue)") },
                notHome: { [unowned self] _, cleaned in
                    guard self.canClean else {
                        self.events.append("reload refused")
                        return false
                    }
                    self.events.append("reload")
                    cleaned()
                    return true
                }
            )
        }

        var asks: Int {
            events.filter { $0.hasPrefix("ask") }.count
        }

        private func ask(_ host: String, _ endpointID: DirectEndpointID) async -> DirectHomeConfirmation {
            events.append("ask \(host)")
            let pending = DirectIrohPending<DirectHomeConfirmation>()
            asked.append(pending)
            return (try? await pending.wait()) ?? .silence
        }
    }

    private func memoryHarness(_ memory: Memory) -> Harness {
        Harness(keptKey: { _ in Memory.kept }, memory: memory.seam)
    }

    private var lastingAnswer: Data {
        DirectIrohFixtures.ready(client: Memory.kept.endpointID, lasting: true, signIn: Memory.tag)
    }

    private var answerNamingAnotherEndpoint: Data {
        DirectIrohFixtures.ready(
            generation: "boot2:1", client: Memory.kept.endpointID, endpoint: Memory.otherEndpoint,
            lasting: true, signIn: Memory.tag
        )
    }

    /// Selects with an endpoint remembered whose yes is older than a quarter
    /// of an hour, lets the dial connect and pass its probe, and returns
    /// once the path is held for the public name's word.
    private func holdPath(
        _ memory: Memory,
        _ harness: Harness,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async throws -> (endpoint: DirectIrohFakeEndpoint, connection: DirectIrohFakeConnection) {
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled", file: file, line: line) { endpoint.dials.count == 1 }
        try await eventually("the public name is asked", file: file, line: line) { memory.asked.count == 1 }
        let connection = harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        endpoint.connection.resolve(connection)
        try await probeIsOver(harness, file: file, line: line)
        return (endpoint, connection)
    }

    /// The dial connected, its probe was answered and the probe's stream abandoned, and the
    /// dial's task has handed its link over: nothing more comes of this dial by itself. What the
    /// transport did with the link shows in its reports and in what streams it opens. `dials`
    /// counts the dials of `harness` that have got this far.
    private func probeIsOver(
        _ harness: Harness,
        dials: Int = 1,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async throws {
        try await eventually("the probe is over", file: file, line: line) {
            harness.log.count(of: "reset") == dials && harness.log.count(of: "stop") == dials
        }
        try await Task.sleep(nanoseconds: 50_000_000)
    }

    func testAnEndpointThePublicNameConfirmedInTheLastQuarterHourCarriesAtOnceBesideTheRequest() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        var eventsWhenUsable: [String] = []
        harness.onReport = { report in
            if case .usable = report {
                eventsWhenUsable = memory.events
            }
        }

        harness.select()
        // Dialled before any answer: the request is on its way and held.
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        XCTAssertEqual(harness.rendezvous.requests.map(\.clientEndpointID), [Memory.kept.endpointID])
        XCTAssertEqual(harness.rendezvous.held.count, 1)
        XCTAssertEqual(harness.engine.secrets, [Memory.kept.secret])
        XCTAssertEqual(endpoint.dials.map(\.endpointID), [DirectIrohFixtures.instanceEndpoint])
        XCTAssertEqual(endpoint.dials.map(\.addresses), [["192.168.1.20:51234"]])
        // The public name is asked all the same, and nothing waits for it.
        try await eventually("the public name is asked") { memory.asked.count == 1 }
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot"])
        XCTAssertFalse(harness.transport.awaitsPublicWord)
        XCTAssertFalse(harness.scheduler.pending.contains(3.5))

        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable without an answer") {
            harness.reports == [.usable(generation: "boot:1")]
        }
        // It carries without the yes of this stay: that is marked where it outlives the path,
        // before the path is reported and so before its first stream.
        XCTAssertEqual(eventsWhenUsable, ["ask alice-app.avibe.bot", "mark"])
        XCTAssertEqual(memory.mark, DirectIrohFixtures.instanceEndpoint)

        // The answer names the same endpoint and says the admission is lasting: the path stays,
        // and nothing on this side runs out, at 300 seconds or later.
        harness.rendezvous.held[0].resolve(lastingAnswer)
        try await eventually("the answer is taken") { memory.events.contains("remember boot:1") }
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        XCTAssertEqual(endpoint.dials.count, 1)
        XCTAssertFalse(harness.scheduler.pending.contains(300))
        harness.clock.now += 4_000
        let stream = try await harness.transport.openStream(for: harness.tag("boot:1"))
        stream.cancel()
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        // The public name's yes is the only thing that moves the memory's clocks.
        XCTAssertFalse(memory.events.contains("confirmed"))
        memory.asked[0].resolve(.current)
        try await eventually("its yes is kept") { memory.events.last == "confirmed" }
        XCTAssertNil(memory.mark)
    }

    func testAPathFromMemoryCarriesNothingUntilThePublicNameSaysYes() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        let (endpoint, connection) = try await holdPath(memory, harness)

        // Connected and probed, and nothing of it can be seen or used: no report, so nothing is
        // routed to it, and no stream, so not one byte of the page, a script, a credential or the
        // bridge goes over it or comes back. The probe's own stream is the only one.
        XCTAssertEqual(harness.reports, [])
        XCTAssertEqual(connection.streams.count, 1)
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1")) }
        XCTAssertEqual(connection.streams.count, 1)
        XCTAssertTrue(harness.transport.awaitsPublicWord)
        // The request went beside the dial, and so by the public origin.
        XCTAssertEqual(harness.rendezvous.held.count, 1)
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot"])

        memory.asked[0].resolve(.current)
        try await eventually("the path carries") { harness.reports == [.usable(generation: "boot:1")] }
        // With the yes of this stay there is nothing to mark.
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "confirmed"])
        XCTAssertFalse(harness.transport.awaitsPublicWord)
        XCTAssertFalse(harness.scheduler.pending.contains(3.5))
        XCTAssertEqual(endpoint.dials.count, 1)
        let stream = try await harness.transport.openStream(for: harness.tag("boot:1"))
        stream.cancel()
        // One question, answered; the next in five minutes.
        XCTAssertEqual(memory.asks, 1)
        XCTAssertTrue(harness.scheduler.pending.contains(300))
        XCTAssertFalse(harness.scheduler.pending.contains(30))
    }

    func testAPublicOriginThatCannotBeReachedLetsTheHeldPathCarryAndIsAskedAgainSooner() async throws {
        // The edge says that it cannot reach the instance, there is no way to the name, or what
        // answers does not hold the name's certificate: at once. No answer whatever: when the
        // question's own three seconds are over.
        for word in [DirectHomeConfirmation.unreachable, .silence] {
            let memory = Memory()
            memory.offer = Memory.remembered
            let harness = memoryHarness(memory)
            _ = try await holdPath(memory, harness)

            memory.asked[0].resolve(word)
            try await eventually("the path carries") { harness.reports == [.usable(generation: "boot:1")] }
            // Nothing is confirmed and nothing forgotten; that it carries without a yes is marked.
            XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "mark"])
            XCTAssertNotNil(memory.offer)
            // A path that carries without the public name's word is asked about every half minute.
            XCTAssertTrue(harness.scheduler.pending.contains(30))
            XCTAssertFalse(harness.scheduler.pending.contains(300))
            XCTAssertTrue(harness.scheduler.fire(30))
            try await eventually("the public name is asked again") { memory.asked.count == 2 }
            // Still nothing: asked again as soon.
            memory.asked[1].resolve(.silence)
            try await eventually("and again") { harness.scheduler.pending.contains(30) }
            XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
            XCTAssertTrue(harness.scheduler.fire(30))
            try await eventually("the public name is asked a third time") { memory.asked.count == 3 }
            // Its yes: from now on every five minutes.
            memory.asked[2].resolve(.current)
            try await eventually("its yes is kept") { memory.events.last == "confirmed" }
            XCTAssertTrue(harness.scheduler.pending.contains(300))
            XCTAssertFalse(harness.scheduler.pending.contains(30))
            XCTAssertNil(memory.mark)
            XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
            harness.transport.deselect()
        }
    }

    func testAPathThatCarriesOnSilenceIsClosedWhenThePublicNameAnswersAndStillDoesNotSayYes() async throws {
        // Gate deputy on ec5619f4: silence happens by itself, and afterwards a limit that others
        // fill would keep the word at "neither" for as long as they like.
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        let (first, _) = try await holdPath(memory, harness)
        memory.asked[0].resolve(.silence)
        try await eventually("the path carries") { harness.reports == [.usable(generation: "boot:1")] }
        XCTAssertTrue(harness.scheduler.fire(30))
        try await eventually("the public name is asked again") { memory.asked.count == 2 }

        memory.asked[1].resolve(.alive)
        try await eventually("the path is closed") { harness.reports.last == .lost(.superseded) }
        // Closed as after a no: the page is loaded again, the instance asked afresh. But nothing
        // is forgotten.
        XCTAssertEqual(
            memory.events,
            ["ask alice-app.avibe.bot", "mark", "ask alice-app.avibe.bot", "reload", "unmark"]
        )
        XCTAssertNotNil(memory.offer)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1")) }
        try await eventually("the instance is asked afresh") { harness.rendezvous.requests.count == 2 }
        XCTAssertEqual(first.dials.count, 1)
        XCTAssertFalse(harness.scheduler.pending.contains(30))

        // The next stay dials it again, and holds it again.
        harness.notifications.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        let second = harness.engine.prepare()
        harness.notifications.post(name: UIApplication.willEnterForegroundNotification, object: nil)
        try await eventually("dialled again on the return") { second.dials.count == 1 }
        second.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await probeIsOver(harness, dials: 2)
        XCTAssertEqual(harness.reports.filter { $0 == .usable(generation: "boot:1") }.count, 1)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        // Still neither yes nor no: the held path is closed unused and the page is left alone.
        // No second load, no going round.
        try await eventually("the public name is asked on the return") { memory.asked.count == 3 }
        memory.asked[2].resolve(.alive)
        try await eventually("the held path is closed") { harness.log.count(of: "connection.close") == 2 }
        XCTAssertEqual(memory.events.filter { $0 == "reload" }.count, 1)
    }

    func testTheThreeSecondsCountFromWhenTheQuestionWentOutAndThenTheHeldPathCarries() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        // The question has not gone out yet: no wait has begun, however long it takes to get there.
        XCTAssertFalse(harness.scheduler.pending.contains(3.5))
        harness.clock.now += 60
        try await eventually("the public name is asked") { memory.asked.count == 1 }
        XCTAssertTrue(harness.scheduler.pending.contains(3.5))
        XCTAssertTrue(harness.transport.awaitsPublicWord)
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await probeIsOver(harness)
        XCTAssertEqual(harness.reports, [])

        // No answer of any kind comes back: the net under the question's own three seconds.
        harness.clock.now += 3.5
        XCTAssertTrue(harness.scheduler.fire(3.5))
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        XCTAssertFalse(harness.transport.awaitsPublicWord)
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "mark"])
        XCTAssertEqual(memory.asks, 1)

        // The public name's no arrives after all: closed, forgotten, and the page, which may have
        // been loaded over that path, is loaded again.
        memory.asked[0].resolve(.another)
        try await eventually("the path is closed") { harness.reports.last == .lost(.superseded) }
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "mark", "reject", "reload", "unmark"])
        XCTAssertNil(memory.offer)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1")) }
    }

    func testSomethingAliveAtThePublicNameThatSaysNeitherYesNorNoClosesTheHeldPathUnused() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        let (_, connection) = try await holdPath(memory, harness)
        let second = harness.engine.prepare()

        memory.asked[0].resolve(.alive)
        try await eventually("the held path is closed") { harness.log.count(of: "connection.close") == 1 }
        // Never used, never reported; nothing is forgotten, and no fault is counted.
        XCTAssertEqual(harness.reports, [])
        XCTAssertEqual(connection.streams.count, 1)
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot"])
        XCTAssertNotNil(memory.offer)
        XCTAssertFalse(harness.transport.awaitsPublicWord)
        XCTAssertFalse(harness.scheduler.pending.contains(3.5))
        // The request that went beside the dial is still the one under way; its answer is
        // dialled the ordinary way.
        XCTAssertEqual(harness.rendezvous.requests.count, 1)
        harness.rendezvous.held[0].resolve(lastingAnswer)
        try await eventually("the answer is dialled") { second.dials.count == 1 }
        second.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the answer's path is usable") { harness.reports == [.usable(generation: "boot:1")] }
    }

    func testAnAnswerThatIsNeitherBeforeTheDialConnectsOutweighsAYesOfTheLastQuarterHour() async throws {
        // Codex on 58f413f8: the public origin has answered in this stay and has not said yes.
        // The yes kept from before does not let the path carry when the dial then connects.
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        try await eventually("the public name is asked") { memory.asked.count == 1 }
        memory.asked[0].resolve(.alive)
        try await eventually("its word is taken") { harness.scheduler.pending.contains(30) }

        let connection = harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        endpoint.connection.resolve(connection)
        try await eventually("the path is closed unused") { harness.log.count(of: "connection.close") == 1 }
        try await probeIsOver(harness)
        XCTAssertEqual(harness.reports, [])
        XCTAssertEqual(connection.streams.count, 1)
        // Nothing carried: nothing is marked, forgotten or loaded again, and the request that
        // went beside the dial goes on.
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot"])
        XCTAssertNotNil(memory.offer)
        XCTAssertEqual(harness.rendezvous.requests.count, 1)
        XCTAssertFalse(harness.scheduler.pending.contains(30))
    }

    func testThePublicNamesNoWhileThePathIsHeldClosesItUnusedAndTheInstanceIsAskedAfresh() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        let (_, connection) = try await holdPath(memory, harness)

        memory.asked[0].resolve(.another)
        try await eventually("the instance is asked afresh") { harness.rendezvous.requests.count == 2 }
        // Not one byte went to the endpoint that is no longer the instance's: no stream but the
        // probe's, no report, and so no page to load again.
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "reject", "fault key_changed memory"])
        XCTAssertNil(memory.offer)
        XCTAssertEqual(harness.reports, [])
        XCTAssertEqual(connection.streams.count, 1)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        XCTAssertFalse(harness.transport.awaitsPublicWord)

        // Codex on e89787b3: the request that was under way is not waited for, and its answer,
        // should it still come, is not taken. The fresh one is.
        let second = harness.engine.prepare()
        harness.rendezvous.held[0].resolve(lastingAnswer)
        harness.rendezvous.held[1].resolve(answerNamingAnotherEndpoint)
        try await eventually("the fresh answer is dialled") { second.dials.count == 1 }
        XCTAssertEqual(second.dials.map(\.endpointID), [Memory.otherEndpoint])
        XCTAssertEqual(memory.events.filter { $0.hasPrefix("remember") }, ["remember boot2:1"])
        // One word for the dial that was held, and no second.
        XCTAssertEqual(memory.events.filter { $0.hasPrefix("fault") }, ["fault key_changed memory"])
    }

    func testThePublicNamesNoAfterThePathCarriedClosesItForgetsAndLoadsThePageAgain() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        try await eventually("the public name is asked") { memory.asked.count == 1 }

        // Silence moves nothing and forgets nothing: the yes of the last quarter of an hour stands.
        // The yes of this stay is still owed, and asked for again in half a minute.
        memory.asked[0].resolve(.silence)
        try await eventually("asked again soon") { harness.scheduler.pending.contains(30) }
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "mark"])
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])

        // Yes: both clocks begin again, and it is asked again every five minutes while the path is open.
        XCTAssertTrue(harness.scheduler.fire(30))
        try await eventually("the public name is asked again") { memory.asked.count == 2 }
        memory.asked[1].resolve(.current)
        try await eventually("its yes is kept") { memory.events.last == "confirmed" }
        XCTAssertTrue(harness.scheduler.fire(300))
        try await eventually("and again") { memory.asked.count == 3 }

        // No: forgotten, and closed before anything more is sent on it.
        memory.asked[2].resolve(.another)
        try await eventually("the path is closed") { harness.reports.last == .lost(.superseded) }
        // And the page, which may have been loaded over that path, is loaded again: after the
        // path is closed, so that the load can only go by the public name.
        XCTAssertEqual(memory.events.suffix(3), ["ask alice-app.avibe.bot", "reject", "reload"])
        XCTAssertNil(memory.offer)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        await assertStale { _ = try await harness.transport.openStream(for: harness.tag("boot:1")) }
        XCTAssertFalse(harness.scheduler.pending.contains(300))
        // The request that was under way may have travelled over that path: a fresh one is sent
        // and the old one's answer is not taken.
        try await eventually("the instance is asked afresh") { harness.rendezvous.requests.count == 2 }
        harness.rendezvous.held[0].resolve(lastingAnswer)
        harness.rendezvous.held[1].resolve(DirectIrohFixtures.unavailable(retryAfterSeconds: 60))
        try await eventually("the fresh answer is taken") { memory.events.last == "forget" }
        XCTAssertFalse(memory.events.contains { $0.hasPrefix("remember") })

        // Later silence does not bring that endpoint back: away and back, nothing is dialled from
        // memory and nothing is asked of the public name.
        harness.notifications.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        harness.notifications.post(name: UIApplication.willEnterForegroundNotification, object: nil)
        try await eventually("the instance is asked on the return") { harness.rendezvous.requests.count == 3 }
        XCTAssertEqual(endpoint.dials.count, 1)
        XCTAssertEqual(harness.engine.bound.count, 1)
        XCTAssertEqual(memory.asks, 3)
    }

    func testAnAnswerByThePublicOriginThatNamesTheHeldEndpointLetsItCarryAndMovesNoClock() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        let (endpoint, _) = try await holdPath(memory, harness)

        // Nothing went over the held path, so this answer came by the public origin, from the
        // instance itself: the path is the answer's own.
        harness.rendezvous.held[0].resolve(lastingAnswer)
        try await eventually("the path carries") { harness.reports == [.usable(generation: "boot:1")] }
        XCTAssertEqual(endpoint.dials.count, 1)
        XCTAssertEqual(harness.engine.bound.count, 1)
        XCTAssertFalse(harness.transport.awaitsPublicWord)
        // The seven days and the quarter of an hour are the public name's: a rendezvous answer
        // moves neither.
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "remember boot:1"])
        // Codex on ec5619f4: the link has passed to the live path and is held no more. The
        // public name's yes installs nothing a second time: the stream opened before it lives on.
        let stream = try await harness.transport.openStream(for: harness.tag("boot:1"))
        memory.asked[0].resolve(.current)
        try await eventually("its yes is kept") { memory.events.last == "confirmed" }
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        let again = try await harness.transport.openStream(for: harness.tag("boot:1"))
        again.cancel()
        stream.cancel()
        XCTAssertTrue(harness.scheduler.fire(300))
        try await eventually("the public name is asked again") { memory.asked.count == 2 }

        // And it does not stand for the public name's word: its no still closes the path.
        memory.asked[1].resolve(.another)
        try await eventually("the path is closed") { harness.reports.last == .lost(.superseded) }
        XCTAssertEqual(memory.events.suffix(2), ["reject", "reload"])
    }

    func testAnAnswerThatNamesThePathAfterItCarriedWithoutAWordDoesNotStandForThePublicName() async throws {
        // Steward on ec5619f4: an answer lets a held path carry only because nothing has gone
        // over that path. Once it has carried, the same answer may have travelled over it.
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        _ = try await holdPath(memory, harness)
        memory.asked[0].resolve(.silence)
        try await eventually("the path carries") { harness.reports == [.usable(generation: "boot:1")] }

        harness.rendezvous.held[0].resolve(lastingAnswer)
        try await eventually("the answer is taken") { memory.events.contains("remember boot:1") }
        // Nothing is confirmed, and the path is still one without the public name's word: asked
        // about every half minute.
        XCTAssertFalse(memory.events.contains("confirmed"))
        XCTAssertTrue(harness.scheduler.pending.contains(30))
        XCTAssertFalse(harness.scheduler.pending.contains(300))
        XCTAssertTrue(harness.scheduler.fire(30))
        try await eventually("the public name is asked again") { memory.asked.count == 2 }
        memory.asked[1].resolve(.silence)
        try await eventually("and again as soon") { harness.scheduler.pending.contains(30) }

        // And an answer that then names another endpoint is not believed: closed, the page
        // loaded again, asked afresh; what it names is neither remembered nor dialled.
        harness.rendezvous.answer(answerNamingAnotherEndpoint)
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the path is closed") { harness.reports.last == .lost(.superseded) }
        XCTAssertEqual(memory.events.suffix(2), ["reload", "unmark"])
        XCTAssertFalse(memory.events.contains("remember boot2:1"))
        XCTAssertEqual(harness.engine.bound.count, 1)
    }

    func testAnAnswerOverAPathThatAwaitsThePublicNamesYesCannotEndTheQuestionsAboutIt() async throws {
        // Reader on fcb80701: the same endpoint, generation and relay, and no longer "lasting". The
        // path gets the answer's deadline; the public name is asked about it all the same, on a
        // yes of the last quarter of an hour as on silence: every half minute until this stay's yes.
        for recently in [true, false] {
            let memory = Memory()
            memory.offer = Memory.remembered
            memory.recently = recently
            let harness = memoryHarness(memory)
            let endpoint = harness.engine.prepare()
            harness.select()
            try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
            try await eventually("the public name is asked") { memory.asked.count == 1 }
            endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
            if !recently {
                try await probeIsOver(harness)
            }
            memory.asked[0].resolve(.silence)
            try await eventually("the path carries") { harness.reports == [.usable(generation: "boot:1")] }
            let again: TimeInterval = 30
            try await eventually("the next question is set") { harness.scheduler.pending.contains(again) }

            harness.rendezvous.held[0].resolve(
                DirectIrohFixtures.ready(client: Memory.kept.endpointID, signIn: Memory.tag)
            )
            try await eventually("the answer is taken") { memory.events.last == "forget" }
            XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
            XCTAssertTrue(harness.scheduler.fire(again))
            try await eventually("the public name is asked again") { memory.asked.count == 2 }
            // And its no closes the path and loads the page again.
            memory.asked[1].resolve(.another)
            try await eventually("the path is closed") { harness.reports.last == .lost(.superseded) }
            XCTAssertEqual(memory.events.suffix(3), ["reject", "reload", "unmark"])
            harness.transport.deselect()
        }
    }

    func testAnAnswerOverAPathThatAwaitsThePublicNamesYesCannotReplaceIt() async throws {
        // Reader on fcb80701: the same endpoint under another generation or relay would have the
        // path closed and dialled again as the answer's own, with nothing left that says it was
        // never confirmed. Such an answer is not believed.
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }

        harness.rendezvous.held[0].resolve(
            DirectIrohFixtures.ready(generation: "boot:2", client: Memory.kept.endpointID, lasting: true, signIn: Memory.tag)
        )
        try await eventually("the path is closed") { harness.reports.last == .lost(.superseded) }
        try await eventually("the instance is asked afresh") { harness.rendezvous.requests.count == 2 }
        XCTAssertEqual(memory.events.suffix(2), ["reload", "unmark"])
        XCTAssertFalse(memory.events.contains { $0.hasPrefix("remember") })
        XCTAssertEqual(harness.engine.bound.count, 1)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
    }

    func testAfterThePublicNamesYesOfThisStayAnAnswerReplacesThePathTheOrdinaryWay() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        try await eventually("the public name is asked") { memory.asked.count == 1 }
        memory.asked[0].resolve(.current)
        try await eventually("its yes is kept") { memory.events.last == "confirmed" }

        // The instance changed its relay policy: the old path is retired and the new one dialled,
        // and the page is left alone.
        let second = harness.engine.prepare()
        harness.rendezvous.held[0].resolve(
            DirectIrohFixtures.ready(generation: "boot:2", client: Memory.kept.endpointID, lasting: true, signIn: Memory.tag)
        )
        try await eventually("the new path is dialled") { second.dials.count == 1 }
        XCTAssertEqual(harness.reports.last, .lost(.superseded))
        XCTAssertFalse(memory.events.contains("reload"))
        XCTAssertTrue(memory.events.contains("remember boot:2"))
    }

    // The mark of what a path carried (gate deputy on 34b51d96): whoever answers on a path from
    // memory can end that path before the public name's word comes. That it carried without a yes
    // is kept with the keys, and the word is owed until it comes.

    func testAPathThatEndsBeforeThePublicNamesNoStillHasThePageCleanedOnce() async throws {
        // It hangs up after it has carried.
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        let (_, connection) = try await holdPath(memory, harness)
        memory.asked[0].resolve(.silence)
        try await eventually("the path carries") { harness.reports == [.usable(generation: "boot:1")] }
        connection.drop()
        try await eventually("the path is lost") { harness.reports.count == 2 }
        // The word is still owed: the public name is asked although no path is open.
        try await eventually("the public name is asked about what carried") { memory.asked.count == 2 }
        XCTAssertFalse(memory.events.contains("reload"))
        memory.asked[1].resolve(.another)
        try await eventually("the page is cleaned") { memory.events.last == "unmark" }
        XCTAssertEqual(
            memory.events,
            ["ask alice-app.avibe.bot", "mark", "ask alice-app.avibe.bot", "reject", "reload", "unmark"]
        )
        XCTAssertNil(memory.offer)
        XCTAssertNil(memory.mark)
        // Once: nothing is asked or loaded again for it.
        XCTAssertFalse(harness.scheduler.pending.contains(30))
        XCTAssertFalse(harness.scheduler.pending.contains(300))
    }

    func testAnAnswerWithoutADirectPathBeforeThePublicNamesNoStillHasThePageCleanedOnce() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        try await eventually("the public name is asked") { memory.asked.count == 1 }

        // "No direct path", over the path itself: the path ends and the record is forgotten.
        harness.rendezvous.held[0].resolve(DirectIrohFixtures.unavailable(retryAfterSeconds: 60))
        try await eventually("the path is ended") { harness.reports.last == .answeredWithoutLink }
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "mark", "forget"])
        XCTAssertEqual(memory.mark, DirectIrohFixtures.instanceEndpoint)

        memory.asked[0].resolve(.another)
        try await eventually("the page is cleaned") { memory.events.last == "unmark" }
        XCTAssertEqual(memory.events.suffix(3), ["reject", "reload", "unmark"])
        XCTAssertEqual(memory.events.filter { $0 == "reload" }.count, 1)
    }

    func testANoThatComesInALaterStayOrAfterTheAppWasEndedStillHasThePageCleanedOnce() async throws {
        // The App goes to the back before the word comes; the next stay hears the no.
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = memoryHarness(memory)
        let first = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { first.dials.count == 1 }
        first.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        harness.notifications.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        XCTAssertEqual(memory.mark, DirectIrohFixtures.instanceEndpoint)
        _ = harness.engine.prepare()
        harness.notifications.post(name: UIApplication.willEnterForegroundNotification, object: nil)
        try await eventually("the public name is asked on the return") { memory.asked.count == 2 }
        memory.asked[1].resolve(.another)
        try await eventually("the page is cleaned") { memory.events.last == "unmark" }
        XCTAssertEqual(memory.events.filter { $0 == "reload" }.count, 1)
        XCTAssertNil(memory.offer)

        // The App was ended in between: another process, the same keys. Nothing carries in this
        // one before the no.
        let kept = Memory()
        kept.offer = Memory.remembered
        kept.mark = DirectIrohFixtures.instanceEndpoint
        let relaunched = memoryHarness(kept)
        let (_, connection) = try await holdPath(kept, relaunched)
        kept.asked[0].resolve(.another)
        try await eventually("the page is cleaned") { kept.events.last == "unmark" }
        XCTAssertEqual(kept.events, ["ask alice-app.avibe.bot", "reject", "fault key_changed memory", "reload", "unmark"])
        XCTAssertEqual(relaunched.reports, [])
        XCTAssertEqual(connection.streams.count, 1)
    }

    func testAMarkWithoutARecordIsAskedAboutUntilThePublicNameHasAWord() async throws {
        // The record is gone (a no in a stay that could not clean, an answer without a direct
        // path); the mark is not. Silence: asked again. Yes: it was the instance, nothing to do.
        let memory = Memory()
        memory.mark = DirectIrohFixtures.instanceEndpoint
        let harness = memoryHarness(memory)
        harness.select()
        try await eventually("the public name is asked about what carried") { memory.asked.count == 1 }
        XCTAssertEqual(harness.engine.bound.count, 0)
        memory.asked[0].resolve(.silence)
        try await eventually("asked again soon") { harness.scheduler.pending.contains(30) }
        XCTAssertTrue(harness.scheduler.fire(30))
        try await eventually("the public name is asked again") { memory.asked.count == 2 }
        memory.asked[1].resolve(.current)
        try await eventually("its yes is kept") { memory.events.last == "confirmed" }
        XCTAssertNil(memory.mark)
        XCTAssertFalse(memory.events.contains("reload"))
        XCTAssertFalse(harness.scheduler.pending.contains(30))
        harness.transport.deselect()

        // Something alive that says neither: cleaned, as for a path that carries.
        let other = Memory()
        other.mark = DirectIrohFixtures.instanceEndpoint
        let second = memoryHarness(other)
        second.select()
        try await eventually("the public name is asked about what carried") { other.asked.count == 1 }
        other.asked[0].resolve(.alive)
        try await eventually("the page is cleaned") { other.events.last == "unmark" }
        XCTAssertEqual(other.events, ["ask alice-app.avibe.bot", "reload", "unmark"])
    }

    func testAMarkOfAnotherEndpointIsSettledBeforeAnythingIsDialledFromMemory() async throws {
        // Reader on 58f413f8: a path to one endpoint carried without a yes; meanwhile another is
        // remembered. Dialling that one would write over the first one's mark. The public name
        // is asked about the first, and nothing is dialled from memory in this stay.
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        memory.mark = Memory.otherEndpoint
        let harness = memoryHarness(memory)
        harness.select()
        try await eventually("the public name is asked about what carried") { memory.asked.count == 1 }
        XCTAssertEqual(harness.engine.bound.count, 0)
        memory.asked[0].resolve(.another)
        try await eventually("the page is cleaned") { memory.events.last == "unmark" }
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "reject", "reload", "unmark"])
        XCTAssertNil(memory.mark)
        // The endpoint that is remembered was not the one asked about: it stays.
        XCTAssertNotNil(memory.offer)
        XCTAssertEqual(harness.engine.bound.count, 0)
    }

    func testAMarkThatCouldNotBeReadOrAPageThatCouldNotBeCleanedIsComeBackTo() async throws {
        // Reader on 58f413f8. The Keychain is shut when the stay begins: that is not "no mark",
        // and nothing is dialled from memory. It is read at the next request.
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        memory.mark = DirectIrohFixtures.instanceEndpoint
        memory.readable = false
        let harness = memoryHarness(memory)
        harness.select()
        try await eventually("the instance is asked") { harness.rendezvous.requests.count == 1 }
        XCTAssertEqual(memory.events, [])
        XCTAssertEqual(harness.engine.bound.count, 0)

        memory.readable = true
        memory.offer = nil
        // The page's store is not the one in use: nothing can be cleaned now.
        memory.canClean = false
        harness.rendezvous.held[0].fail(DirectRendezvousFetchError.failed)
        try await eventually("a retry is set") { harness.scheduler.pending.contains(0.25) }
        XCTAssertTrue(harness.scheduler.fire(0.25))
        try await eventually("the public name is asked about what carried") { memory.asked.count == 1 }
        memory.asked[0].resolve(.alive)
        try await eventually("the cleaning could not begin") { memory.events.last == "reload refused" }
        XCTAssertEqual(memory.mark, DirectIrohFixtures.instanceEndpoint)

        // The mark stands, and at the next request the public name is asked again.
        memory.canClean = true
        harness.rendezvous.held[1].fail(DirectRendezvousFetchError.failed)
        try await eventually("the next retry is set") { harness.scheduler.pending.contains(1) }
        XCTAssertTrue(harness.scheduler.fire(1))
        try await eventually("the next request is sent") { harness.rendezvous.requests.count == 3 }
        try await eventually("the public name is asked again") { memory.asked.count == 2 }
        memory.asked[1].resolve(.alive)
        try await eventually("the page is cleaned") { memory.events.last == "unmark" }
        XCTAssertEqual(memory.events.filter { $0 == "reload" }.count, 1)
        XCTAssertNil(memory.mark)
    }

    func testAfterThePublicNamesYesAPathThatEndsOwesNothing() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        let connection = harness.makeConnection(answers: [DirectIrohFakeConnection.established])
        endpoint.connection.resolve(connection)
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        try await eventually("the public name is asked") { memory.asked.count == 1 }
        memory.asked[0].resolve(.current)
        try await eventually("its yes is kept") { memory.events.last == "confirmed" }
        XCTAssertNil(memory.mark)

        connection.drop()
        try await eventually("the path is lost") { harness.reports.count == 2 }
        // Nothing is owed: no question without a path, no cleaning.
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "mark", "confirmed"])
        XCTAssertEqual(memory.asks, 1)
    }

    func testAPathThatCannotBeMarkedWaitsForThePublicNamesYes() async throws {
        // The Keychain is shut: what cannot be marked does not carry on a yes of the last quarter
        // of an hour, nor on silence. Only on the yes of this stay.
        for word in [DirectHomeConfirmation.current, .silence] {
            let memory = Memory()
            memory.offer = Memory.remembered
            memory.recently = word == .current
            memory.canMark = false
            let harness = memoryHarness(memory)
            let endpoint = harness.engine.prepare()
            harness.select()
            try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
            try await eventually("the public name is asked") { memory.asked.count == 1 }
            let connection = harness.makeConnection(answers: [DirectIrohFakeConnection.established])
            endpoint.connection.resolve(connection)
            try await probeIsOver(harness)
            if word == .silence {
                memory.asked[0].resolve(.silence)
                try await eventually("it was tried again") {
                    memory.events.filter { $0 == "mark refused" }.count == 1
                }
                // Still waiting: neither used nor closed.
                XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
                XCTAssertEqual(harness.reports, [])
                XCTAssertEqual(connection.streams.count, 1)
            } else {
                XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "mark refused"])
                XCTAssertEqual(harness.reports, [])
                memory.asked[0].resolve(.current)
                try await eventually("the path carries on the yes of this stay") {
                    harness.reports == [.usable(generation: "boot:1")]
                }
                XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "mark refused", "confirmed"])
            }
            harness.transport.deselect()
        }
    }

    func testAnAnswerByThePublicOriginSettlesAMarkOfAnEarlierStay() async throws {
        // It names the marked endpoint: what carried came from the instance. No cleaning.
        let memory = Memory()
        memory.mark = DirectIrohFixtures.instanceEndpoint
        let harness = memoryHarness(memory)
        _ = harness.engine.prepare()
        harness.rendezvous.answer(lastingAnswer)
        harness.select()
        try await eventually("the answer is taken") { memory.events.contains("remember boot:1") }
        XCTAssertNil(memory.mark)
        XCTAssertTrue(memory.events.contains("unmark"))
        XCTAssertFalse(memory.events.contains("reload"))
        harness.transport.deselect()

        // It names another: the page is cleaned and loaded again.
        let other = Memory()
        other.mark = DirectIrohFixtures.instanceEndpoint
        let second = memoryHarness(other)
        _ = second.engine.prepare()
        second.rendezvous.answer(answerNamingAnotherEndpoint)
        second.select()
        try await eventually("the answer is taken") { other.events.contains("remember boot2:1") }
        XCTAssertNil(other.mark)
        XCTAssertEqual(other.events.filter { $0 == "reload" }.count, 1)
        XCTAssertTrue(other.events.contains("unmark"))
    }

    func testAnAnswerThatNamesAnotherEndpointClosesAHeldPathUnused() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        let (_, connection) = try await holdPath(memory, harness)
        let second = harness.engine.prepare()

        harness.rendezvous.held[0].resolve(answerNamingAnotherEndpoint)
        try await eventually("the answer is dialled") { second.dials.count == 1 }
        XCTAssertEqual(second.dials.map(\.endpointID), [Memory.otherEndpoint])
        XCTAssertEqual(harness.reports, [])
        XCTAssertEqual(connection.streams.count, 1)
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        XCTAssertEqual(memory.events, ["ask alice-app.avibe.bot", "fault key_changed memory", "remember boot2:1"])
        XCTAssertFalse(harness.scheduler.pending.contains(3.5))
    }

    func testAnAnswerThatNamesAnotherEndpointThanTheOneThatCarriedIsNotBelievedAndThePageIsLoadedAgain() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }

        // This answer may have travelled over the path it disowns: the path is closed, the page
        // loaded again, and the instance asked afresh, now by the public origin only. What the
        // answer names is neither remembered nor dialled.
        harness.rendezvous.held[0].resolve(answerNamingAnotherEndpoint)
        try await eventually("the path is closed") { harness.reports.last == .lost(.superseded) }
        try await eventually("the instance is asked afresh") { harness.rendezvous.requests.count == 2 }
        XCTAssertEqual(memory.events.suffix(2), ["reload", "unmark"])
        XCTAssertFalse(memory.events.contains { $0.hasPrefix("remember") })
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        XCTAssertEqual(harness.engine.bound.count, 1)
    }

    func testAnAnswerThatAdoptsADialFromMemoryMakesItTheAnswersOwnAndThePublicNameStillHasItsWord() async throws {
        // The answer came before the dial connected, so by the public origin: the dial goes on as
        // the answer's own and carries when it connects. One bind, one dial.
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        try await eventually("the public name is asked") { memory.asked.count == 1 }
        harness.rendezvous.held[0].resolve(lastingAnswer)
        try await eventually("the answer is taken") { memory.events.contains("remember boot:1") }
        XCTAssertFalse(harness.transport.awaitsPublicWord)
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        XCTAssertEqual(harness.engine.bound.count, 1)
        // Codex on 4bd6965f: an answer says nothing of where the public name leads. Its no
        // closes the path all the same.
        memory.asked[0].resolve(.another)
        try await eventually("the path is closed") { harness.reports.last == .lost(.superseded) }
        XCTAssertEqual(memory.events.suffix(2), ["reject", "reload"])
    }

    func testANoThatArrivesAfterTheSelectionEndedStillForgetsTheEndpointItWasAskedAbout() async throws {
        // Reader on e89787b3: another instance, the background or a change of network must not
        // lose the public name's no.
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        try await eventually("the public name is asked") { memory.asked.count == 1 }
        harness.transport.deselect()
        memory.asked[0].resolve(.another)
        try await eventually("the endpoint is forgotten") { memory.events.last == "reject" }
        XCTAssertNil(memory.offer)
        XCTAssertFalse(memory.events.contains("reload"))
        XCTAssertEqual(harness.reports, [])
    }

    func testAQuestionTheAppItselfReplacedMovesNothingWhenItEnds() async throws {
        // Steward on fcb80701: a request that ends for an unlisted reason reads as "neither", and
        // a question the App cancels to ask anew ends that way. It is no longer the question
        // under way: the path that carries stays, and the page is left alone.
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        memory.unconfirmed = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        try await eventually("the public name is asked") { memory.asked.count == 1 }

        // An answer whose endpoint has still to be confirmed asks anew, in place of the first.
        harness.rendezvous.held[0].resolve(lastingAnswer)
        try await eventually("the public name is asked anew") { memory.asked.count == 2 }
        // The first one ends, as a cancelled request does.
        memory.asked[0].resolve(.alive)
        memory.asked[1].resolve(.current)
        try await eventually("the yes of the question under way is kept") { memory.events.last == "confirmed" }
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
        XCTAssertFalse(memory.events.contains("reload"))
        XCTAssertEqual(harness.log.count(of: "connection.close"), 0)
        let stream = try await harness.transport.openStream(for: harness.tag("boot:1"))
        stream.cancel()
    }

    func testAPathThatBecameLastingAtARenewalIsAskedAboutEveryFiveMinutes() async throws {
        // Reader on e89787b3: every sign-in begins with an ordinary admission; the lasting one
        // comes with a later answer for the same path, and the lease in force says so.
        let memory = Memory()
        memory.unconfirmed = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.rendezvous.answer(DirectIrohFixtures.ready(client: Memory.kept.endpointID))
        harness.select()
        try await eventually("the answer is dialled") { endpoint.dials.count == 1 }
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        XCTAssertEqual(memory.asks, 0)

        harness.rendezvous.answer(lastingAnswer)
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the public name is asked about the lasting path") { memory.asked.count == 1 }
        memory.asked[0].resolve(.current)
        try await eventually("its yes is kept") { memory.events.last == "confirmed" }
        XCTAssertTrue(harness.scheduler.fire(300))
        try await eventually("and it is asked again five minutes later") { memory.asked.count == 2 }
        memory.asked[1].resolve(.current)
        try await eventually("and after that") { harness.scheduler.pending.contains(300) }
        XCTAssertEqual(harness.reports, [.usable(generation: "boot:1")])
    }

    func testAStayThatBeganWithoutTheKeptKeyUsesNothingOfTheMemoryAndTakesTheKeptKeyAfterAReturn() async throws {
        // Reader on e89787b3: the iPhone was locked when the stay began, so the key is one made
        // for this launch. It has no lasting admission, whatever an answer says.
        var readable = false
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = Harness(keptKey: { _ in readable ? Memory.kept : nil }, memory: memory.seam)
        let first = harness.engine.prepare()
        harness.select()
        try await eventually("the instance is asked") { harness.rendezvous.requests.count == 1 }
        XCTAssertEqual(harness.rendezvous.requests.map(\.clientEndpointID), [harness.engine.key.endpointID])
        XCTAssertEqual(memory.events, [])

        // "Lasting", said of the launch key: neither remembered nor a reason to forget what the
        // kept key has, and the path has its ordinary deadline.
        harness.rendezvous.held[0].resolve(
            DirectIrohFixtures.ready(client: harness.engine.key.endpointID, lasting: true, signIn: Memory.tag)
        )
        try await eventually("the answer is dialled") { first.dials.count == 1 }
        first.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        XCTAssertEqual(memory.events, ["local"])
        XCTAssertNotNil(memory.offer)
        XCTAssertTrue(harness.scheduler.pending.contains(300))

        // Unlocked, away and back: the kept key, and with it what is remembered.
        readable = true
        harness.notifications.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        let second = harness.engine.prepare()
        harness.notifications.post(name: UIApplication.willEnterForegroundNotification, object: nil)
        try await eventually("the remembered endpoint is dialled with the kept key") { second.dials.count == 1 }
        XCTAssertEqual(harness.rendezvous.requests.last?.clientEndpointID, Memory.kept.endpointID)
        XCTAssertEqual(harness.engine.secrets.last, Memory.kept.secret)
        try await eventually("and the public name is asked") { memory.asks == 1 }
    }

    func testADialThatEndedAtTheBindLeavesNoMarkOfALocalDial() async throws {
        // Codex on 4bd6965f: the mark lets memory be dialled before any answer, so it must mean
        // that packets really went to local addresses under an answer.
        let memory = Memory()
        let harness = memoryHarness(memory)
        let gate = harness.engine.holdBinds()
        harness.rendezvous.answer(lastingAnswer)
        harness.select()
        try await eventually("the bind is under way") { harness.log.count(of: "bind") == 1 }
        gate.fail(DirectIrohError.timedOut)
        try await eventually("the dial ended") { harness.reports == [.answeredWithoutLink] }
        XCTAssertFalse(memory.events.contains("local"))
        XCTAssertTrue(memory.events.contains("fault bind answer"))
        // A connect that was started and failed did send them.
        harness.transport.deselect()
        let second = Memory()
        let other = memoryHarness(second)
        let endpoint = other.engine.prepare()
        other.rendezvous.answer(lastingAnswer)
        other.select()
        try await eventually("the answer is dialled") { endpoint.dials.count == 1 }
        endpoint.connection.fail(DirectIrohError.timedOut)
        try await eventually("the dial ended") { other.reports == [.answeredWithoutLink] }
        XCTAssertTrue(second.events.contains("local"))
        XCTAssertTrue(second.events.contains("fault no_answer answer"))
    }

    func testADialFromMemoryThatFailsReportsNoAnswerAndGetsItsWordFromTheNextAnswer() async throws {
        for changed in [false, true] {
            let memory = Memory()
            memory.offer = Memory.remembered
            let harness = memoryHarness(memory)
            let endpoint = harness.engine.prepare()
            harness.select()
            try await eventually("the remembered endpoint is dialled") { endpoint.dials.count == 1 }
            try await eventually("the public name is asked") { memory.asked.count == 1 }
            endpoint.connection.fail(DirectIrohError.timedOut)
            try await eventually("the dial ended") { harness.log.count(of: "endpoint.close") == 1 }
            // No answer was involved: none is reported as having ended without a link, and the
            // request that was sent beside the dial is still the only one.
            XCTAssertEqual(harness.reports, [])
            XCTAssertEqual(harness.rendezvous.requests.count, 1)
            XCTAssertFalse(harness.transport.awaitsPublicWord)
            XCTAssertFalse(harness.scheduler.pending.contains(3.5))
            XCTAssertFalse(memory.events.contains { $0.hasPrefix("fault") })

            let second = harness.engine.prepare()
            harness.rendezvous.held[0].resolve(changed ? answerNamingAnotherEndpoint : lastingAnswer)
            try await eventually("the answer is dialled") { second.dials.count == 1 }
            XCTAssertEqual(
                memory.events.filter { $0.hasPrefix("fault") },
                [changed ? "fault key_changed memory" : "fault no_answer memory"]
            )
            XCTAssertEqual(
                second.dials.map(\.endpointID),
                [changed ? Memory.otherEndpoint : DirectIrohFixtures.instanceEndpoint]
            )
            harness.transport.deselect()
        }
    }

    func testOnlyALastingAnswerIsRememberedAndASignInOrNoDirectPathForgets() async throws {
        // Lasting: remembered, with no deadline; unconfirmed, so the public name is asked.
        let memory = Memory()
        memory.unconfirmed = true
        let harness = memoryHarness(memory)
        let endpoint = harness.engine.prepare()
        harness.rendezvous.answer(lastingAnswer)
        harness.select()
        try await eventually("the answer is dialled") { endpoint.dials.count == 1 }
        try await eventually("the public name is asked about it") { memory.asked.count == 1 }
        XCTAssertEqual(memory.events.prefix(2), ["remember boot:1", "ask alice-app.avibe.bot"])
        endpoint.connection.resolve(harness.makeConnection(answers: [DirectIrohFakeConnection.established]))
        // A path under an answer waits for nobody.
        try await eventually("the path is usable") { harness.reports == [.usable(generation: "boot:1")] }
        // Packets went to local addresses under an answer: memory may be dialled from now on.
        XCTAssertTrue(memory.events.contains("local"))
        XCTAssertFalse(harness.scheduler.pending.contains(300))
        XCTAssertFalse(harness.scheduler.pending.contains(3.5))

        // The instance asks for a sign-in: forgotten, and the path that had no deadline is closed.
        harness.rendezvous.fail(DirectRendezvousFetchError.refused(status: 401))
        XCTAssertTrue(harness.scheduler.fire(240))
        try await eventually("the path is closed") { harness.reports.last == .lost(.revocation) }
        XCTAssertEqual(memory.events.last, "forget")
        XCTAssertEqual(harness.log.count(of: "connection.close"), 1)
        harness.transport.deselect()

        // An answer that does not say lasting, and one that offers no direct path, forget too.
        for answer in [
            DirectIrohFixtures.ready(client: Memory.kept.endpointID, signIn: Memory.tag),
            DirectIrohFixtures.ready(client: Memory.kept.endpointID, lasting: true),
            DirectIrohFixtures.unavailable(retryAfterSeconds: 60),
        ] {
            let memory = Memory()
            let harness = memoryHarness(memory)
            _ = harness.engine.prepare()
            harness.rendezvous.answer(answer)
            harness.select()
            try await eventually("the answer is taken") { memory.events.contains("forget") }
            XCTAssertFalse(memory.events.contains { $0.hasPrefix("remember") })
            harness.transport.deselect()
        }
    }

    func testMemoryIsDialledOnceForAStayAndAgainAfterAReturn() async throws {
        let memory = Memory()
        memory.offer = Memory.remembered
        let harness = memoryHarness(memory)
        let first = harness.engine.prepare()
        harness.select()
        try await eventually("the remembered endpoint is dialled") { first.dials.count == 1 }
        first.connection.fail(DirectIrohError.timedOut)
        try await eventually("the dial ended") { harness.log.count(of: "endpoint.close") == 1 }
        // The request fails too: the ladder asks again, and memory is not dialled a second time.
        harness.rendezvous.held[0].fail(DirectRendezvousFetchError.failed)
        try await eventually("a retry is set") { harness.scheduler.pending.contains(0.25) }
        harness.rendezvous.fail(DirectRendezvousFetchError.failed)
        XCTAssertTrue(harness.scheduler.fire(0.25))
        try await eventually("asked again") { harness.rendezvous.requests.count == 2 }
        XCTAssertEqual(harness.engine.bound.count, 1)

        // Away and back: dialled from memory again, once.
        harness.notifications.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        let second = harness.engine.prepare()
        harness.notifications.post(name: UIApplication.willEnterForegroundNotification, object: nil)
        try await eventually("dialled again on the return") { second.dials.count == 1 }
        try await eventually("and the public name is asked again") { memory.asks == 2 }
    }

    func testWithoutAKeptKeyOrAMemoryNothingIsDialledBeforeAnAnswer() async throws {
        // The Keychain gave no key: the launch key has no lasting admission, so nothing is dialled from memory.
        let memory = Memory()
        memory.offer = Memory.remembered
        memory.recently = true
        let harness = Harness(memory: memory.seam)
        harness.select()
        try await eventually("the instance is asked") { harness.rendezvous.requests.count == 1 }
        XCTAssertEqual(harness.log.all, ["key"])
        XCTAssertEqual(memory.events, [])
        XCTAssertFalse(harness.transport.awaitsPublicWord)
    }

    // MARK: Helpers

    @MainActor
    private final class Harness {
        /// Bounds no test should reach: a slow simulator must not turn a
        /// stand-in that answers at once into a timeout.
        static let patientTiming: DirectIrohTiming = {
            var timing = DirectIrohTiming()
            timing.fetchSeconds = 120
            timing.bindSeconds = 120
            timing.dialSeconds = 120
            timing.relayDialSeconds = 120
            timing.probeSeconds = 120
            return timing
        }()

        let log = DirectIrohEventLog()
        let engine: DirectIrohFakeEngine
        let scheduler = DirectIrohManualScheduler()
        let network = DirectIrohFakeNetwork()
        let rendezvous = DirectIrohFakeRendezvous()
        let notifications = NotificationCenter()
        let clock = DirectIrohManualClock()
        let transport: DirectIrohTransport
        private(set) var reports: [DirectIrohReport] = []
        /// What the stand-ins had been asked to do when each report came.
        private(set) var logAtReports: [[String]] = []
        /// What the one hearing the reports does, in the report's own turn.
        var onReport: ((DirectIrohReport) -> Void)?
        private(set) var selection = DirectIrohFixtures.selection(1)

        init(
            timing: DirectIrohTiming = Harness.patientTiming,
            isInBackground: Bool = false,
            keptKey: DirectIrohKeptKey? = nil,
            memory: DirectIrohMemory? = nil
        ) {
            let engine = DirectIrohFakeEngine(log: log)
            let rendezvous = rendezvous
            let clock = clock
            self.engine = engine
            transport = DirectIrohTransport(
                engine: engine,
                fetchRendezvous: { selection, clientEndpointID in
                    try await rendezvous.fetch(selection, clientEndpointID)
                },
                keptKey: keptKey,
                memory: memory,
                network: network,
                scheduler: scheduler,
                timing: timing,
                notificationCenter: notifications,
                isInBackground: isInBackground,
                uptime: { clock.read() }
            )
        }

        func select(_ selection: DirectIrohSelection = DirectIrohFixtures.selection(1)) {
            self.selection = selection
            transport.select(selection) { [weak self] report in
                guard let self else {
                    return
                }
                self.reports.append(report)
                self.logAtReports.append(self.log.all)
                self.onReport?(report)
            }
        }

        func tag(_ generation: String, path: Int = 1) -> DirectIrohStreamTag {
            DirectIrohStreamTag(
                selection: selection,
                rendezvousGeneration: generation,
                pathGeneration: path
            )
        }

        /// A connection to the instance the fixtures name.
        func makeConnection(answers: [Data]) -> DirectIrohFakeConnection {
            DirectIrohFakeConnection(
                log: log,
                remote: DirectIrohFixtures.instanceEndpoint,
                answers: answers
            )
        }

        /// Brings a path up: selects (or fires the timer of `firing`
        /// seconds that asks again), answers the rendezvous, and lets the
        /// dial and the probe succeed.
        func bringUp(
            generation: String,
            answers: [Data] = [DirectIrohFakeConnection.established],
            addresses: [[String: String]]? = nil,
            relay: [String: String]? = nil,
            firing: TimeInterval? = nil,
            file: StaticString = #filePath,
            line: UInt = #line
        ) async throws -> DirectIrohFakeConnection {
            let endpoint = engine.prepare()
            let connection = makeConnection(answers: answers)
            endpoint.connection.resolve(connection)
            rendezvous.answer(
                addresses.map {
                    DirectIrohFixtures.ready(
                        generation: generation, client: engine.key.endpointID, addresses: $0, relay: relay
                    )
                } ?? DirectIrohFixtures.ready(generation: generation, client: engine.key.endpointID, relay: relay)
            )
            let reported = reports.count
            if let firing {
                XCTAssertTrue(scheduler.fire(firing), file: file, line: line)
            } else {
                select()
            }
            try await directIrohEventually("the path comes up", file: file, line: line) {
                self.reports.count == reported + 1
            }
            XCTAssertEqual(reports.last, .usable(generation: generation), file: file, line: line)
            return connection
        }
    }

    private static func failure<Value>(of outcome: Result<Value, Error>?) -> Error? {
        guard case .failure(let error)? = outcome else {
            return nil
        }
        return error
    }

    private func assertStale(
        file: StaticString = #filePath,
        line: UInt = #line,
        _ operation: () async throws -> Void
    ) async {
        await assertThrows(.stale, file: file, line: line, operation)
    }

    private func assertCancelled(
        file: StaticString = #filePath,
        line: UInt = #line,
        _ operation: () async throws -> Void
    ) async {
        await assertThrows(.cancelled, file: file, line: line, operation)
    }

    private func assertThrows(
        _ expected: DirectIrohError,
        file: StaticString,
        line: UInt,
        _ operation: () async throws -> Void
    ) async {
        do {
            try await operation()
            XCTFail("Nothing was thrown.", file: file, line: line)
        } catch {
            XCTAssertEqual(error as? DirectIrohError, expected, file: file, line: line)
        }
    }

    private func eventually(
        _ description: String,
        file: StaticString = #filePath,
        line: UInt = #line,
        _ condition: @MainActor () -> Bool
    ) async throws {
        try await directIrohEventually(description, file: file, line: line, condition)
    }
}
