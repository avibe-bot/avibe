import Network
import ObjectiveC
import UIKit
import WebKit
import XCTest
@testable import Avibe

/// The path controller, driven through the App's own
/// `MobileSessionCoordinator` and `AccountWebsiteDataStore`, with stand-ins
/// only for the account transport, the direct transport, and the public
/// origin. Connections are real loopback sockets to the real listener.
final class DirectPathControllerTests: XCTestCase {
    private let one = "instance-one.example"
    private let two = "instance-two.example"
    private let established = "HTTP/1.1 200 Connection Established\r\n\r\n"

    // MARK: The route

    @MainActor
    func testTheFirstRouteBindsOneLoopbackListenerAndTheRouteOnlyEverGrows() async throws {
        try assertSocketScanSeesListeners()
        let listening = try listeningSockets()
        let routeWrites = try ProxyConfigurationWrites.count()
        let harness = try Harness(test: self)
        try await harness.signIn()
        // Nothing exists before a runtime opens.
        XCTAssertEqual(try newListeners(since: listening), [])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)

        try await harness.select("instance-1")

        let listener = try XCTUnwrap(try newListeners(since: listening).first)
        XCTAssertEqual(try newListeners(since: listening), [listener])
        XCTAssertEqual(listener.address, "127.0.0.1")
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites + 1)
        let route = try XCTUnwrap(harness.currentRoutes.first)
        XCTAssertEqual(harness.currentRoutes.count, 1)
        XCTAssertEqual(route.matchDomains, [one])
        XCTAssertTrue(route.allowFailover)
        // The transport is told exactly what it is asked to reach.
        let target = try XCTUnwrap(harness.transport.selections.last)
        XCTAssertEqual(target.runtime.instance.id, "instance-1")
        XCTAssertEqual(target.authority.connectTarget, "instance-one.example:443")
        XCTAssertEqual(target.storeIdentifier, harness.websiteDataStore.identifier)
        // Selecting is not preferring.
        XCTAssertEqual(harness.status("instance-1"), .initial)

        // Another instance joins the same route on the same listener.
        try await harness.select("instance-2")
        XCTAssertEqual(try newListeners(since: listening), [listener])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites + 2)
        XCTAssertEqual(harness.currentRoutes.first?.matchDomains, [one, two])

        // Going back writes nothing: the host is already routed.
        try await harness.select("instance-1")
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites + 2)
        XCTAssertEqual(harness.currentRoutes.first?.matchDomains, [one, two])
    }

    @MainActor
    func testAnInstanceThatIsNotOnTheDefaultHTTPSPortGetsNoRouteAndNoListener() async throws {
        let listening = try listeningSockets()
        let routeWrites = try ProxyConfigurationWrites.count()
        let harness = try Harness(test: self)
        try await harness.signIn()

        try await harness.select("instance-custom-port")

        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        XCTAssertEqual(try newListeners(since: listening), [])
        XCTAssertEqual(harness.transport.selections.count, 0)
    }

    /// The first open does not wait for a slow first bind, and is not shut
    /// out of the direct path by it. The host gets its route when the bind
    /// is confirmed (WebKit uses it from its next new connection:
    /// docs/plans/remote-direct-ios.md section 2), the miss is on record,
    /// and the documents hear `direct` only once a connection of the host
    /// has reached the listener.
    @MainActor
    func testAHostLoadedBeforeTheFirstBindWasConfirmedGetsItsRouteWhenItIs() async throws {
        let routeWrites = try ProxyConfigurationWrites.count()
        // No time at all for the listener: the first open cannot wait.
        let harness = try Harness(
            timing: DirectPathTiming(listenerWaitSeconds: 0, rebindSeconds: 10),
            test: self
        )
        try await harness.signIn()
        let store = harness.websiteDataStore.identifier

        try await harness.select("instance-1")

        // The open went ahead, and the host is not shut out.
        let runtime = try XCTUnwrap(harness.lastOpened)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        XCTAssertFalse(harness.controller.routeOwner.isExcluded(one, store: store))

        // The bind is confirmed: the route, the selection, and the record.
        try await eventually { harness.transport.selections.count == 1 }
        XCTAssertTrue(harness.controller.routeOwner.routes(one, store: store))
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites + 1)
        XCTAssertTrue(try XCTUnwrap(harness.currentRoutes.first).allowFailover)
        let record = harness.controller.listenerFailures
        XCTAssertEqual(record.map(\.step), [.late])
        XCTAssertGreaterThanOrEqual(try XCTUnwrap(record.first?.code), 0)
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.status("instance-1").listenerFaults.map(\.step), [.late])

        // The transport is usable. Nothing of the page passes through the
        // listener yet, so its documents still hear `tunnel`.
        let target = try XCTUnwrap(harness.transport.selections.last)
        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        XCTAssertNil(harness.status("instance-1").path)
        XCTAssertFalse(harness.preferences.contains(.direct))
        let sequence = harness.status("instance-1").sequence

        // WebKit brings a connection of the host to the listener: it is
        // planned as any other, and the documents are told once.
        let authority = try XCTUnwrap(DirectAuthority(host: one))
        XCTAssertNotNil(harness.controller.plan(for: authority)?.openDirect)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        XCTAssertEqual(harness.status("instance-1").sequence, sequence + 1)
        XCTAssertEqual(harness.preferences.last, .direct)
        _ = harness.controller.plan(for: authority)
        XCTAssertEqual(harness.status("instance-1").sequence, sequence + 1)
    }

    /// A host that is left before the first bind is confirmed gets no route
    /// on that store, then or later, and the listener nothing waits for is
    /// not kept. The next host's open starts another.
    @MainActor
    func testAHostLeftBeforeTheFirstBindWasConfirmedGetsNoRoute() async throws {
        let listening = try listeningSockets()
        let routeWrites = try ProxyConfigurationWrites.count()
        let harness = try Harness(
            timing: DirectPathTiming(listenerWaitSeconds: 0, rebindSeconds: 10),
            test: self
        )
        try await harness.signIn()
        let store = harness.websiteDataStore.identifier
        _ = try harness.coordinator.selectInstance(id: "instance-1")
        let first = try XCTUnwrap(harness.lastOpened)

        await harness.controller.prepareRoute(for: first) { harness.coordinator.isCurrentRuntime(first) }
        // The precondition of this test: the bind is still under way.
        XCTAssertEqual(harness.controller.listenerState, .binding)
        harness.controller.runtimeDidStop()

        XCTAssertTrue(harness.controller.routeOwner.isExcluded(one, store: store))
        XCTAssertEqual(harness.controller.listenerState, .none)
        try await eventually { try newListeners(since: listening).isEmpty }
        // Retired before it was confirmed: neither a failure nor a late bind.
        XCTAssertEqual(harness.controller.listenerFailures, [])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        XCTAssertEqual(harness.transport.selections.count, 0)

        // Another host is not affected, and the first one stays without.
        try await harness.select("instance-2")
        try await eventually { harness.controller.routeOwner.routes(self.two, store: store) }
        try await harness.select("instance-1")
        XCTAssertFalse(harness.controller.routeOwner.routes(one, store: store))
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites + 1)
    }

    /// A first bind that fails after the open went ahead leaves what it
    /// left before: no route for that host on that store, no listener, and
    /// its own failure on record, not a late bind.
    @MainActor
    func testAFirstBindThatFailsAfterTheOpenWentAheadLeavesTheHostWithoutARoute() async throws {
        let listening = try listeningSockets()
        let routeWrites = try ProxyConfigurationWrites.count()
        // No wait, and no time for the ownership check: never confirmed.
        let harness = try Harness(
            timing: DirectPathTiming(listenerWaitSeconds: 0, rebindSeconds: 0),
            test: self
        )
        try await harness.signIn()
        let store = harness.websiteDataStore.identifier

        try await harness.select("instance-1")

        try await eventually { harness.controller.routeOwner.isExcluded(self.one, store: store) }
        try await eventually { try newListeners(since: listening).isEmpty }
        XCTAssertEqual(harness.controller.listenerState, .none)
        XCTAssertFalse(harness.controller.listenerFailures.contains { $0.step == .late })
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        XCTAssertEqual(harness.transport.selections.count, 0)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
    }

    @MainActor
    func testAnOpenThatIsNoLongerWantedAddsNothingAndLeavesNoListener() async throws {
        let listening = try listeningSockets()
        let routeWrites = try ProxyConfigurationWrites.count()
        let harness = try Harness(test: self)
        try await harness.signIn()
        _ = try harness.coordinator.selectInstance(id: "instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)

        await harness.controller.prepareRoute(for: runtime, stillWanted: { false })

        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        XCTAssertFalse(
            harness.controller.routeOwner.isExcluded(one, store: harness.websiteDataStore.identifier)
        )
        try await eventually { try newListeners(since: listening).isEmpty }
    }

    @MainActor
    func testTheRouteOwnerOnlyAddsAndStopsAtSixteenHosts() throws {
        let owner = DirectRouteOwner()
        let store = UUID()
        let dataStore = WKWebsiteDataStore.nonPersistent()
        let hosts = (1...17).map { "host-\($0).example" }

        for host in hosts.prefix(16) {
            XCTAssertTrue(owner.add(host, store: store, dataStore: dataStore, port: 40_000))
        }
        XCTAssertFalse(owner.add(hosts[16], store: store, dataStore: dataStore, port: 40_000))
        XCTAssertEqual(dataStore.proxyConfigurations.first?.matchDomains, Array(hosts.prefix(16)))
        XCTAssertEqual(dataStore.proxyConfigurations.count, 1)
        // A host already routed is still routed; nothing is ever removed.
        XCTAssertTrue(owner.add(hosts[0], store: store, dataStore: dataStore, port: 40_000))

        // An excluded host is never added to its store.
        let other = UUID()
        let otherStore = WKWebsiteDataStore.nonPersistent()
        owner.exclude(hosts[1], store: other)
        XCTAssertFalse(owner.add(hosts[1], store: other, dataStore: otherStore, port: 40_000))
        XCTAssertTrue(owner.add(hosts[0], store: other, dataStore: otherStore, port: 40_000))
        XCTAssertEqual(otherStore.proxyConfigurations.first?.matchDomains, [hosts[0]])
        // Routing a host makes a later exclusion of it on that store moot.
        owner.exclude(hosts[0], store: other)
        XCTAssertFalse(owner.isExcluded(hosts[0], store: other))
    }

    /// Checks what the owner writes, not what WebKit does with the array.
    @MainActor
    func testHostPolicyRewriteKeepsTheOtherHostAndStoreIndependent() throws {
        let owner = DirectRouteOwner()
        let store = UUID()
        let data = WKWebsiteDataStore.nonPersistent()
        XCTAssertTrue(owner.add(one, store: store, dataStore: data, port: 40_000))
        XCTAssertTrue(owner.add(two, store: store, dataStore: data, port: 40_000))
        let before = try ProxyConfigurationWrites.count()
        XCTAssertTrue(owner.rewrite(one, store: store, dataStore: data, port: 40_000, allowsFailover: false))
        XCTAssertTrue(owner.rewrite(one, store: store, dataStore: data, port: 40_000, allowsFailover: false))
        XCTAssertEqual(try ProxyConfigurationWrites.count(), before + 1)
        XCTAssertEqual(data.proxyConfigurations.filter { !$0.allowFailover }.map(\.matchDomains), [[one]])
        XCTAssertEqual(data.proxyConfigurations.filter(\.allowFailover).map(\.matchDomains), [[two]])
        let fresh = WKWebsiteDataStore.nonPersistent()
        XCTAssertTrue(owner.add(one, store: UUID(), dataStore: fresh, port: 40_000))
        XCTAssertEqual(fresh.proxyConfigurations.count, 1)
        XCTAssertEqual(fresh.proxyConfigurations.first?.allowFailover, true)
        XCTAssertTrue(owner.rewrite(one, store: store, dataStore: data, port: 40_000, allowsFailover: true))
        XCTAssertEqual(data.proxyConfigurations.count, 1)
        XCTAssertEqual(data.proxyConfigurations.first?.matchDomains, [one, two])
        XCTAssertEqual(data.proxyConfigurations.first?.allowFailover, true)
    }

    /// The count the open's log line reads: one per write onto a store, none
    /// for a repeated policy, and kept apart by store.
    @MainActor
    func testTheRouteOwnerCountsItsWritesByStore() {
        let owner = DirectRouteOwner()
        let store = UUID()
        let other = UUID()
        let data = WKWebsiteDataStore.nonPersistent()
        XCTAssertEqual(owner.writeCount(store: store), 0)
        XCTAssertTrue(owner.add(one, store: store, dataStore: data, port: 40_000))
        XCTAssertTrue(owner.add(one, store: store, dataStore: data, port: 40_000))
        XCTAssertEqual(owner.writeCount(store: store), 1)
        XCTAssertTrue(owner.add(two, store: store, dataStore: data, port: 40_000))
        XCTAssertTrue(owner.rewrite(one, store: store, dataStore: data, port: 40_000, allowsFailover: false))
        XCTAssertTrue(owner.rewrite(one, store: store, dataStore: data, port: 40_000, allowsFailover: false))
        XCTAssertEqual(owner.writeCount(store: store), 3)
        XCTAssertTrue(owner.remove(two, store: store, dataStore: data))
        XCTAssertEqual(owner.writeCount(store: store), 4)
        XCTAssertEqual(owner.writeCount(store: other), 0)
    }

    // MARK: Probation

    /// A path that died soon after it was taken into use is not used again
    /// at once: its next link waits, and meanwhile the page hears of no
    /// direct path and its connections go by the tunnel. The level and the
    /// link that was made to wait are reported.
    @MainActor
    func testALinkAfterAnEarlyDeathWaitsAndThePageIsOnTheTunnelMeanwhile() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let authority = try XCTUnwrap(DirectAuthority(host: one))
        harness.transport.currentPath = .ipv4
        harness.transport.selectedPath = DirectSelectedPath(kind: .ipv4, local: true, rttMs: 3)

        // The first link is used at once, and nothing waits.
        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        XCTAssertEqual(harness.probationStore.levels, [:])
        // It dies ten seconds later: an early death. As with the real
        // transport, no path is named any more when the loss is reported.
        harness.probationTime.advance(10_000)
        harness.transport.currentPath = nil
        harness.transport.selectedPath = nil
        harness.transport.report(.lost(.idle), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        XCTAssertEqual(harness.probationStore.levels.values.map(\.level), [1])
        XCTAssertEqual(harness.probationStore.levels.values.map(\.rose), [.adopted])

        // The next link, a minute later and through the relay, waits half
        // a minute.
        harness.pathUseClock.now += 60
        harness.transport.currentPath = .relay
        harness.transport.selectedPath = DirectSelectedPath(kind: .relay, local: nil, rttMs: 90)
        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        XCTAssertNil(harness.status("instance-1").path)
        let waiting = try XCTUnwrap(harness.controller.plan(for: authority))
        XCTAssertNil(waiting.openDirect)
        XCTAssertNotNil(waiting.openPublic)
        // Its wait and its probe are running.
        try await eventually { harness.probationTime.sleeping == 2 }
        harness.probationTime.advance(29_000)
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        XCTAssertEqual(harness.transport.waitingProbes, 0)
        // A report that it is still usable does not shorten the wait.
        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)

        harness.probationTime.advance(1_000)
        try await eventually { harness.status("instance-1").preferred == .direct }
        XCTAssertEqual(harness.status("instance-1").path, .relay)
        XCTAssertNotNil(try XCTUnwrap(harness.controller.plan(for: authority)).openDirect)
        // Adopted: its probe has stopped. What is left is the time it must
        // hold to clear the level.
        try await eventually { harness.probationTime.sleeping == 1 }

        // Two rows. The minute of the death: the level it raised, under
        // the kind of path the dead link was on, with nothing held. The
        // minute after: the same level, and the one link made to wait.
        harness.pathUseClock.now += 60
        let scope = DirectPathUse.Scope(store: harness.websiteDataStore.identifier, host: one)
        let rows = try harness.pathUse.pendingGuard(for: scope).json.map {
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any])
        }
        XCTAssertEqual(rows.count, 2)
        XCTAssertEqual(Set(try XCTUnwrap(rows.first).keys), ["client", "age_min", "path", "guard_level_s", "guard_rose", "held"])
        XCTAssertEqual(rows.map { $0["client"] as? String }, ["ios", "ios"])
        XCTAssertEqual(rows.map { $0["age_min"] as? Int }, [2, 1])
        XCTAssertEqual(rows.map { $0["path"] as? String }, ["lan", "relay"])
        XCTAssertEqual(rows.map { $0["guard_level_s"] as? Int }, [30, 30])
        XCTAssertEqual(rows.map { $0["guard_rose"] as? String }, ["adopted", "adopted"])
        XCTAssertEqual(rows.map { $0["held"] as? Int }, [0, 1])

        // It holds ten minutes: the level is cleared in the store then, not
        // at the next event, so a launch soon after does not wait again.
        XCTAssertEqual(harness.probationStore.levels.values.map(\.level), [1])
        harness.probationTime.advance(599_000)
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertEqual(harness.probationStore.levels.values.map(\.level), [1])
        harness.probationTime.advance(1_000)
        try await eventually { harness.probationStore.levels.isEmpty }
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
    }

    /// A waiting link carries nothing, so it is asked once a minute whether
    /// it still answers; and a link that dies while it waits makes the next
    /// one wait ten minutes.
    @MainActor
    func testAWaitingLinkIsProbedOnceAMinuteAndADeathOnProbationRaisesTheWait() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)

        harness.transport.report(.usable(generation: "g1"), for: target)
        harness.transport.report(.lost(.idle), for: target)
        // On probation for half a minute, and its probe fails.
        harness.transport.report(.usable(generation: "g1"), for: target)
        try await eventually { harness.probationTime.sleeping == 2 }
        harness.transport.report(.lost(.probeTimeout), for: target)
        XCTAssertEqual(harness.probationStore.levels.values.map(\.level), [2])
        XCTAssertEqual(harness.probationStore.levels.values.map(\.rose), [.probation])
        try await eventually { harness.probationTime.sleeping == 0 }

        // Ten minutes now, with a probe each minute.
        harness.transport.report(.usable(generation: "g1"), for: target)
        try await eventually { harness.probationTime.sleeping == 2 }
        harness.probationTime.advance(60_000)
        try await eventually { harness.transport.waitingProbes == 1 }
        try await eventually { harness.probationTime.sleeping == 2 }
        harness.probationTime.advance(60_000)
        try await eventually { harness.transport.waitingProbes == 2 }
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        try await eventually { harness.probationTime.sleeping == 2 }
        harness.probationTime.advance(480_000)
        try await eventually { harness.status("instance-1").preferred == .direct }
    }

    /// Only a death of the path raises the level: a close the instance
    /// sent, a newer answer, or the App leaving does not, and the next link
    /// is used at once.
    @MainActor
    func testACloseTheInstanceSentANewerAnswerOrTheBackgroundRaisesNothing() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)

        for cause in [DirectLossCause.closedByPeer, .revocation, .notReady, .superseded, .withdrawn] {
            harness.transport.report(.usable(generation: "g1"), for: target)
            XCTAssertEqual(harness.status("instance-1").preferred, .direct, cause.rawValue)
            harness.transport.report(.lost(cause), for: target)
            XCTAssertEqual(harness.status("instance-1").preferred, .tunnel, cause.rawValue)
        }
        XCTAssertEqual(harness.probationStore.levels.values.map(\.level).filter { $0 > 0 }, [])

        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        harness.enterBackground()
        try await eventually { harness.controller.listenerState != .ready }
        harness.enterForeground()
        try await eventually { harness.controller.listenerState == .ready }
        try await eventually { harness.transport.selections.count > 1 }
        harness.transport.report(.usable(generation: "g1"), for: try XCTUnwrap(harness.transport.selections.last))
        try await eventually { harness.status("instance-1").preferred == .direct }
        XCTAssertEqual(harness.probationStore.levels.values.map(\.level).filter { $0 > 0 }, [])
        XCTAssertEqual(harness.probationTime.sleeping, 0)
    }

    /// With the tunnel ruled out there is nothing to wait on: a link is
    /// used at once whatever the level, and the level is still kept. When
    /// the user allows the tunnel again on a live link, that link waits the
    /// level's time from then.
    @MainActor
    func testWithTheTunnelRuledOutALinkIsUsedAtOnceAndWaitsOnceTheTunnelIsAllowedAgain() async throws {
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        harness.transport.currentPath = .ipv4

        harness.transport.report(.usable(generation: "g1"), for: target)
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        // An early death under this choice is counted as any other.
        harness.transport.report(.lost(.idle), for: target)
        XCTAssertEqual(harness.probationStore.levels.values.map(\.level), [1])
        // The next link is used at once all the same: nothing waits but
        // the time it must hold to clear the level.
        harness.transport.report(.usable(generation: "g1"), for: target)
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        try await eventually { harness.probationTime.sleeping == 1 }

        // The tunnel is allowed again: the link's turn starts over, on
        // probation, and the page is on the tunnel until it is adopted.
        controller.setDirectOnly(false, forInstanceURL: url)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        try await eventually { harness.probationTime.sleeping == 2 }
        harness.probationTime.advance(30_000)
        try await eventually { harness.status("instance-1").preferred == .direct }
    }

    /// The level outlives the launch: a controller that starts with a
    /// stored level makes its first link wait.
    @MainActor
    func testAStoredLevelMakesTheFirstLinkOfALaunchWait() async throws {
        let clock = DirectProbationTestClock()
        let key = DirectProbationDefaultsStore.entry(accountID: "account-1", host: one)
        let stored = [key: DirectProbationRecord(level: 1, rose: .adopted, lastEarlyWallMs: clock.clock.wall() - 60_000)]
        let harness = try Harness(probation: stored, probationTime: clock, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)

        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        try await eventually { harness.probationTime.sleeping == 2 }
        harness.probationTime.advance(30_000)
        try await eventually { harness.status("instance-1").preferred == .direct }
        XCTAssertEqual(harness.probationStore.levels, stored)
    }

    // MARK: No fail-over in the background

    /// At the background an automatic host's route loses fail-over before
    /// anything is cut, and the App waits there for the route to reach
    /// WebKit: a GET in flight on a connection the cut ends is sent again
    /// by WebKit itself, and with fail-over it would go on a connection of
    /// WebKit's own, which the returned page then rides. The return keeps
    /// fail-over off while the listener re-binds and puts it back once the
    /// listener serves again.
    @MainActor
    func testTheBackgroundTakesFailoverOffTheRouteBeforeItCutsAndTheReturnPutsItBack() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(
            timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10, backgroundRouteSettleSeconds: 0.3),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: target)
        let relayed = LoopbackClient(port: port)
        defer { relayed.close() }
        let stream = try await establishDirect(relayed, harness: harness)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        let writes = try ProxyConfigurationWrites.count()

        let clock = ContinuousClock()
        let left = clock.now
        harness.enterBackground()
        // In the background's own turn: the route is written, the wait has
        // passed, and the connection has not been cut yet.
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(harness.currentRoutes.first?.matchDomains, [one])
        XCTAssertGreaterThanOrEqual(left.duration(to: clock.now), .milliseconds(300))
        XCTAssertFalse(stream.isCancelled)
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes + 1)
        try await eventually { stream.isCancelled }
        // Nothing gives it back while the App is away, until the App itself
        // asks: then the same wait follows that write, before its request.
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        let asked = clock.now
        harness.controller.beginAppRequest()()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertGreaterThanOrEqual(asked.duration(to: clock.now), .milliseconds(300))
        // The return holds fail-over off while re-binding, then puts it back;
        // the next stay starts without it again.
        harness.enterForeground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes + 4)
        harness.enterBackground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes + 5)

        harness.enterForeground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes + 5)
        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes + 6)
    }

    /// A request the App itself makes in the background needs fail-over
    /// (its port is closed there): it says so first, the route gets
    /// fail-over back in that turn, once, and keeps it for that stay. The
    /// next stay in the background starts without it again.
    @MainActor
    func testAnAppRequestInTheBackgroundGetsFailoverBackForThatStay() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10, backgroundRouteSettleSeconds: 0),
            test: self
        )
        let controller = harness.controller
        try await harness.signIn()
        try await harness.select("instance-1")
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])

        // In the foreground it changes nothing, and one that has ended
        // before the App leaves keeps nothing.
        let writes = try ProxyConfigurationWrites.count()
        controller.beginAppRequest()()
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes)

        harness.enterBackground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        let ended = controller.beginAppRequest()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes + 2)
        // It ends, and another begins: nothing is written again, and the
        // route keeps fail-over for the rest of the stay.
        ended()
        ended()
        controller.beginAppRequest()()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes + 2)

        // The return holds fail-over off while re-binding, then puts it back;
        // the next stay takes it again.
        harness.enterForeground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        try await eventually { controller.listenerState == .ready }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes + 4)
        harness.enterBackground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
    }

    /// A request of the App's own that began in front and is still under
    /// way when the App leaves keeps fail-over for that stay: its GET would
    /// otherwise fail where WebKit's repeat used to carry it (a take's read
    /// of the draft, then its message). Once it has ended, the next stay is
    /// without fail-over again; and an end that arrives after the account
    /// changed counts for nothing.
    @MainActor
    func testAnAppRequestUnderWayWhenTheAppLeavesKeepsFailoverForThatStay() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10, backgroundRouteSettleSeconds: 0),
            test: self
        )
        let controller = harness.controller
        try await harness.signIn()
        try await harness.select("instance-1")
        let writes = try ProxyConfigurationWrites.count()

        let first = controller.beginAppRequest()
        let second = controller.beginAppRequest()
        first()
        harness.enterBackground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes)
        // It ends in the background: the stay keeps what it had.
        second()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        harness.enterForeground()
        try await eventually { controller.listenerState == .ready }

        // Nothing under way now: the next stay is without fail-over.
        harness.enterBackground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        harness.enterForeground()
        try await eventually { controller.listenerState == .ready }

        // An end from before an account change is not counted against the
        // requests of the account that follows.
        let stale = controller.beginAppRequest()
        controller.accountWillChange()
        let current = controller.beginAppRequest()
        stale()
        // The store's route outlives the account change.
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        harness.enterBackground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        current()
    }

    /// 「仅直连和中继」 is as it was: its route has no fail-over in front
    /// or in the background, and the App's own request does not open it.
    @MainActor
    func testAStrictRouteIsUnchangedByTheBackgroundRule() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10, backgroundRouteSettleSeconds: 0),
            test: self
        )
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.select("instance-1")
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        let writes = try ProxyConfigurationWrites.count()

        harness.enterBackground()
        controller.beginAppRequest()()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        harness.enterForeground()
        try await eventually { controller.listenerState == .ready }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writes)
    }

    // MARK: The preference

    @MainActor
    func testThePreferenceFollowsTheTransportAndNoRouteIsEverWrittenForIt() async throws {
        let routeWrites = try ProxyConfigurationWrites.count()
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let afterRoute = try ProxyConfigurationWrites.count()
        XCTAssertEqual(afterRoute, routeWrites + 1)

        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1"), DirectPathStatus(preferred: .direct, sequence: 1, closure: 0))
        // Only the selected instance's origin is ever preferred direct.
        XCTAssertEqual(harness.status("instance-2").preferred, .tunnel)

        harness.transport.report(.verifying, for: target)
        XCTAssertEqual(harness.status("instance-1"), DirectPathStatus(preferred: .tunnel, sequence: 2, closure: 0))
        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        harness.transport.report(.lost(.idle), for: target)
        XCTAssertEqual(harness.status("instance-1"), DirectPathStatus(preferred: .tunnel, sequence: 4, closure: 0))
        harness.controller.runtimeDidStop()
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)

        XCTAssertEqual(harness.preferences, [.direct, .tunnel, .direct, .tunnel])
        // Ordinary loss of the path is never a failure of the listener.
        XCTAssertEqual(harness.controller.listenerState, .ready)
        XCTAssertEqual(harness.controller.listenerFailures, [])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), afterRoute)
        XCTAssertEqual(harness.currentRoutes.first?.matchDomains, [one])
    }

    @MainActor
    func testAReportForAnEndedSelectionChangesNothing() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let first = try XCTUnwrap(harness.transport.selections.last)
        try await harness.select("instance-2")
        let second = try XCTUnwrap(harness.transport.selections.last)
        XCTAssertNotEqual(first, second)

        harness.transport.report(.usable(generation: "g1"), for: first)
        XCTAssertEqual(harness.preferences, [])
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)

        await harness.websiteDataStore.rotate()
        harness.transport.report(.usable(generation: "g1"), for: second)
        XCTAssertEqual(harness.preferences, [])
        XCTAssertEqual(harness.status("instance-2").preferred, .tunnel)
    }

    @MainActor
    func testAPlanOffersDirectOnlyWhileAuthorizedAndAnOlderPlanIsFenced() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let authority = try XCTUnwrap(DirectAuthority(host: one))

        // A host that was never routed is refused.
        XCTAssertNil(harness.controller.plan(for: try XCTUnwrap(DirectAuthority(host: two))))
        let tunnelPlan = try XCTUnwrap(harness.controller.plan(for: authority))
        XCTAssertNil(tunnelPlan.openDirect)
        let tunnelCurrent = await tunnelPlan.isCurrent()
        XCTAssertTrue(tunnelCurrent)

        harness.transport.report(.usable(generation: "g1"), for: target)
        let directPlan = try XCTUnwrap(harness.controller.plan(for: authority))
        XCTAssertNotNil(directPlan.openDirect)
        let directCurrent = await directPlan.isCurrent()
        XCTAssertTrue(directCurrent)

        // Any event of the path-generation table fences both.
        harness.transport.report(.lost(.idle), for: target)
        let directAfter = await directPlan.isCurrent()
        let tunnelAfter = await tunnelPlan.isCurrent()
        XCTAssertFalse(directAfter)
        XCTAssertFalse(tunnelAfter)
        XCTAssertNil(harness.controller.plan(for: authority)?.openDirect)
    }

    @MainActor
    func testStrictBootstrapUsesTunnelThenFencesItAndAcceptsRelay() async throws {
        let harness = try Harness(test: self)
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        let authority = try XCTUnwrap(DirectAuthority(instanceURL: url))
        let controller = harness.controller
        controller.setDirectOnly(true, forInstanceURL: url)
        XCTAssertEqual(controller.loadGate(forInstanceURL: url), .held)
        XCTAssertFalse(controller.directOnlyNeedsRelaunch(forInstanceURL: url))
        try await harness.signIn()
        try await harness.select("instance-1")
        controller.noteInstanceLoad(forInstanceURL: url)
        XCTAssertFalse(try XCTUnwrap(harness.currentRoutes.first).allowFailover, "Only the listener may bootstrap")
        let bootstrap = try XCTUnwrap(controller.plan(for: authority))
        XCTAssertNil(bootstrap.openDirect)
        XCTAssertNotNil(bootstrap.openPublic)
        let target = try XCTUnwrap(harness.transport.selections.last)
        harness.transport.currentPath = .relay
        harness.transport.report(.usable(generation: "g1"), for: target)
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        XCTAssertFalse(bootstrap.isCurrent())
        let linked = try XCTUnwrap(controller.plan(for: authority))
        XCTAssertNotNil(linked.openDirect)
        XCTAssertNil(linked.openPublic)
        XCTAssertFalse(try XCTUnwrap(harness.currentRoutes.first).allowFailover)
        harness.transport.report(.lost(.idle), for: target)
        XCTAssertFalse(controller.isDirectOnlyLinked(forInstanceURL: url))
        let waiting = try XCTUnwrap(controller.plan(for: authority))
        XCTAssertNil(waiting.openDirect)
        XCTAssertNil(waiting.openPublic)
        XCTAssertEqual(controller.strictFailureCount(forInstanceURL: url), 0)
        harness.transport.report(.answeredWithoutLink, for: target)
        XCTAssertEqual(controller.unlinkedRendezvousCount(forInstanceURL: url), 1)
        controller.setDirectOnly(false, forInstanceURL: url)
        try await eventually { harness.currentRoutes.first?.allowFailover == true }
        XCTAssertFalse(waiting.isCurrent())
        XCTAssertNotNil(try XCTUnwrap(controller.plan(for: authority)).openPublic)
    }

    /// The link arrives a second or two after the page opened, while it may
    /// still be loading through the tunnel. The cut-over waits until that
    /// tunnel carries nothing, closes it, and tells the page as a closure:
    /// the page opens its connections again on the link. Nothing is reloaded.
    @MainActor
    func testTheStrictCutoverWaitsForABusyTunnelThenClosesItAndTellsThePage() async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10,
                                                           cutoverQuietSeconds: 10), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: baseline)
        let page = LoopbackClient(port: port)
        defer { page.close() }
        let tunnel = try await establishPublic(page, harness: harness)
        XCTAssertEqual(harness.status("instance-1").closure, 0)

        harness.transport.currentPath = .ipv4
        harness.transport.report(.usable(generation: "g1"), for: target)
        // Still loading: bytes cross the tunnel for most of a second.
        for _ in 0..<4 {
            try await page.send("x")
            try await Task.sleep(for: .milliseconds(200))
        }
        try await page.send("x")
        let lastByte = ContinuousClock.now
        XCTAssertFalse(tunnel.isCancelled, "a tunnel that carries the page's load is not cut")
        XCTAssertFalse(controller.isDirectOnlyLinked(forInstanceURL: url))
        XCTAssertEqual(harness.status("instance-1").closure, 0)

        try await eventually { tunnel.isCancelled }
        // Closed once it had carried nothing for a second, not at the bound.
        let waited = lastByte.duration(to: .now)
        XCTAssertGreaterThanOrEqual(waited, .milliseconds(900))
        XCTAssertLessThan(waited, .seconds(8))
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        XCTAssertEqual(harness.status("instance-1").closure, 1, "the page hears of the close and opens its connections again")
        XCTAssertFalse(try XCTUnwrap(harness.currentRoutes.first).allowFailover)
    }

    /// A page whose document is still loading when the cut-over closes its
    /// tunnel cannot make the cut load again: the shell is told to load the
    /// page again, once, and no closure is reported to a document that is
    /// being replaced. What the shell says is asked before the close: a cut
    /// load ends the navigation, so asked afterwards the page looks loaded.
    @MainActor
    func testACutoverThatCutsALoadingPageAsksTheShellToLoadItAgain() async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10,
                                                           cutoverQuietSeconds: 0.5), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: baseline)
        let page = LoopbackClient(port: port)
        defer { page.close() }
        let tunnel = try await establishPublic(page, harness: harness)
        // As in the App: the navigation is under way until its load is cut.
        harness.loadingDocument = { !tunnel.isCancelled }
        harness.transport.currentPath = .ipv4
        harness.transport.report(.usable(generation: "g1"), for: target)
        let busy = Task {
            while !Task.isCancelled {
                try? await page.send("x")
                try? await Task.sleep(for: .milliseconds(100))
            }
        }
        defer { busy.cancel() }
        try await eventually(timeout: .seconds(5)) { tunnel.isCancelled }
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        try await eventually { harness.loadingPageCuts == [runtime] }
        XCTAssertEqual(harness.status("instance-1").closure, 0)
        XCTAssertEqual(controller.loadGate(forInstanceURL: url), .open, "the load the shell makes is not held")
    }

    /// Nothing closed, nothing to load again: a page that is loading while
    /// the link arrives, with no tunnel connection of its own left.
    @MainActor
    func testACutoverThatClosesNothingLeavesALoadingPageAlone() async throws {
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10,
                                                           cutoverQuietSeconds: 0.5), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        harness.loadingDocument = { true }
        harness.transport.currentPath = .ipv4
        harness.transport.report(.usable(generation: "g1"), for: target)
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        XCTAssertEqual(harness.loadingPageCuts, [])
        XCTAssertEqual(harness.status("instance-1").closure, 0)
    }

    /// The page's requests to the control plane's host (avibe.bot: voice)
    /// reach the listener too, because that host is the parent domain of
    /// the instance's. With the instance strict and linked, they are carried
    /// to that host through the public opener, never over the direct path.
    @MainActor
    func testTheControlPlaneHostIsCarriedByThePublicOpenerWhileItsInstanceIsStrictAndLinked() async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(test: self)
        let controller = harness.controller
        let child = "team.service.example"
        let url = try XCTUnwrap(URL(string: "https://\(child)"))
        try await harness.signIn()
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.select("instance-under-service")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: baseline)
        harness.transport.currentPath = .ipv4
        harness.transport.report(.usable(generation: "g1"), for: target)
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        let strict = try XCTUnwrap(controller.plan(for: try XCTUnwrap(DirectAuthority(host: child))))
        XCTAssertNil(strict.openPublic, "the instance's own traffic has no tunnel candidate")
        XCTAssertNotNil(strict.openDirect)

        let service = try XCTUnwrap(DirectAuthority(host: Harness.controlPlaneHost))
        let plan = try XCTUnwrap(controller.plan(for: service))
        XCTAssertNil(plan.openDirect)
        XCTAssertNotNil(plan.openPublic)
        XCTAssertNil(plan.strictWaitSeconds)
        XCTAssertFalse(plan.sticky)
        XCTAssertNil(plan.connectionSettled, "not one of the instance's connections: in no count")

        // Through the real listener: it reaches the public opener, and
        // nothing is opened on the direct path.
        let publicBefore = harness.publicOrigin.streams.opened.count
        let directBefore = harness.transport.streams.attempts
        let client = LoopbackClient(port: port)
        defer { client.close() }
        let name = Harness.controlPlaneHost
        try await client.send("CONNECT \(name):443 HTTP/1.1\r\nHost: \(name):443\r\n\r\n")
        _ = try await harness.publicOrigin.streams.waitForStream(count: publicBefore + 1)
        let answer = try await client.receive(count: established.utf8.count)
        XCTAssertEqual(String(decoding: answer, as: UTF8.self), established)
        XCTAssertEqual(harness.transport.streams.attempts, directBefore, "never over the direct path")
    }

    /// Being a parent domain is not enough: only the control plane's own
    /// host is carried. And a plan for it is fenced like any other: one
    /// made before the selection ended is not granted after it.
    @MainActor
    func testOnlyTheControlPlaneHostIsCarriedAndItsPlanIsFencedByTheSelection() async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(test: self)
        let controller = harness.controller
        try await harness.signIn()

        // An instance under somebody else's domain: its parent gets no plan,
        // and the listener refuses it.
        try await harness.select("instance-under-other")
        let port = try harness.listenerPort(since: baseline)
        XCTAssertNil(controller.plan(for: try XCTUnwrap(DirectAuthority(host: "other.example"))))
        let refused = LoopbackClient(port: port)
        defer { refused.close() }
        try await refused.send("CONNECT other.example:443 HTTP/1.1\r\nHost: other.example:443\r\n\r\n")
        let answer = String(decoding: try await refused.receiveUntilClosed(), as: UTF8.self)
        XCTAssertTrue(answer.hasPrefix("HTTP/1.1 403"), answer)
        // The control plane's host is not a routed host's parent yet either.
        let service = try XCTUnwrap(DirectAuthority(host: Harness.controlPlaneHost))
        XCTAssertNil(controller.plan(for: service))

        try await harness.select("instance-under-service")
        let plan = try XCTUnwrap(controller.plan(for: service))
        XCTAssertTrue(plan.isCurrent())
        // The selection ends: what was planned under it is no longer current.
        controller.runtimeDidStop()
        XCTAssertFalse(plan.isCurrent())
        // A sibling of the instance and an unrelated host never get a plan.
        XCTAssertNil(controller.plan(for: try XCTUnwrap(DirectAuthority(host: "else.service.example"))))
        XCTAssertNil(controller.plan(for: try XCTUnwrap(DirectAuthority(host: "example.org"))))
    }

    /// The exception lasts only while some route still lists a host under
    /// the control plane's: with two such hosts, taking one off its route
    /// (`bypassListener`) changes nothing; taking the last one off refuses a
    /// new CONNECT for the parent and makes a plan sampled earlier stale,
    /// though the selection has not changed.
    @MainActor
    func testTheControlPlaneHostIsNotCarriedOnceItsLastRoutedHostLeftTheRoute() async throws {
        let harness = try Harness(test: self)
        let controller = harness.controller
        let first = try XCTUnwrap(URL(string: "https://team.\(Harness.controlPlaneHost)"))
        let second = try XCTUnwrap(URL(string: "https://lab.\(Harness.controlPlaneHost)"))
        let service = try XCTUnwrap(DirectAuthority(host: Harness.controlPlaneHost))
        try await harness.signIn()
        try await harness.select("instance-under-service")
        try await harness.select("instance-under-service-2")
        let plan = try XCTUnwrap(controller.plan(for: service))
        XCTAssertTrue(plan.isCurrent())

        XCTAssertTrue(controller.bypassListener(forInstanceURL: first))
        XCTAssertTrue(plan.isCurrent())
        XCTAssertNotNil(controller.plan(for: service))

        XCTAssertTrue(controller.bypassListener(forInstanceURL: second))
        XCTAssertTrue(harness.currentRoutes.isEmpty)
        XCTAssertFalse(plan.isCurrent())
        XCTAssertNil(controller.plan(for: service))
    }

    /// The route that counts is the current account store's. After the
    /// account's store is replaced, the old store's route still lists the
    /// host, but no page of this account can send its parent here: a new
    /// CONNECT for it is refused, not only a plan made before.
    @MainActor
    func testTheControlPlaneHostIsNotCarriedForAnotherStoresRoute() async throws {
        let harness = try Harness(test: self)
        let controller = harness.controller
        let service = try XCTUnwrap(DirectAuthority(host: Harness.controlPlaneHost))
        try await harness.signIn()
        try await harness.select("instance-under-service")
        let plan = try XCTUnwrap(controller.plan(for: service))

        await harness.websiteDataStore.rotate()
        XCTAssertFalse(plan.isCurrent())
        XCTAssertNil(controller.plan(for: service))
    }

    /// A tunnel that never goes quiet does not hold the choice up for good.
    @MainActor
    func testTheStrictCutoverClosesATunnelStillBusyAtItsBound() async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10,
                                                           cutoverQuietSeconds: 0.5), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: baseline)
        let page = LoopbackClient(port: port)
        defer { page.close() }
        let tunnel = try await establishPublic(page, harness: harness)
        harness.transport.currentPath = .ipv4
        harness.transport.report(.usable(generation: "g1"), for: target)
        let busy = Task {
            while !Task.isCancelled {
                try? await page.send("x")
                try? await Task.sleep(for: .milliseconds(100))
            }
        }
        defer { busy.cancel() }
        try await eventually(timeout: .seconds(5)) { tunnel.isCancelled }
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        XCTAssertEqual(harness.status("instance-1").closure, 1)
    }

    /// A host the listener gave up every connection of, and carried none
    /// for (both legs failing, as under a VPN whose addresses the public leg
    /// refuses, such as an IPv6 fake prefix), may leave the route: once, for the rest of the process, and
    /// its loads then go by WebKit's own path (no route, an open gate). A
    /// host the listener has carried for keeps its route, unless asked with
    /// `force` (the second 重试).
    /// A native request (the device channel, #4510) takes the route the
    /// page's store has for its host: the listener with the host's
    /// fail-over policy, the ordinary path for a host with no route, and
    /// none at all while a host that needs the listener cannot have it.
    @MainActor
    func testANativeRequestTakesThePagesRouteForItsHost() async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        let unrouted = try XCTUnwrap(URL(string: "https://unrouted.example"))
        try await harness.signIn()
        try await harness.select("instance-1")
        let port = try harness.listenerPort(since: baseline)
        let route = try XCTUnwrap(harness.currentRoutes.first)
        XCTAssertEqual(
            controller.nativeRoute(forInstanceURL: url),
            .listener(port: port.rawValue, allowsFailover: route.allowFailover)
        )
        XCTAssertEqual(controller.nativeRoute(forInstanceURL: unrouted), .normal)
        controller.setDirectOnly(true, forInstanceURL: unrouted)
        XCTAssertEqual(controller.nativeRoute(forInstanceURL: unrouted), .unavailable)
    }

    @MainActor
    func testAHostTheListenerCannotCarryLeavesTheRouteOnce() async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        try await harness.select("instance-1")
        let port = try harness.listenerPort(since: baseline)
        XCTAssertEqual(harness.currentRoutes.first?.matchDomains, [one])
        XCTAssertFalse(controller.listenerCannotCarry(forInstanceURL: url))

        harness.publicOrigin.streams.setMode(.fail)
        harness.transport.streams.setMode(.fail)
        let refused = LoopbackClient(port: port)
        defer { refused.close() }
        try await refused.send("CONNECT \(one):443 HTTP/1.1\r\nHost: \(one):443\r\n\r\n")
        let answer = try await refused.receiveUntilClosed()
        XCTAssertTrue(String(decoding: answer, as: UTF8.self).hasPrefix("HTTP/1.1 50"))
        try await eventually { controller.listenerCannotCarry(forInstanceURL: url) }

        XCTAssertTrue(controller.bypassListener(forInstanceURL: url))
        XCTAssertTrue(harness.currentRoutes.isEmpty)
        XCTAssertEqual(controller.loadGate(forInstanceURL: url), .open)
        XCTAssertFalse(controller.listenerCannotCarry(forInstanceURL: url))
        // Once: nothing is left to take off, and the host gets no route
        // again in this process.
        XCTAssertFalse(controller.bypassListener(forInstanceURL: url))
        XCTAssertFalse(controller.bypassListener(forInstanceURL: url, force: true))
        XCTAssertTrue(harness.currentRoutes.isEmpty)
    }

    @MainActor
    func testAHostTheListenerCarriedForKeepsItsRouteUnlessForced() async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        try await harness.select("instance-1")
        let port = try harness.listenerPort(since: baseline)
        let carried = LoopbackClient(port: port)
        defer { carried.close() }
        _ = try await establishPublic(carried, harness: harness)

        harness.publicOrigin.streams.setMode(.fail)
        harness.transport.streams.setMode(.fail)
        let refused = LoopbackClient(port: port)
        defer { refused.close() }
        try await refused.send("CONNECT \(one):443 HTTP/1.1\r\nHost: \(one):443\r\n\r\n")
        _ = try await refused.receiveUntilClosed()
        let clock = ContinuousClock()
        let settled = clock.now.advanced(by: .milliseconds(500))
        while clock.now < settled {
            try await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertFalse(controller.listenerCannotCarry(forInstanceURL: url))
        XCTAssertFalse(controller.bypassListener(forInstanceURL: url))
        XCTAssertEqual(harness.currentRoutes.first?.matchDomains, [one])
        XCTAssertTrue(controller.bypassListener(forInstanceURL: url, force: true))
        XCTAssertTrue(harness.currentRoutes.isEmpty)
    }

    /// 「仅直连和中继」 is never taken off the route: it goes back to
    /// automatic first (the App's own rule).
    @MainActor
    func testAStrictHostIsNotBypassed() async throws {
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.select("instance-1")
        XCTAssertFalse(controller.bypassListener(forInstanceURL: url, force: true))
        XCTAssertEqual(harness.currentRoutes.first?.matchDomains, [one])
    }

    @MainActor
    func testCONNECTWaitsThroughHostDrainWithoutAnAnswerOrPublicDial() async throws {
        try await checkHeldCONNECT(strictAtFirstLoad: false)
    }

    @MainActor
    func testExpiredHeldCONNECTOnNoFailoverRouteCanStillFinishCutover() async throws {
        try await checkHeldCONNECT(strictAtFirstLoad: true)
    }

    @MainActor
    private func checkHeldCONNECT(strictAtFirstLoad: Bool) async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10,
                                                           strictOpenSeconds: 1), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        if strictAtFirstLoad { controller.setDirectOnly(true, forInstanceURL: url) }
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: baseline)
        let head = "CONNECT \(one):443 HTTP/1.1\r\nHost: \(one):443\r\n\r\n"
        let old = LoopbackClient(port: port)
        defer { old.close() }
        let oldStream = try await establishPublic(old, harness: harness)
        oldStream.holdCancellation()
        defer { oldStream.releaseCancellation() }
        harness.transport.currentPath = .relay
        harness.transport.report(.usable(generation: "g1"), for: target)
        controller.setDirectOnly(true, forInstanceURL: url)
        try await eventually { oldStream.isCancelled }
        XCTAssertEqual(controller.loadGate(forInstanceURL: url), .held)
        let waiting = LoopbackClient(port: port)
        defer { waiting.close() }
        let started = ContinuousClock.now
        try await waiting.send(head)
        let bytes = try await waiting.receiveUntilClosed()
        XCTAssertTrue(bytes.isEmpty)
        XCTAssertGreaterThanOrEqual(started.duration(to: .now), .milliseconds(700))
        XCTAssertEqual(harness.publicOrigin.streams.attempts, 1)
        XCTAssertEqual(harness.transport.streams.attempts, 0)
        XCTAssertEqual(controller.directOnlyNeedsRelaunch(forInstanceURL: url), !strictAtFirstLoad)
        if !strictAtFirstLoad {
            oldStream.releaseCancellation()
            try await eventually { harness.currentRoutes.first?.allowFailover == false }
            XCTAssertTrue(controller.directOnlyNeedsRelaunch(forInstanceURL: url))
            XCTAssertFalse(controller.isDirectOnlyLinked(forInstanceURL: url))
            return
        }
        let next = LoopbackClient(port: port)
        defer { next.close() }
        try await next.send(head)
        oldStream.releaseCancellation()
        let stream = try await harness.transport.streams.waitForStream(count: 1)
        stream.instanceSends(Data(established.utf8))
        let response = try await next.receive(count: established.utf8.count)
        XCTAssertEqual(response, Data(established.utf8))
        XCTAssertEqual(harness.publicOrigin.streams.attempts, 1)
    }

    @MainActor
    func testCutoverRetiresTheRaceButAnswersTheOriginalCONNECT() async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        try await harness.signIn()
        try await harness.select("instance-1")
        let port = try harness.listenerPort(since: baseline)
        let old = LoopbackClient(port: port)
        defer { old.close() }
        let oldStream = try await establishPublic(old, harness: harness)
        oldStream.holdCancellation() // Keep the drain open while the race is retired.
        defer { oldStream.releaseCancellation() }
        let target = try XCTUnwrap(harness.transport.selections.last)
        harness.transport.currentPath = .relay
        harness.transport.report(.usable(generation: "g1"), for: target)
        harness.publicOrigin.streams.setMode(.hang)
        let racing = LoopbackClient(port: port)
        defer { racing.close() }
        // Send exactly one CONNECT; its first direct candidate never answers.
        try await racing.send("CONNECT \(one):443 HTTP/1.1\r\nHost: \(one):443\r\n\r\n")
        let first = try await harness.transport.streams.waitForStream(count: 1)
        XCTAssertEqual(harness.currentRoutes.first?.allowFailover, true)
        controller.setDirectOnly(true, forInstanceURL: url)
        try await eventually { first.isCancelled && oldStream.isCancelled }
        XCTAssertEqual(controller.loadGate(forInstanceURL: url), .held)
        XCTAssertFalse(controller.isDirectOnlyLinked(forInstanceURL: url))
        let publicAttempts = harness.publicOrigin.streams.attempts
        oldStream.releaseCancellation()
        let replacement = try await harness.transport.streams.waitForStream(count: 2)
        replacement.instanceSends(Data(established.utf8))
        let response = try await racing.receive(count: established.utf8.count)
        XCTAssertEqual(response, Data(established.utf8))
        try await racing.send("through-original-client")
        try await eventually { String(decoding: replacement.written, as: UTF8.self).hasSuffix("through-original-client") }
        XCTAssertEqual(harness.publicOrigin.streams.attempts, publicAttempts)
        XCTAssertEqual(harness.currentRoutes.first?.allowFailover, false)
        XCTAssertTrue(controller.isDirectOnlyLinked(forInstanceURL: url))
        XCTAssertFalse(controller.directOnlyNeedsRelaunch(forInstanceURL: url))
    }

    @MainActor
    func testStrictSlowFirstBindPublishesWithoutUserAction() async throws {
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 0, rebindSeconds: 10,
                                                           strictOpenSeconds: 0, retrySeconds: [0.1]), test: self)
        try await harness.signIn()
        _ = try harness.coordinator.selectInstance(id: "instance-1")
        let pending = try XCTUnwrap(harness.lastOpened)
        harness.controller.setDirectOnly(true, forInstanceURL: pending.instance.url)
        await harness.controller.prepareRoute(for: pending) { harness.coordinator.isCurrentRuntime(pending) }
        XCTAssertEqual(harness.controller.loadGate(for: pending), .held)
        try await eventually { harness.controller.loadGate(for: pending) == .open }
        XCTAssertTrue(harness.controller.routeOwner.routes(one, store: harness.websiteDataStore.identifier))
        XCTAssertFalse(try XCTUnwrap(harness.currentRoutes.first).allowFailover)
        XCTAssertTrue(harness.transport.selections.isEmpty)
    }

    @MainActor
    func testStrictLossClosesTheWaitingCONNECTWithoutBytesOrAPublicDial() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 10,
                                                           strictOpenSeconds: 1), test: self)
        let controller = harness.controller
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        let bootstrap = LoopbackClient(port: port)
        defer { bootstrap.close() }
        let tunnel = try await establishPublic(bootstrap, harness: harness)
        harness.transport.currentPath = .relay
        harness.transport.report(.usable(generation: "g1"), for: target)
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        XCTAssertTrue(tunnel.isCancelled)
        let linked = LoopbackClient(port: port)
        defer { linked.close() }
        _ = try await establishDirect(linked, harness: harness)
        harness.transport.report(.lost(.idle), for: target)
        let waiting = LoopbackClient(port: port)
        defer { waiting.close() }
        let start = ContinuousClock.now
        try await waiting.send("CONNECT \(one):443 HTTP/1.1\r\nHost: \(one):443\r\n\r\n")
        let bytes = try await waiting.receiveUntilClosed()
        XCTAssertTrue(bytes.isEmpty)
        let elapsed = start.duration(to: .now)
        XCTAssertGreaterThanOrEqual(elapsed, .milliseconds(700)) // A refusal or an immediate silent close is wrong.
        XCTAssertLessThan(elapsed, .seconds(10)) // Not the client's 30 s watchdog.
        try await eventually { controller.strictFailureCount(forInstanceURL: url) == 1 }
        // A fresh WebKit reconnect after the failure notification is not a
        // deliberate bootstrap. It still gets no public candidate or HTTP answer.
        let again = LoopbackClient(port: port)
        defer { again.close() }
        harness.transport.report(.lost(.idle), for: target)
        try await again.send("CONNECT \(one):443 HTTP/1.1\r\nHost: \(one):443\r\n\r\n")
        let nextBytes = try await again.receiveUntilClosed()
        XCTAssertTrue(nextBytes.isEmpty)
        XCTAssertEqual(controller.strictFailureCount(forInstanceURL: url), 1)
        XCTAssertEqual(harness.publicOrigin.streams.attempts, 1, "Only the deliberate bootstrap dialled public")
    }

    @MainActor
    func testStrictFirstRouteIgnoresTheAutomaticWaitAndRemainsRetryableOnFailure() async throws {
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        let slow = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 0, rebindSeconds: 10), test: self)
        try await slow.signIn()
        slow.controller.setDirectOnly(true, forInstanceURL: url)
        try await slow.select("instance-1")
        XCTAssertTrue(slow.controller.routeOwner.routes(one, store: slow.websiteDataStore.identifier))
        XCTAssertEqual(slow.controller.loadGate(forInstanceURL: url), .open)

        // A genuinely failed initial bind holds this host but leaves it eligible for Retry.
        let failed = try Harness(timing: DirectPathTiming(listenerWaitSeconds: 0, rebindSeconds: 10,
                                                          foregroundSeconds: 0), test: self)
        try await failed.signIn()
        failed.controller.setDirectOnly(true, forInstanceURL: url)
        // Mirror AppModel.settleOpen: select and prepare, but do NOT call
        // runtimeDidOpen while the first-load gate is held.
        _ = try failed.coordinator.selectInstance(id: "instance-1")
        let pending = try XCTUnwrap(failed.lastOpened)
        await failed.controller.prepareRoute(for: pending) { failed.coordinator.isCurrentRuntime(pending) }
        XCTAssertTrue(failed.transport.selections.isEmpty)
        XCTAssertFalse(failed.controller.routeOwner.isExcluded(one, store: failed.websiteDataStore.identifier))
        XCTAssertEqual(failed.controller.loadGate(forInstanceURL: url), .held)
        XCTAssertNotNil(failed.controller.listenerRecovery)
        // Identical failures in one foreground stay deliberately share a diagnostic
        // row. Observe the retry completion callback, not the number of rows.
        let before = failed.availabilityChanges
        failed.controller.retryListenerNow()
        try await eventually { failed.availabilityChanges > before }
        XCTAssertEqual(failed.controller.listenerFailures.map(\.step), [.deadline])
        XCTAssertEqual(failed.controller.loadGate(forInstanceURL: url), .held)
        failed.controller.setDirectOnly(false, forInstanceURL: url)
        XCTAssertEqual(failed.controller.loadGate(forInstanceURL: url), .open)
        // Same host and diagnostic ring; this new wait has not failed yet.
        failed.enterBackground()
        failed.controller.setDirectOnly(true, forInstanceURL: url)
        await failed.controller.prepareRoute(for: pending) { failed.coordinator.isCurrentRuntime(pending) }
        failed.enterForeground()
        XCTAssertFalse(failed.controller.listenerFailures.isEmpty)
        XCTAssertNil(try XCTUnwrap(failed.controller.listenerRecovery).lastFailure)
        failed.controller.setDirectOnly(false, forInstanceURL: url)
    }

    @MainActor
    func testForegroundRetryPublishesTheDeferredFirstRouteBeforeRuntimeDidOpen() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        _ = try harness.coordinator.selectInstance(id: "instance-1")
        let pending = try XCTUnwrap(harness.lastOpened)
        let url = pending.instance.url
        harness.controller.setDirectOnly(true, forInstanceURL: url)
        harness.enterBackground()
        await harness.controller.prepareRoute(for: pending) { harness.coordinator.isCurrentRuntime(pending) }
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: url), .held)
        XCTAssertFalse(harness.controller.routeOwner.routes(one, store: harness.websiteDataStore.identifier))
        harness.enterForeground()
        try await eventually { harness.controller.loadGate(forInstanceURL: url) == .open }
        XCTAssertTrue(harness.controller.routeOwner.routes(one, store: harness.websiteDataStore.identifier))
        XCTAssertTrue(harness.transport.selections.isEmpty)
        harness.controller.runtimeDidOpen(pending)
        XCTAssertEqual(harness.transport.selections.count, 1)
    }

    @MainActor
    func testPendingStrictCONNECTRecoversOnRelayWithoutOpeningPublic() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(test: self)
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        let controller = harness.controller
        try await harness.signIn()
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        harness.transport.currentPath = .ipv6
        harness.transport.report(.usable(generation: "g1"), for: target)
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        harness.transport.streams.setMode(.hang)
        let client = LoopbackClient(port: try harness.listenerPort(since: listening))
        defer { client.close() }
        try await client.send("CONNECT \(one):443 HTTP/1.1\r\nHost: \(one):443\r\n\r\n")
        try await eventually { harness.transport.streams.attempts == 1 }
        harness.transport.report(.verifying, for: target)
        XCTAssertFalse(controller.isDirectOnlyLinked(forInstanceURL: url))
        harness.transport.streams.setMode(.open)
        harness.transport.currentPath = .relay
        harness.transport.report(.usable(generation: "g1"), for: target)
        let recovered = try await harness.transport.streams.waitForStream(count: 1)
        recovered.instanceSends(Data(established.utf8))
        let answer = try await client.receive(count: established.utf8.count)
        XCTAssertEqual(answer, Data(established.utf8))
        XCTAssertEqual(harness.publicOrigin.streams.attempts, 0)
        XCTAssertEqual(controller.strictFailureCount(forInstanceURL: url), 0)
    }

    @MainActor
    func testFailedForegroundRebindHoldsOnlyStrictHostAndReturnBootstrapsAgain() async throws {
        let harness = try Harness(timing: .recovering, test: self)
        let controller = harness.controller
        try await harness.signIn()
        try await harness.select("instance-2")
        let automatic = try XCTUnwrap(harness.lastOpened).instance.url
        try await harness.select("instance-1")
        let url = try XCTUnwrap(harness.lastOpened).instance.url
        let authority = try XCTUnwrap(DirectAuthority(instanceURL: url))
        let first = try XCTUnwrap(harness.transport.selections.last)
        controller.setDirectOnly(true, forInstanceURL: url)
        harness.transport.report(.usable(generation: "g1"), for: first)
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        harness.enterBackground()
        try await eventually { controller.listenerState == .closedForBackground }
        XCTAssertFalse(controller.isDirectOnlyLinked(forInstanceURL: url))
        let (_, held) = try await harness.enterForegroundFailingItsBind(
            binding: DirectListenerFailureCause(.waiting, code: ENETDOWN),
            ready: DirectListenerFailureCause(.socket, code: ENETDOWN)
        )
        // Before the controller hears the failure, the foreground fail-over
        // hold still keeps the automatic route fail-over-off, so both hosts
        // stay held until the failure is settled and fail-over is restored.
        XCTAssertEqual(controller.loadGate(forInstanceURL: url), .held)
        XCTAssertEqual(controller.loadGate(forInstanceURL: automatic), .held)
        controller.settleRecordedFault()
        XCTAssertEqual(held.values.count, 1)
        XCTAssertEqual(controller.loadGate(forInstanceURL: url), .held)
        XCTAssertEqual(controller.loadGate(forInstanceURL: automatic), .open)
        try await eventually { controller.listenerState == .ready && harness.transport.selections.last != first }
        let bootstrap = try XCTUnwrap(controller.plan(for: authority))
        XCTAssertNil(bootstrap.openDirect)
        XCTAssertNotNil(bootstrap.openPublic)
        harness.transport.report(.usable(generation: "old"), for: first)
        XCTAssertFalse(controller.isDirectOnlyLinked(forInstanceURL: url))
        harness.transport.report(.usable(generation: "new"), for: try XCTUnwrap(harness.transport.selections.last))
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        XCTAssertEqual(controller.strictFailureCount(forInstanceURL: url), 0)
    }

    @MainActor
    func testOnlyAnActualUnroutedLoadNeedsRelaunch() throws {
        let harness = try Harness(test: self)
        let first = try XCTUnwrap(URL(string: "https://\(one)"))
        let other = try XCTUnwrap(URL(string: "https://\(two)"))
        let controller = harness.controller
        _ = controller.loadGate(forInstanceURL: other)
        controller.noteInstanceLoad(forInstanceURL: first)
        for url in [first, other] { controller.setDirectOnly(true, forInstanceURL: url) }
        XCTAssertTrue(controller.directOnlyNeedsRelaunch(forInstanceURL: first))
        XCTAssertFalse(controller.directOnlyNeedsRelaunch(forInstanceURL: other))
        controller.setDirectOnly(false, forInstanceURL: first)
        XCTAssertFalse(controller.directOnlyNeedsRelaunch(forInstanceURL: first))
    }

    // MARK: The path's kind, stickiness, and the race record

    /// `direct.status()` says whether the selected path's far end is on a
    /// local network, and its round-trip time, only when they belong to the
    /// path it names and only while the path is preferred. The event never
    /// carries them, and a change of them is not a change of the status.
    @MainActor
    func testTheStatusCarriesThePathsClassAndRoundTripOnlyForThePathItNames() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)

        harness.transport.currentPath = .ipv6
        harness.transport.selectedPath = DirectSelectedPath(kind: .ipv6, local: true, rttMs: 4)
        harness.transport.report(.usable(generation: "g1"), for: target)
        let local = harness.status("instance-1")
        XCTAssertEqual(local.path, .ipv6)
        XCTAssertEqual(local.jsonObject["path_scope"] as? String, "local")
        XCTAssertEqual(local.jsonObject["rtt_ms"] as? Int, 4)
        XCTAssertNil(local.eventObject["path_scope"])
        XCTAssertNil(local.eventObject["rtt_ms"])

        // Another reading of the same path is not a change of the status.
        harness.transport.selectedPath = DirectSelectedPath(kind: .ipv6, local: false, rttMs: nil)
        let global = harness.status("instance-1")
        XCTAssertEqual(global, local)
        XCTAssertEqual(global.jsonObject["path_scope"] as? String, "global")
        XCTAssertNil(global.jsonObject["rtt_ms"], "not measured: not shown")

        // A reading of another kind of path than the one named: neither.
        harness.transport.selectedPath = DirectSelectedPath(kind: .ipv4, local: true, rttMs: 9)
        XCTAssertNil(harness.status("instance-1").jsonObject["path_scope"])
        XCTAssertNil(harness.status("instance-1").jsonObject["rtt_ms"])

        // The relay has a round trip and no class.
        harness.transport.currentPath = .relay
        harness.transport.selectedPath = DirectSelectedPath(kind: .relay, local: nil, rttMs: 120)
        harness.transport.report(.pathChanged(.relay), for: target)
        let relay = harness.status("instance-1")
        XCTAssertEqual(relay.path, .relay)
        XCTAssertNil(relay.jsonObject["path_scope"])
        XCTAssertEqual(relay.jsonObject["rtt_ms"] as? Int, 120)

        // Another host is never told this host's path.
        XCTAssertNil(harness.status("instance-2").jsonObject["rtt_ms"])

        // Lost: no path, so neither.
        harness.transport.report(.lost(.idle), for: target)
        XCTAssertNil(harness.status("instance-1").jsonObject["path_scope"])
        XCTAssertNil(harness.status("instance-1").jsonObject["rtt_ms"])
    }

    /// `direct.status()` carries how often the transport checked its path
    /// again, and why: counts only, for the selected host only, never in
    /// the event, and no change of the status.
    @MainActor
    func testTheStatusCarriesTheTransportsCountsForTheSelectedHostOnly() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        harness.transport.report(.usable(generation: "g1"), for: target)

        // Nothing counted: nothing said.
        let quiet = harness.status("instance-1")
        XCTAssertNil(quiet.jsonObject["counts"])

        harness.transport.counts = DirectPathCounts(
            verifications: 2,
            probesAfterPathUpdate: 2,
            probesAfterCandidateFailure: 1,
            probesAfterRenewal: 0,
            dials: 3,
            pathUpdates: 2,
            pathUpdatesIgnored: 41
        )
        let counted = harness.status("instance-1")
        XCTAssertEqual(counted, quiet, "counts are no change of the status")
        XCTAssertNil(counted.eventObject["counts"])
        let counts = try XCTUnwrap(counted.jsonObject["counts"] as? [String: Any])
        XCTAssertEqual(counts["verifications"] as? Int, 2)
        XCTAssertEqual(counts["dials"] as? Int, 3)
        XCTAssertEqual(counts["path_updates"] as? Int, 2)
        XCTAssertEqual(counts["path_updates_ignored"] as? Int, 41)
        XCTAssertEqual(
            counts["probes"] as? [String: Int],
            ["path_update": 2, "candidate_failed": 1, "renewal": 0]
        )
        // Numbers and nothing else.
        XCTAssertEqual(
            Set(counts.keys),
            ["verifications", "probes", "dials", "path_updates", "path_updates_ignored"]
        )

        // Another host is told nothing of this host's path.
        XCTAssertNil(harness.status("instance-2").jsonObject["counts"])
    }

    @MainActor
    func testThePathKindIsPublishedAndADirectAddressMakesPlansStickyUntilAMiss() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let authority = try XCTUnwrap(DirectAuthority(host: one))

        // Usable through the relay: the page is told so, and plans hedge.
        harness.transport.currentPath = .relay
        harness.transport.report(.usable(generation: "g1"), for: target)
        var status = harness.status("instance-1")
        XCTAssertEqual(status.preferred, .direct)
        XCTAssertEqual(status.path, .relay)
        XCTAssertEqual(status.sequence, 1)
        XCTAssertEqual(status.eventObject["path"] as? String, "relay")
        // Without a reading of the path's class and round trip, the status
        // has neither.
        XCTAssertNil(status.jsonObject["path_scope"])
        XCTAssertNil(status.jsonObject["rtt_ms"])
        var plan = try XCTUnwrap(harness.controller.plan(for: authority))
        XCTAssertFalse(plan.sticky)
        XCTAssertEqual(plan.path, .relay)

        // The connection reaches a direct address: a new sequence, nothing
        // closed, and plans are sticky. The same path again is no change.
        harness.transport.report(.pathChanged(.ipv4), for: target)
        harness.transport.report(.pathChanged(.ipv4), for: target)
        // A CONNECT planned before the change is still current across it: it
        // is answered by whichever candidate is ready, never dropped.
        let stillCurrent = await plan.isCurrent()
        XCTAssertTrue(stillCurrent)
        status = harness.status("instance-1")
        XCTAssertEqual(status.preferred, .direct)
        XCTAssertEqual(status.path, .ipv4)
        XCTAssertEqual(status.sequence, 2)
        XCTAssertEqual(status.closure, 0)
        plan = try XCTUnwrap(harness.controller.plan(for: authority))
        XCTAssertTrue(plan.sticky)
        XCTAssertEqual(plan.path, .ipv4)

        // A sticky attempt got no answer within its bound: stickiness is
        // dropped at once, and the transport is NOT told, so nothing probes
        // the path or closes what it still carries.
        plan.stickyMissed?()
        try await eventually {
            try XCTUnwrap(harness.controller.plan(for: authority)).sticky == false
        }
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(harness.transport.failedTags.count, 0)
        // A CONNECT planned after the miss wins a hedged race on the direct
        // path: sticky again.
        let second = try XCTUnwrap(harness.controller.plan(for: authority))
        second.recordRace?(DirectRaceRecord(
            direct: .ready(40), publicOrigin: .none, winner: .direct, path: .ipv4, sticky: false
        ))
        try await eventually { harness.status("instance-1").races.count == 1 }
        XCTAssertTrue(try XCTUnwrap(harness.controller.plan(for: authority)).sticky)
        // Only now does the first CONNECT's race end (its public candidate
        // was slow). Its record is kept, and its old miss undoes nothing.
        plan.recordRace?(DirectRaceRecord(
            direct: .timedOut, publicOrigin: .ready(1_520), winner: .publicOrigin, path: .ipv4, sticky: true
        ))
        try await eventually { harness.status("instance-1").races.count == 2 }
        XCTAssertTrue(try XCTUnwrap(harness.controller.plan(for: authority)).sticky)

        // A real failure of a direct candidate (refused, stream or open
        // error): dropped at once too, and this one tells the transport.
        let third = try XCTUnwrap(harness.controller.plan(for: authority))
        third.directFailed()
        try await eventually { harness.transport.failedTags.count == 1 }
        XCTAssertFalse(try XCTUnwrap(harness.controller.plan(for: authority)).sticky)
        // A win of a plan made before that failure restores nothing; one
        // made after it does.
        third.recordRace?(DirectRaceRecord(
            direct: .ready(45), publicOrigin: .none, winner: .direct, path: .ipv4, sticky: true
        ))
        try await eventually { harness.status("instance-1").races.count == 3 }
        XCTAssertFalse(try XCTUnwrap(harness.controller.plan(for: authority)).sticky)
        let fourth = try XCTUnwrap(harness.controller.plan(for: authority))
        fourth.recordRace?(DirectRaceRecord(
            direct: .ready(38), publicOrigin: .none, winner: .direct, path: .ipv4, sticky: false
        ))
        try await eventually { harness.status("instance-1").races.count == 4 }
        XCTAssertTrue(try XCTUnwrap(harness.controller.plan(for: authority)).sticky)
        let connections = harness.status("instance-1").jsonObject["connections"] as? [[String: Any]]
        XCTAssertEqual(connections?.last?["direct"] as? Int, 38)
        XCTAssertEqual(connections?.last?["public"] as? String, "none")
        XCTAssertEqual(connections?[1]["direct"] as? String, "timeout")
        XCTAssertEqual(connections?[1]["winner"] as? String, "public")
        // Another host's page learns nothing of it.
        XCTAssertNil(harness.status("instance-2").path)
        XCTAssertEqual(harness.status("instance-2").races, [])

        // Only the last few races are kept.
        for _ in 0..<8 {
            plan.recordRace?(DirectRaceRecord(
                direct: .ready(40), publicOrigin: .none, winner: .direct, path: .ipv4, sticky: true
            ))
        }
        try await eventually {
            harness.status("instance-1").races.count == DirectPathController.raceLimit
        }

        // Back through the relay: told, and no longer sticky.
        harness.transport.report(.pathChanged(.relay), for: target)
        XCTAssertEqual(harness.status("instance-1").path, .relay)
        XCTAssertEqual(harness.status("instance-1").sequence, 3)
        XCTAssertFalse(try XCTUnwrap(harness.controller.plan(for: authority)).sticky)

        // Lost: no path is claimed, and the next selection starts clean.
        harness.transport.report(.pathChanged(.ipv6), for: target)
        harness.transport.report(.lost(.idle), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        XCTAssertNil(harness.status("instance-1").path)
        XCTAssertNil(harness.status("instance-1").eventObject["path"])
        let after = try XCTUnwrap(harness.controller.plan(for: authority))
        XCTAssertNil(after.openDirect)
        XCTAssertFalse(after.sticky)
        harness.controller.runtimeDidStop()
        XCTAssertEqual(harness.status("instance-1").races, [])
    }

    // MARK: Closing relays

    @MainActor
    func testEachEventClosesOnlyWhatItsRowSaysAndCountsOneClosurePerHost() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)

        // Before the path is usable, a connection goes to the public origin.
        let viaPublic = LoopbackClient(port: port)
        let publicStream = try await establishPublic(viaPublic, harness: harness)

        harness.transport.report(.usable(generation: "g1"), for: target)
        let a = LoopbackClient(port: port)
        let aStream = try await establishDirect(a, harness: harness)
        let b = LoopbackClient(port: port)
        let bStream = try await establishDirect(b, harness: harness)
        XCTAssertEqual(
            harness.transport.openedTags.values.map(\.rendezvousGeneration),
            ["g1", "g1"]
        )

        // Verifying closes nothing.
        harness.transport.report(.verifying, for: target)
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertFalse(aStream.isCancelled || bStream.isCancelled || publicStream.isCancelled)
        XCTAssertEqual(harness.status("instance-1").closure, 0)

        // Lost closes the direct relays only, and counts once for the host.
        harness.transport.currentPath = .ipv4
        harness.transport.report(.usable(generation: "g1"), for: target)
        harness.transport.report(.lost(.idle), for: target)
        try await eventually { aStream.isCancelled && bStream.isCancelled }
        try await eventually { harness.status("instance-1").closure == 1 }
        XCTAssertFalse(publicStream.isCancelled)
        // What was cut is recorded once for diagnosis: how many relays, how
        // long each had carried nothing, and the path they ran on.
        try await eventually { harness.status("instance-1").losses.count == 1 }
        let loss = try XCTUnwrap(harness.status("instance-1").losses.first)
        XCTAssertEqual(loss.cause, .lost)
        XCTAssertEqual(loss.relays, 2)
        XCTAssertEqual(loss.quietMs.count, 2)
        XCTAssertEqual(loss.quietMs, loss.quietMs.sorted())
        XCTAssertEqual(loss.path, .ipv4)
        let reported = harness.status("instance-1").jsonObject["losses"] as? [[String: Any]]
        XCTAssertEqual(reported?.first?["relays"] as? Int, 2)
        XCTAssertEqual(reported?.first?["cause"] as? String, "lost")
        XCTAssertEqual(reported?.first?["path"] as? String, "ipv4")
        XCTAssertEqual(harness.status("instance-2").losses, [])
        harness.transport.currentPath = nil

        // A new rendezvous generation closes the relays of the old one. The
        // path died early, so its next link waits half a minute first.
        harness.transport.report(.usable(generation: "g1"), for: target)
        try await eventually { harness.probationTime.sleeping == 2 }
        harness.probationTime.advance(30_000)
        try await eventually { harness.status("instance-1").preferred == .direct }
        let c = LoopbackClient(port: port)
        let cStream = try await establishDirect(c, harness: harness)
        harness.transport.report(.usable(generation: "g2"), for: target)
        try await eventually { cStream.isCancelled }
        try await eventually { harness.status("instance-1").closure == 2 }
        // Recorded with its own cause: not the sign of a cut request.
        try await eventually { harness.status("instance-1").losses.count == 2 }
        XCTAssertEqual(harness.status("instance-1").losses.last?.cause, .generationReplaced)
        XCTAssertEqual(harness.status("instance-1").losses.last?.relays, 1)
        // The same connections and closes in the account of path use: each
        // connection once, when the listener granted it, and each close
        // under the path and the cause read when it was decided.
        let scope = DirectPathUse.Scope(store: harness.websiteDataStore.identifier, host: one)
        harness.pathUseClock.now += 60
        let use = harness.pathUse.pending(for: scope)
        XCTAssertEqual(use.map(\.path), [DirectPathUse.Path.none, .punched])
        let counted = try use.map {
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data($0.json.utf8)) as? [String: Any])
        }
        // One before the path was usable, three on it while its kind was
        // not known, and the close for the replaced generation.
        XCTAssertEqual(counted[0]["tunnel"] as? Int, 1)
        XCTAssertEqual(counted[0]["no_direct"] as? Int, 1)
        XCTAssertEqual(counted[0]["direct"] as? Int, 3)
        XCTAssertEqual(counted[0]["direct_won"] as? Int, 3)
        XCTAssertEqual(counted[0]["retired"] as? Int, 1)
        XCTAssertEqual(counted[0]["retired_rule"] as? String, "superseded")
        // The loss on an address whose class was never read.
        XCTAssertEqual(counted[1]["retired"] as? Int, 1)
        XCTAssertEqual(counted[1]["retired_rule"] as? String, "idle")
        XCTAssertEqual(counted[1]["direct"] as? Int, 0)
        // The replaced generation is never accepted again.
        let before = harness.preferences
        harness.transport.report(.verifying, for: target)
        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.preferences, before + [.tunnel])
        harness.transport.report(.usable(generation: "g2"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)

        // The runtime going away closes direct relays; that is no closure,
        // and no loss is recorded for it.
        let d = LoopbackClient(port: port)
        let dStream = try await establishDirect(d, harness: harness)
        harness.controller.runtimeDidStop()
        try await eventually { dStream.isCancelled }
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertEqual(harness.status("instance-1").closure, 2)
        XCTAssertEqual(harness.status("instance-1").losses, [])
        XCTAssertFalse(publicStream.isCancelled)

        // An account transition closes everything; no closure either.
        await harness.websiteDataStore.rotate()
        try await eventually { publicStream.isCancelled }
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertEqual(harness.status("instance-1").closure, 2)

        for client in [viaPublic, a, b, c, d] {
            client.close()
        }
    }

    // MARK: Background

    @MainActor
    func testTheBackgroundClosesDirectRelaysAndTheClosureAndStatusWaitForTheReturn() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: target)
        let client = LoopbackClient(port: port)
        let stream = try await establishDirect(client, harness: harness)

        harness.enterBackground()
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        try await eventually { stream.isCancelled }
        try await eventually { await !LoopbackClient.canConnect(to: port) }
        // Counted, but not published while in the background.
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertEqual(harness.status("instance-1").closure, 0)

        harness.enterForeground()
        // A status request on the return is held until the listener is
        // ready again (and then, on a warm automatic return, up to the
        // remaining 1 s hold deadline if direct is not yet ready), or until
        // the re-bind has failed.
        let replies = harness.requestStatus("instance-1")
        XCTAssertEqual(replies.values, [])
        try await eventually {
            harness.controller.listenerState == .ready || !replies.values.isEmpty
        }
        try await harness.settleWarmReturnHeldStatusIfWaiting(replies)
        try await eventually { replies.values.count == 1 }

        // Whether the same port can be re-bound at the first attempt with
        // its old connections' remains is not established. Either way the
        // App never pretends: the closure is published once a reconnect
        // can go somewhere, and the status says direct only once the
        // listener serves and the path is usable.
        print("B2 re-bind after background: \(harness.controller.listenerFailures.isEmpty ? "at the first attempt" : "after a failed attempt")")
        XCTAssertEqual(replies.values.first??.preferred, .tunnel)
        try await assertTheReturnPublishedOneClosure(heldAnswers: replies.values, harness: harness)
        XCTAssertNil(harness.controller.listenerRecovery)
        // The return selects again, under a new selection.
        let reselected = try XCTUnwrap(harness.transport.selections.last)
        XCTAssertGreaterThan(reselected.selection, target.selection)
        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        harness.transport.report(.usable(generation: "g1"), for: reselected)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        // What the background closed is still on record after the
        // return, with its own cause: it is not a lost path.
        try await eventually { harness.status("instance-1").losses.count == 1 }
        XCTAssertEqual(harness.status("instance-1").losses.first?.cause, .background)
        XCTAssertEqual(harness.status("instance-1").losses.first?.relays, 1)
        client.close()
    }

    // MARK: Failure and recovery

    /// The port is someone else's when the App returns: nothing is
    /// authorized or selected and the routed host's loads are refused, for
    /// as long as the stranger holds it; the same port is tried again and
    /// again, the failure is on record once, and when the stranger lets go
    /// the listener serves the same route again and direct comes back. No
    /// failure is the end.
    @MainActor
    func testAPortSomeoneElseHoldsOnTheReturnIsBoundAgainUntilItIsOursAndThenServes() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(timing: .recovering, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: target)
        let selections = harness.transport.selections.count
        XCTAssertNil(harness.controller.listenerRecovery)
        // A page's connection on the direct path: the background closes
        // it, which the page is to hear of as one closure.
        let relayed = LoopbackClient(port: port)
        let stream = try await establishDirect(relayed, harness: harness)

        harness.enterBackground()
        XCTAssertNil(harness.controller.listenerRecovery, "Nothing recovers in the background.")
        try await eventually { stream.isCancelled }
        relayed.close()
        try await eventually { await !LoopbackClient.canConnect(to: port) }
        let squatter = try ControlListener(
            family: AF_INET,
            address: "127.0.0.1",
            port: port.rawValue,
            reuseAddress: true
        )
        defer { squatter.close() }
        let announced = harness.availabilityChanges
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        harness.enterForeground()
        // Fail-over stays off while the return's first attempt runs and
        // returns once that attempt fails: one write, and none after it.
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        // The return's first attempt: recovering, with no failure yet, and
        // held like any return.
        let returned = try XCTUnwrap(harness.controller.listenerRecovery)
        XCTAssertNil(returned.lastFailure)
        XCTAssertFalse(returned.portMayBeForeign)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .held)
        XCTAssertEqual(harness.availabilityChanges, announced + 1)
        let replies = harness.requestStatus("instance-1")
        XCTAssertEqual(replies.values, [])

        try await eventually { harness.controller.listenerRecovery?.lastFailure != nil }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        let routeWrites = try ProxyConfigurationWrites.count()
        let failed = try XCTUnwrap(harness.controller.listenerRecovery)
        XCTAssertEqual(failed.since, returned.since)
        XCTAssertEqual(failed.lastFailure?.step, .bind)
        XCTAssertEqual(failed.lastFailure?.code, EADDRINUSE)
        XCTAssertNotNil(failed.lastFailure?.backgroundSeconds)
        XCTAssertTrue(failed.portMayBeForeign)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .fault)
        XCTAssertGreaterThan(harness.availabilityChanges, announced + 1)
        // The held answer is given once the first attempt has failed, as
        // the public path; and so is a new one, at once. Neither has the
        // background's closure yet: a page that reconnected for it now
        // would send that connection to whoever holds the port.
        XCTAssertEqual(replies.values.count, 1)
        XCTAssertEqual(replies.values.first??.preferred, .tunnel)
        XCTAssertEqual(replies.values.first??.closure, 0)
        XCTAssertEqual(harness.requestStatus("instance-1").values.first??.preferred, .tunnel)
        XCTAssertEqual(harness.status("instance-1").closure, 0)
        // No new selection, no direct preference, no direct candidate.
        XCTAssertEqual(harness.transport.selections.count, selections)
        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        XCTAssertNil(harness.controller.plan(for: try XCTUnwrap(DirectAuthority(host: one)))?.openDirect)

        // Attempt after attempt, for as long as the stranger is there: the
        // gate refuses throughout (never open, and never the held state a
        // caller may wait out), the recovery is the same one, and the same
        // failure is on record once, where `direct.status()` shows it.
        var seen: Set<String> = []
        let until = ContinuousClock.now.advanced(by: .milliseconds(600))
        while ContinuousClock.now < until {
            seen.insert("\(harness.controller.loadGate(for: runtime))")
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(seen, ["fault"])
        XCTAssertEqual(harness.controller.listenerRecovery?.since, returned.since)
        XCTAssertEqual(harness.controller.listenerFailures.count, 1)
        XCTAssertEqual(harness.status("instance-1").closure, 0, "Still pending while the stranger is there.")
        XCTAssertEqual(harness.status("instance-1").listenerFaults, harness.controller.listenerFailures)
        XCTAssertEqual(
            harness.status("instance-1").jsonObject["listener_faults"] as? [NSDictionary],
            harness.controller.listenerFailures.map { $0.jsonObject as NSDictionary }
        )

        // No route is rewritten to another port. A host opened meanwhile
        // gets none, like one whose listener was not ready in time, and its
        // loads are not held: only a routed host's are.
        try await harness.select("instance-2")
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        let second = try XCTUnwrap(harness.lastOpened)
        XCTAssertEqual(harness.controller.loadGate(for: second), .open)
        XCTAssertTrue(
            harness.controller.routeOwner.isExcluded(two, store: harness.websiteDataStore.identifier)
        )
        XCTAssertEqual(harness.requestStatus("instance-2").values.first??.preferred, .tunnel)
        XCTAssertEqual(harness.status("instance-2").listenerFaults, [])
        try await harness.select("instance-1")
        let reopened = try XCTUnwrap(harness.lastOpened)
        XCTAssertEqual(harness.controller.loadGate(for: reopened), .fault)

        // The stranger lets go: the next attempt finds the port ours, and
        // only now is the closure published and the pages told.
        let told = harness.announcements
        squatter.close()
        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.status("instance-1").closure, 1)
        XCTAssertGreaterThan(harness.announcements, told)
        XCTAssertEqual(harness.controller.loadGate(for: reopened), .open)
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        XCTAssertEqual(try harness.listenerPort(since: listening), port)
        // The record outlives the recovery.
        XCTAssertEqual(harness.controller.listenerFailures.count, 1)
        // Selected again, and direct once the path is usable; a CONNECT is
        // served on the same port.
        let reselected = try XCTUnwrap(harness.transport.selections.last)
        XCTAssertGreaterThan(reselected.selection, target.selection)
        harness.transport.report(.usable(generation: "g1"), for: reselected)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        let client = LoopbackClient(port: port)
        _ = try await establishDirect(client, harness: harness)
        client.close()
    }

    /// 「重试」: an attempt starts at once instead of at the next delay,
    /// unless one is running, and does nothing when nothing is recovering.
    @MainActor
    func testRetryListenerNowStartsAnAttemptAtOnceAndOnlyWhileRecovering() async throws {
        let listening = try listeningSockets()
        // The recovery's own next attempt is ten minutes away.
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                retrySeconds: [600]
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let port = try harness.listenerPort(since: listening)
        // Serving: nothing to retry.
        harness.controller.retryListenerNow()
        XCTAssertEqual(harness.controller.listenerState, .ready)

        harness.enterBackground()
        try await eventually { await !LoopbackClient.canConnect(to: port) }
        let squatter = try ControlListener(
            family: AF_INET,
            address: "127.0.0.1",
            port: port.rawValue,
            reuseAddress: true
        )
        defer { squatter.close() }
        // In the background nothing is bound, asked or not.
        harness.controller.retryListenerNow()
        XCTAssertEqual(harness.controller.listenerState, .closedForBackground)
        harness.enterForeground()
        try await eventually { harness.controller.listenerState == .failed }

        // The stranger is still there: the attempt starts at once, fails
        // like the first, and is announced once.
        let announced = harness.availabilityChanges
        harness.controller.retryListenerNow()
        XCTAssertEqual(harness.controller.listenerState, .rebinding)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .fault)
        // One running: asking again starts no second one.
        harness.controller.retryListenerNow()
        try await eventually { harness.controller.listenerState == .failed }
        XCTAssertEqual(harness.availabilityChanges, announced + 1)
        XCTAssertEqual(harness.controller.listenerFailures.count, 1)

        // Nothing is tried by itself within the delay, also once the port
        // is free; the retry finds it ours.
        squatter.close()
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(harness.controller.listenerState, .failed)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .fault)
        harness.controller.retryListenerNow()
        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
    }

    /// The listening socket fails while it serves, in the foreground, as
    /// Network reports it: the port is closed, so the routed host's loads
    /// go on (WebKit fails over by itself), the recovery begins at the
    /// failure, and the same port serves again at the next attempt.
    @MainActor
    func testASocketThatFailsWhileServingIsBoundAgainAndLoadsAreNotHeld() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(timing: .recovering, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        let listener = try harness.listener()
        let lifecycle = await listener.lifecycle
        guard case .serving(let generation) = lifecycle.phase else {
            return XCTFail("Not serving: \(lifecycle.phase)")
        }
        let announced = harness.availabilityChanges
        let before = ContinuousClock.now

        // What Network's failure handler does: recorded first, then told.
        XCTAssertTrue(
            lifecycle.socketFailed(generation, DirectListenerFailureCause(.socket, code: ECONNABORTED))
        )
        // The gate reads the lifecycle: open before the controller hears.
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        // And a status asked now takes the failure in before it answers.
        XCTAssertEqual(harness.requestStatus("instance-1").values.first??.preferred, .tunnel)
        XCTAssertEqual(harness.controller.listenerRecovery?.lastFailure?.step, .socket)
        await listener.socketDidFail()

        let recovery = try XCTUnwrap(harness.controller.listenerRecovery)
        XCTAssertEqual(recovery.lastFailure?.step, .socket)
        XCTAssertEqual(recovery.lastFailure?.code, ECONNABORTED)
        XCTAssertNil(recovery.lastFailure?.backgroundSeconds, "No background came before it.")
        XCTAssertFalse(recovery.portMayBeForeign)
        XCTAssertGreaterThanOrEqual(recovery.since, before)
        XCTAssertEqual(recovery.since, recovery.lastFailure?.at)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        XCTAssertGreaterThan(harness.availabilityChanges, announced)
        // Nothing is authorized meanwhile.
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        XCTAssertNil(harness.controller.plan(for: try XCTUnwrap(DirectAuthority(host: one)))?.openDirect)

        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        XCTAssertEqual(try harness.listenerPort(since: listening), port)
        XCTAssertEqual(harness.controller.listenerFailures.map(\.step), [.socket])
        // A failure in the foreground ends no selection (that would close
        // the transport's streams, and a failure closes no relay): the
        // path it reported usable is preferred again as soon as the
        // listener serves.
        XCTAssertEqual(harness.transport.selections.last, target)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        let client = LoopbackClient(port: port)
        _ = try await establishDirect(client, harness: harness)
        client.close()
    }

    /// No network when the App returns: the system leaves the bind waiting,
    /// which is a failed attempt like any other. The port is closed, not
    /// someone else's, so loads go on (WebKit fails over by itself), and
    /// the background's closure is published at once, because a page that
    /// reconnects for it reaches its normal path. The next attempt binds
    /// the port again, and the closure is not published a second time.
    @MainActor
    func testABindTheSystemLeavesWaitingIsAFailedAttemptThatHoldsNothingAndIsTriedAgain() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(timing: .recovering, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: target)
        let relayed = LoopbackClient(port: port)
        let stream = try await establishDirect(relayed, harness: harness)

        harness.enterBackground()
        try await eventually { stream.isCancelled }
        relayed.close()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        XCTAssertEqual(harness.status("instance-1").closure, 0)

        // As Network reports a bind the system leaves waiting; or, if the
        // socket had just become ready, as it reports that socket failing.
        let (cause, held) = try await harness.enterForegroundFailingItsBind(
            binding: DirectListenerFailureCause(.waiting, code: ENETDOWN),
            ready: DirectListenerFailureCause(.socket, code: ENETDOWN)
        )
        // While the failure is unheard, the foreground fail-over hold still
        // keeps the route fail-over-off, so the gate stays held until
        // `finishResume()` hears the failure and restores fail-over.
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .held)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(held.values, [])

        try await eventually { held.values.count == 1 }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        XCTAssertEqual(held.values.first??.preferred, .tunnel)
        XCTAssertEqual(held.values.first??.closure, 1)
        XCTAssertEqual(harness.controller.listenerFailures.map(\.step), [cause.step])
        XCTAssertEqual(harness.controller.listenerFailures.first?.code, ENETDOWN)

        // The network is back: the next attempt binds and serves.
        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        XCTAssertEqual(try harness.listenerPort(since: listening), port)
        XCTAssertEqual(harness.status("instance-1").closure, 1)
        let reselected = try XCTUnwrap(harness.transport.selections.last)
        XCTAssertGreaterThan(reselected.selection, target.selection)
        harness.transport.report(.usable(generation: "g1"), for: reselected)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
    }

    /// The return's check is not answered in time on the port the App has
    /// just bound (a phone just woken): a failed attempt, and not a
    /// stranger. The gate opens, because that attempt's failure closes its
    /// socket and WebKit fails over; the failure is on record as
    /// `ownership`; the background's closure is published; and the next
    /// attempt serves.
    @MainActor
    func testACheckNotAnsweredOnTheReturnLeavesTheGateOpenAndIsRecordedAsOwnership() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(timing: .recovering, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: target)
        let relayed = LoopbackClient(port: port)
        let stream = try await establishDirect(relayed, harness: harness)

        harness.enterBackground()
        try await eventually { stream.isCancelled }
        relayed.close()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        // As the attempt's own completion does when the bound ends with
        // the port bound and the check unanswered.
        let unanswered = DirectListenerFailureCause(.ownership)
        let (cause, held) = try await harness.enterForegroundFailingItsBind(
            binding: nil,
            ready: unanswered
        )
        XCTAssertEqual(cause, unanswered)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .held)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])

        try await eventually { held.values.count == 1 }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        XCTAssertEqual(held.values.first??.preferred, .tunnel)
        XCTAssertEqual(held.values.first??.closure, 1)
        XCTAssertEqual(harness.controller.listenerFailures.map(\.step), [.ownership])
        XCTAssertEqual(harness.controller.listenerFailures.first?.portMayBeForeign, false)
        if let recovery = harness.controller.listenerRecovery {
            // The next attempt is not yet through.
            XCTAssertFalse(recovery.portMayBeForeign)
            XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        }

        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        XCTAssertEqual(try harness.listenerPort(since: listening), port)
        XCTAssertEqual(harness.status("instance-1").closure, 1)
    }

    /// The App leaves while the port is still not ours: nothing is bound
    /// or tried while it is away, and the return is a new stay, with its
    /// own first attempt and its own `since`. What was known of the port
    /// stays known across both, until that attempt says otherwise.
    @MainActor
    func testLeavingWhileRecoveringStopsTheAttemptsAndTheReturnIsANewStay() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(timing: .recovering, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let port = try harness.listenerPort(since: listening)

        harness.enterBackground()
        try await eventually { await !LoopbackClient.canConnect(to: port) }
        let squatter = try ControlListener(
            family: AF_INET,
            address: "127.0.0.1",
            port: port.rawValue,
            reuseAddress: true
        )
        defer { squatter.close() }
        harness.enterForeground()
        try await eventually { harness.controller.listenerRecovery?.lastFailure != nil }
        let first = try XCTUnwrap(harness.controller.listenerRecovery)

        harness.enterBackground()
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .fault)
        // An attempt that was running ends by itself; then nothing.
        try await eventually { harness.controller.listenerState == .failed }
        squatter.close()
        try await Task.sleep(for: .milliseconds(400))
        XCTAssertEqual(harness.controller.listenerState, .failed)
        XCTAssertTrue(try newListeners(since: listening).isEmpty)

        // The return does not make the port ours: until this stay's first
        // attempt has said so, it is still refused, not merely held.
        harness.enterForeground()
        let second = try XCTUnwrap(harness.controller.listenerRecovery)
        XCTAssertNil(second.lastFailure)
        XCTAssertTrue(second.portMayBeForeign)
        XCTAssertGreaterThan(second.since, first.since)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .fault)
        let held = harness.requestStatus("instance-1")
        XCTAssertEqual(held.values, [])
        try await eventually { harness.controller.listenerState == .ready }
        try await harness.settleWarmReturnHeldStatusIfWaiting(held)
        try await eventually { held.values.count == 1 }
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
    }

    @MainActor
    func testAFailureOfAListenerTheControllerDoesNotOwnChangesNothing() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        harness.transport.report(.usable(generation: "g1"), for: target)

        // Another listener, whose own lifecycle has failed.
        let stranger = DirectConnectListener(planner: { _ in nil }, onListenerFailure: {})
        let lifecycle = await stranger.lifecycle
        let generation = try XCTUnwrap(lifecycle.beginBind())
        XCTAssertTrue(lifecycle.bindFailed(generation))
        harness.controller.listenerDidFail(stranger)

        XCTAssertEqual(harness.controller.listenerState, .ready)
        XCTAssertEqual(harness.controller.listenerFailures, [])
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
    }

    @MainActor
    func testHeldStatusAnswersEndWithTheRuntimeOrAccountTheyWereAskedUnder() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")

        harness.enterBackground()
        harness.enterForeground()
        let held = harness.requestStatus("instance-1")
        XCTAssertEqual(held.values, [])
        // The runtime goes while the answer is held: no status reaches it.
        harness.controller.runtimeDidStop()
        XCTAssertEqual(held.values, [nil])
        try await eventually { harness.controller.listenerState == .ready }

        harness.enterBackground()
        harness.enterForeground()
        let heldAgain = harness.requestStatus("instance-1")
        XCTAssertEqual(heldAgain.values, [])
        // The account changes while the answer is held.
        await harness.websiteDataStore.rotate()
        XCTAssertEqual(heldAgain.values, [nil])
    }

    @MainActor
    func testNoBindHappensInTheBackgroundAndAFirstBindUnderWayThereIsRetired() async throws {
        let listening = try listeningSockets()
        let routeWrites = try ProxyConfigurationWrites.count()
        let harness = try Harness(test: self)
        try await harness.signIn()

        // In the background no listener is bound and no route is written:
        // the host loads without one, so it never gets one on this store.
        harness.enterBackground()
        try await harness.select("instance-1")
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        XCTAssertEqual(try newListeners(since: listening), [])
        XCTAssertEqual(harness.controller.listenerState, .none)
        XCTAssertTrue(
            harness.controller.routeOwner.isExcluded(one, store: harness.websiteDataStore.identifier)
        )
        harness.enterForeground()

        // A first bind under way when the App goes to the background ends
        // there, on purpose and not as a failure: its listener is retired,
        // no route is written, and the host is excluded.
        _ = try harness.coordinator.selectInstance(id: "instance-2")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let coordinator = harness.coordinator
        let controller = harness.controller
        let preparing = Task {
            await controller.prepareRoute(for: runtime) {
                coordinator.isCurrentRuntime(runtime)
            }
        }
        var yields = 0
        while harness.controller.listenerState != .binding, yields < 10_000 {
            await Task.yield()
            yields += 1
        }
        XCTAssertEqual(harness.controller.listenerState, .binding)
        harness.enterBackground()
        await preparing.value

        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        // With no route pointing at it, stopped: nothing listens until a
        // later open in the foreground binds again. Not a failure.
        XCTAssertEqual(harness.controller.listenerState, .none)
        XCTAssertEqual(harness.controller.listenerFailures, [])
        XCTAssertTrue(
            harness.controller.routeOwner.isExcluded(two, store: harness.websiteDataStore.identifier)
        )
        try await eventually { try newListeners(since: listening).isEmpty }
    }

    // MARK: Races with events

    @MainActor
    func testANetworkChangeCancelsAnOlderDirectRaceAndTheConnectGoesToThePublicOrigin() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: target)
        // The direct stream never opens, and the hedge is a minute long.
        harness.transport.streams.setMode(.hang)
        let client = LoopbackClient(port: port)
        try await client.send("CONNECT \(one):443 HTTP/1.1\r\nHost: \(one):443\r\n\r\n")
        try await eventually { harness.transport.openedTags.values.count == 1 }

        // The network changes: the old race ends now and the CONNECT is
        // planned again, for the public origin.
        harness.transport.report(.verifying, for: target)
        let stream = try await harness.publicOrigin.streams.waitForStream()
        let answer = try await client.receive(count: established.utf8.count)

        XCTAssertEqual(String(decoding: answer, as: UTF8.self), established)
        XCTAssertEqual(stream.written, Data())
        XCTAssertEqual(harness.transport.openedTags.values.count, 1)
        // Cancelled by the event: no failure reported to the transport.
        XCTAssertEqual(harness.transport.failedTags, [])
        client.close()
    }

    /// A second return before the first return's re-bind finished: the
    /// held answers and the pending closure stay held until that re-bind
    /// completes, and are then settled once.
    @MainActor
    func testASecondReturnDuringTheReBindKeepsTheResumeHeld() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: target)
        let client = LoopbackClient(port: port)
        let stream = try await establishDirect(client, harness: harness)
        harness.enterBackground()
        try await eventually { stream.isCancelled }
        try await eventually { await !LoopbackClient.canConnect(to: port) }

        // Return, ask, leave and return again, all before the re-bind can
        // finish on the main actor.
        harness.enterForeground()
        let first = harness.requestStatus("instance-1")
        harness.enterBackground()
        harness.enterForeground()
        let second = harness.requestStatus("instance-1")
        XCTAssertEqual(first.values, [])
        XCTAssertEqual(second.values, [])
        XCTAssertEqual(harness.status("instance-1").closure, 0)

        try await eventually {
            harness.controller.listenerState == .ready || !first.values.isEmpty
        }
        try await harness.settleWarmReturnHeldStatusIfWaiting(second)
        try await eventually { first.values.count == 1 && second.values.count == 1 }
        try await assertTheReturnPublishedOneClosure(
            heldAnswers: first.values + second.values,
            harness: harness
        )
        client.close()
    }

    /// The background counts the direct relays it closes before the
    /// transport is told to stop, which closes its streams.
    @MainActor
    func testTheBackgroundCountsItsClosureBeforeTheTransportClosesItsStreams() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: target)
        let client = LoopbackClient(port: port)
        let stream = try await establishDirect(client, harness: harness)
        let deselected = harness.transport.deselectCount

        harness.enterBackground()
        // The transport is stopped only after the close was counted.
        XCTAssertEqual(harness.transport.deselectCount, deselected)
        try await eventually { harness.transport.deselectCount == deselected + 1 }
        try await eventually { stream.isCancelled }
        harness.enterForeground()
        let answer = harness.requestStatus("instance-1")
        try await eventually {
            harness.controller.listenerState == .ready || !answer.values.isEmpty
        }
        try await harness.settleWarmReturnHeldStatusIfWaiting(answer)
        try await eventually { answer.values.count == 1 }

        try await assertTheReturnPublishedOneClosure(heldAnswers: answer.values, harness: harness)
        client.close()
    }

    /// The transport hears the background first and says so: the
    /// controller enters its own background then, so the relay's closure is
    /// counted once, held while the App is away, and in the first status
    /// the return settles. Its own observer, when it comes, changes nothing.
    @MainActor
    func testABackgroundTheTransportReportsFirstIsTheControllersBackground() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: target)
        let client = LoopbackClient(port: port)
        let stream = try await establishDirect(client, harness: harness)
        let deselected = harness.transport.deselectCount

        harness.transport.report(.lostToBackground, for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        try await eventually { stream.isCancelled }
        try await eventually { harness.transport.deselectCount == deselected + 1 }
        try await eventually { await !LoopbackClient.canConnect(to: port) }
        // Counted, not published while away.
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertEqual(harness.status("instance-1").closure, 0)

        // The controller's own observer: already entered.
        let announced = harness.availabilityChanges
        harness.enterBackground()
        XCTAssertEqual(harness.availabilityChanges, announced)
        XCTAssertEqual(harness.transport.deselectCount, deselected + 1)

        harness.enterForeground()
        let first = harness.requestStatus("instance-1")
        XCTAssertEqual(first.values, [])
        try await eventually {
            harness.controller.listenerState == .ready || !first.values.isEmpty
        }
        try await harness.settleWarmReturnHeldStatusIfWaiting(first)
        try await eventually { first.values.count == 1 }
        try await assertTheReturnPublishedOneClosure(heldAnswers: first.values, harness: harness)
        client.close()
    }

    // MARK: The load gate

    /// A caller with no runtime asks by instance URL. The answer is the
    /// runtime gate's, and it keeps
    /// answering for a host that is still routed after its runtime closed.
    @MainActor
    func testTheLoadGateByInstanceURLNeedsNoRuntimeAndFollowsTheRouteAndTheListener() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        _ = try harness.coordinator.selectInstance(id: "instance-1")
        let unrouted = try XCTUnwrap(harness.lastOpened)
        // No route for this host yet: WebKit's normal path.
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: unrouted.instance.url), .open)

        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let url = runtime.instance.url
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: url), .open)

        // The runtime closes. Its host stays routed to the listener, so the
        // gate still speaks for it: open while the listener serves, held as
        // soon as the background closes it.
        harness.controller.runtimeDidStop()
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: url), .open)
        harness.enterBackground()
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: url), .held)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .held)
        // A host that was never routed, and one that is not an instance
        // authority at all, are not the listener's.
        let other = try XCTUnwrap(URL(string: "https://never-routed.example"))
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: other), .open)
        let odd = try XCTUnwrap(URL(string: "https://instance-one.example:8443"))
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: odd), .open)
    }

    /// The gate the shell asks before it creates or reloads a WebView: open
    /// without a route or with a serving listener, held from the background
    /// until the return settles, and never decided by a wait. Each change
    /// is announced once.
    @MainActor
    func testTheLoadGateIsHeldFromTheBackgroundUntilTheReturnSettles() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        // No route for this host yet: WebKit's normal path.
        _ = try harness.coordinator.selectInstance(id: "instance-1")
        let unrouted = try XCTUnwrap(harness.lastOpened)
        XCTAssertEqual(harness.controller.loadGate(for: unrouted), .open)

        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        XCTAssertEqual(harness.controller.listenerState, .ready)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        let announced = harness.availabilityChanges

        // Closed for the background, in the same turn.
        harness.enterBackground()
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .held)
        XCTAssertEqual(harness.availabilityChanges, announced + 1)

        // The return starts its attempt; until that settles, still held.
        // The recovery it begins is announced.
        harness.enterForeground()
        XCTAssertEqual(harness.controller.listenerState, .rebinding)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .held)
        XCTAssertNotNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.availabilityChanges, announced + 2)

        // Preparing a route that exists does not wait for the listener and
        // changes nothing: the gate is asked instead.
        await harness.controller.prepareRoute(for: runtime) { true }
        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        XCTAssertNil(harness.controller.listenerRecovery)
        if harness.controller.listenerFailures.isEmpty {
            // Served at the first attempt, as it does unless the simulator
            // could not bind the port at once.
            XCTAssertEqual(harness.availabilityChanges, announced + 3)
        }

        // An instance with no route on this store is open throughout.
        _ = try harness.coordinator.selectInstance(id: "instance-custom-port")
        let other = try XCTUnwrap(harness.lastOpened)
        harness.enterBackground()
        XCTAssertEqual(harness.controller.loadGate(for: other), .open)
        harness.enterForeground()
    }

    /// An attempt that only ran out of time found nothing about the port.
    /// After one that found the port in use, it leaves that known: the gate
    /// still refuses, and only the attempt that serves opens it.
    @MainActor
    func testAnAttemptThatRanOutOfTimeLeavesAPortLastFoundInUseRefused() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(timing: .recovering, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let port = try harness.listenerPort(since: listening)

        harness.enterBackground()
        try await eventually { await !LoopbackClient.canConnect(to: port) }
        let squatter = try ControlListener(
            family: AF_INET,
            address: "127.0.0.1",
            port: port.rawValue,
            reuseAddress: true
        )
        harness.enterForeground()
        try await eventually { harness.controller.listenerRecovery?.portMayBeForeign == true }
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .failed }
        // The stranger goes while the App is away; nothing here knows.
        squatter.close()
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .fault)

        // The return's attempt ends at its bound, as its own deadline ends
        // it: no finding about the port.
        let out = DirectListenerFailureCause(.deadline)
        let (cause, held) = try await harness.enterForegroundFailingItsBind(binding: out, ready: out)
        XCTAssertEqual(cause, out)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .fault)
        try await eventually { held.values.count == 1 }
        if harness.controller.listenerState != .ready {
            // Heard, and the next attempt not yet through.
            XCTAssertEqual(harness.controller.listenerRecovery?.lastFailure?.step, .deadline)
            XCTAssertEqual(harness.controller.listenerRecovery?.portMayBeForeign, true)
            XCTAssertEqual(harness.controller.loadGate(for: runtime), .fault)
        }

        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        XCTAssertNil(harness.controller.listenerRecovery)
    }

    /// The port is taken while the App is in the background: the gate of the
    /// routed runtime goes from held (the return's first attempt) to the
    /// refusing value, never to open, and stays there for as long as the
    /// stranger has the port, in the background and across a return too:
    /// never again the held state, which a caller may wait out and then
    /// load. It opens when the port is ours again. A host without a route
    /// stays open throughout.
    @MainActor
    func testTheLoadGateOfARoutedRuntimeRefusesWhileAStrangerHoldsThePort() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(timing: .recovering, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let port = try harness.listenerPort(since: listening)

        harness.enterBackground()
        try await eventually { await !LoopbackClient.canConnect(to: port) }
        let squatter = try ControlListener(
            family: AF_INET,
            address: "127.0.0.1",
            port: port.rawValue,
            reuseAddress: true
        )
        defer { squatter.close() }
        harness.enterForeground()
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .held)

        var first: Set<String> = []
        try await eventually {
            first.insert("\(harness.controller.loadGate(for: runtime))")
            return harness.controller.listenerRecovery?.lastFailure != nil
        }
        XCTAssertFalse(first.contains("open"))
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .fault)
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: runtime.instance.url), .fault)

        var seen: Set<String> = []
        harness.enterBackground()
        seen.insert("\(harness.controller.loadGate(for: runtime))")
        try await Task.sleep(for: .milliseconds(200))
        seen.insert("\(harness.controller.loadGate(for: runtime))")
        harness.enterForeground()
        let until = ContinuousClock.now.advanced(by: .milliseconds(400))
        while ContinuousClock.now < until {
            seen.insert("\(harness.controller.loadGate(for: runtime))")
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(seen, ["fault"])
        _ = try harness.coordinator.selectInstance(id: "instance-2")
        let unrouted = try XCTUnwrap(harness.lastOpened)
        XCTAssertEqual(harness.controller.loadGate(for: unrouted), .open)

        squatter.close()
        try await eventually { harness.controller.loadGate(for: runtime) == .open }
        XCTAssertEqual(harness.controller.listenerState, .ready)
    }

    /// Backgrounds and returns in quick succession, including a return
    /// before the previous close or re-bind has finished: a routed listener
    /// in the foreground always has a current attempt or the next one
    /// scheduled, so it serves again every time, and nothing is stranded.
    @MainActor
    func testRapidBackgroundsAndReturnsNeverStrandARoutedListener() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)

        for round in 0..<4 {
            // A return before the close has run, then another round trip
            // before that return's re-bind can finish.
            harness.enterBackground()
            harness.enterForeground()
            harness.enterBackground()
            harness.enterForeground()
            if round.isMultiple(of: 2) {
                await Task.yield()
                harness.enterBackground()
                harness.enterForeground()
            }
            let held = harness.requestStatus("instance-1")
            try await eventually { harness.controller.listenerState == .ready }
            try await harness.settleWarmReturnHeldStatusIfWaiting(held)
            // The held answer is settled with the return.
            try await eventually { held.values.count == 1 }
            XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
            XCTAssertNil(harness.controller.listenerRecovery)
        }
    }

    // MARK: The foreground watchdog

    /// The watchdog covers the first bind's stay too. With no time at all
    /// in the foreground, the first bind is past its deadline before it can
    /// serve. No route points at that listener, so it is not kept: it is
    /// stopped, the failure is on record, no route is written, and the page
    /// loads on WebKit's normal path. Nothing is recovering, because there
    /// is nothing a route needs back; the next open makes another listener.
    @MainActor
    func testAFirstBindPastTheForegroundDeadlineLeavesNoListenerAndNoRoute() async throws {
        let listening = try listeningSockets()
        let routeWrites = try ProxyConfigurationWrites.count()
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 0
            ),
            test: self
        )
        try await harness.signIn()

        try await harness.select("instance-1")

        XCTAssertEqual(harness.controller.listenerState, .none)
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.controller.listenerFailures.map(\.step), [.deadline])
        let first = try XCTUnwrap(harness.lastOpened)
        XCTAssertEqual(harness.controller.loadGate(for: first), .open)
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        XCTAssertTrue(
            harness.controller.routeOwner.isExcluded(one, store: harness.websiteDataStore.identifier)
        )
        XCTAssertEqual(harness.requestStatus("instance-1").values.first??.preferred, .tunnel)
        // Not a routed host's failure: its status does not carry it.
        XCTAssertEqual(harness.status("instance-1").listenerFaults, [])
        try await eventually { try newListeners(since: listening).isEmpty }

        // A return has nothing to bind again. Another host's open makes a
        // new listener, which the same bound fails the same way.
        harness.enterBackground()
        harness.enterForeground()
        XCTAssertNil(harness.controller.listenerRecovery)
        try await harness.select("instance-2")
        XCTAssertEqual(harness.controller.listenerState, .none)
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        try await eventually { try newListeners(since: listening).isEmpty }
        XCTAssertEqual(harness.transport.selections.count, 0)
    }

    /// With the standard bound far away, stays in the foreground and in the
    /// background come and go without the watchdog ever failing a listener
    /// that serves in time: each stay's episode ends when it serves, and
    /// the background ends it too.
    @MainActor
    func testTheWatchdogNeverFailsAListenerThatServesInTime() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 5
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)

        for _ in 0..<3 {
            harness.enterBackground()
            harness.enterForeground()
            try await eventually { harness.controller.loadGate(for: runtime) != .held }
            guard harness.controller.listenerFailures.filter({ $0.step != .deadline }).isEmpty else {
                // The simulator could not bind the port again at once: not
                // this test's subject.
                return
            }
        }
        XCTAssertEqual(harness.controller.listenerState, .ready)
        XCTAssertEqual(harness.controller.listenerFailures, [])
    }

    // MARK: A failure before any route

    /// A first bind that failed, and then the retirement its abandoned
    /// preparation asks for: no route points at the listener, so it is
    /// stopped, failed or not, and nothing is left listening. (A retirement
    /// that comes first records no failure at all:
    /// `testAListenerThatIsNotReadyInTimeExcludesTheHostForThatStore`.)
    @MainActor
    func testAListenerThatFailedBeforeAnyRouteIsStoppedAndTheNextOpenMakesAnother() async throws {
        let listening = try listeningSockets()
        let routeWrites = try ProxyConfigurationWrites.count()
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 0,
                foregroundSeconds: 600
            ),
            test: self
        )
        try await harness.signIn()
        _ = try harness.coordinator.selectInstance(id: "instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)

        // Nobody wants this open any more: the preparation ends by retiring
        // the listener, which by then has failed (its ownership check got
        // no time at all).
        await harness.controller.prepareRoute(for: runtime) { false }

        XCTAssertEqual(harness.controller.listenerState, .none)
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.controller.listenerFailures.map(\.step), [.ownership])
        try await eventually { try newListeners(since: listening).isEmpty }
        // An open that was superseded excludes nothing.
        XCTAssertFalse(
            harness.controller.routeOwner.isExcluded(one, store: harness.websiteDataStore.identifier)
        )

        // The next open binds a new listener; under this bound it fails
        // the same way, and is stopped the same way.
        try await harness.select("instance-2")
        XCTAssertEqual(harness.controller.listenerState, .none)
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        XCTAssertTrue(
            harness.controller.routeOwner.isExcluded(two, store: harness.websiteDataStore.identifier)
        )
        try await eventually { try newListeners(since: listening).isEmpty }
        // The same failure again adds nothing to the record.
        XCTAssertEqual(harness.controller.listenerFailures.map(\.step), [.ownership])
    }

    /// The first bind is not confirmed (its ownership check gets no time at
    /// all), before any route. No page is interrupted: the host loads on
    /// WebKit's normal path, its status is an ordinary `tunnel`, nothing is
    /// held, and nothing is selected or planned for it.
    @MainActor
    func testAFirstBindThatIsNotConfirmedInterruptsNoPage() async throws {
        let listening = try listeningSockets()
        let routeWrites = try ProxyConfigurationWrites.count()
        let harness = try Harness(
            timing: DirectPathTiming(listenerWaitSeconds: 30, rebindSeconds: 0),
            test: self
        )
        try await harness.signIn()

        try await harness.select("instance-1")

        XCTAssertEqual(harness.controller.listenerState, .none)
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        let first = try XCTUnwrap(harness.lastOpened)
        XCTAssertEqual(harness.controller.loadGate(for: first), .open)
        XCTAssertEqual(harness.requestStatus("instance-1").values.first??.preferred, .tunnel)
        XCTAssertEqual(harness.transport.selections.count, 0)
        try await eventually { try newListeners(since: listening).isEmpty }

        // A background and a return: nothing to bind again, nothing held.
        harness.enterBackground()
        XCTAssertEqual(harness.controller.loadGate(for: first), .open)
        harness.enterForeground()
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.requestStatus("instance-1").values.first??.preferred, .tunnel)
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(try newListeners(since: listening), [])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), routeWrites)
        XCTAssertEqual(harness.transport.selections.count, 0)
        XCTAssertNil(harness.controller.plan(for: try XCTUnwrap(DirectAuthority(host: one))))
    }

    /// A routed re-bind's bind fails, and the App goes back to the
    /// background before that attempt's completion runs: the failure is
    /// still recorded, once; nothing is tried while the App is away; and
    /// the next return binds again, as a new stay.
    @MainActor
    func testAReBindThatFailedIsRecordedInTheBackgroundAndTheNextReturnBindsAgain() async throws {
        let listening = try listeningSockets()
        let harness = try Harness(timing: .recovering, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let port = try harness.listenerPort(since: listening)
        let selections = harness.transport.selections.count

        harness.enterBackground()
        try await eventually { await !LoopbackClient.canConnect(to: port) }
        let squatter = try ControlListener(
            family: AF_INET,
            address: "127.0.0.1",
            port: port.rawValue,
            reuseAddress: true
        )
        defer { squatter.close() }
        // Return, then leave again in the same turn: the re-bind's
        // completion can only run afterwards, in the background.
        harness.enterForeground()
        harness.enterBackground()

        try await eventually { harness.controller.listenerFailures.count == 1 }
        XCTAssertEqual(harness.controller.listenerFailures.first?.code, EADDRINUSE)
        XCTAssertEqual(harness.controller.listenerState, .failed)
        XCTAssertNil(harness.controller.listenerRecovery)
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .fault)
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(harness.controller.listenerState, .failed, "Nothing is bound in the background.")

        // The return: held for its first attempt, which fails again while
        // the stranger is there; the held answer is then the public path.
        harness.enterForeground()
        let answer = harness.requestStatus("instance-1")
        XCTAssertEqual(answer.values, [])
        XCTAssertNil(try XCTUnwrap(harness.controller.listenerRecovery).lastFailure)
        try await eventually { answer.values.count == 1 }
        XCTAssertEqual(answer.values.first??.preferred, .tunnel)
        XCTAssertEqual(harness.controller.listenerRecovery?.portMayBeForeign, true)
        XCTAssertEqual(harness.transport.selections.count, selections)

        squatter.close()
        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertGreaterThan(harness.transport.selections.count, selections)
    }

    /// One attempt's bound is spent on the bind and then on the ownership
    /// check, and the record says which part failed. A check that is not
    /// answered on the port this listener has just bound is `ownership`
    /// when the bound ends: not `deadline` (the bind was in time), and not
    /// a stranger, because the bind is exclusive and only this listener
    /// accepts there. The same listener, asked for its own nonce, serves;
    /// with no time at all, the bound is what ended the attempt.
    func testACheckNotAnsweredOnTheListenersOwnPortIsAFailedCheckAndNotAStranger() async throws {
        let listener = DirectConnectListener(
            limits: .patient,
            planner: { _ in nil },
            onListenerFailure: {}
        )
        addTeardownBlock {
            await listener.stop()
        }
        let lifecycle = await listener.lifecycle
        let nonce = await listener.ownershipNonce
        let first = try await listener.bind(port: nil)
        XCTAssertTrue(lifecycle.confirm(first.generation))
        XCTAssertTrue(lifecycle.beginClose())

        // The port is bound and accepts, and the nonce asked for is never
        // answered: what a listener too slow to answer looks like.
        let started = ContinuousClock.now
        let unanswered = await DirectPathController.bindAndCheck(
            listener,
            port: first.port,
            nonce: "never-answered",
            within: 1
        )
        let took = started.duration(to: ContinuousClock.now)
        XCTAssertEqual(unanswered.failure, DirectListenerFailureCause(.ownership))
        XCTAssertEqual(unanswered.failure?.portMayBeForeign, false)
        // The bind returned, so its generation is known and can be failed.
        let generation = try XCTUnwrap(unanswered.generation)
        XCTAssertEqual(lifecycle.phase, .verifying(generation: generation, rebind: true))
        // The check had the rest of the bound, and ended with it.
        XCTAssertGreaterThanOrEqual(took, .milliseconds(900))
        XCTAssertLessThan(took, .seconds(3))
        XCTAssertTrue(lifecycle.failUnconfirmed(try XCTUnwrap(unanswered.failure)))

        // The next attempt, asking for this listener's own nonce: owned.
        let owned = await DirectPathController.bindAndCheck(
            listener,
            port: first.port,
            nonce: nonce,
            within: 10
        )
        XCTAssertNil(owned.failure)
        XCTAssertTrue(lifecycle.confirm(try XCTUnwrap(owned.generation)))

        // No time at all: the bound ends the attempt before any check.
        XCTAssertTrue(lifecycle.beginClose())
        let none = await DirectPathController.bindAndCheck(
            listener,
            port: first.port,
            nonce: nonce,
            within: 0
        )
        XCTAssertEqual(none.failure?.step, .deadline)
    }

    /// Only the current re-bind attempt's completion settles the return: an
    /// older attempt completing after a newer one began, or after the return
    /// was settled by a failure, changes nothing.
    func testOnlyTheCurrentReBindAttemptSettlesTheReturn() {
        var attempts = DirectRebindAttempts()
        XCTAssertFalse(attempts.inFlight)

        let first = attempts.begin()
        let second = attempts.begin()
        XCTAssertNotEqual(first, second)
        XCTAssertFalse(attempts.end(first), "A stale completion settles nothing.")
        XCTAssertTrue(attempts.inFlight)
        XCTAssertEqual(attempts.current, second)
        XCTAssertTrue(attempts.end(second))
        XCTAssertFalse(attempts.inFlight)
        XCTAssertFalse(attempts.end(second), "A completion settles once.")

        let third = attempts.begin()
        attempts.abandon()
        XCTAssertFalse(attempts.end(third), "Settled by a failure first.")
        XCTAssertFalse(attempts.inFlight)
    }

    // MARK: Helpers

    /// The background's one closure for instance-1 is published by the
    /// return: in the held answers themselves when the port was bound at
    /// the first attempt, as it is unless the simulator could not; in any
    /// case once the listener serves, and once only.
    @MainActor
    private func assertTheReturnPublishedOneClosure(
        heldAnswers: [DirectPathStatus?],
        harness: Harness,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async throws {
        if harness.controller.listenerFailures.isEmpty {
            for answer in heldAnswers {
                XCTAssertEqual(answer?.closure, 1, file: file, line: line)
            }
        }
        try await eventually(file: file, line: line) {
            harness.controller.listenerState == .ready
        }
        XCTAssertEqual(harness.status("instance-1").closure, 1, file: file, line: line)
    }

    @MainActor
    private func establishDirect(
        _ client: LoopbackClient,
        harness: Harness
    ) async throws -> StandInDirectStream {
        let before = harness.transport.streams.opened.count
        try await client.send(
            "CONNECT \(one):443 HTTP/1.1\r\nHost: \(one):443\r\n\r\n"
        )
        let stream = try await harness.transport.streams.waitForStream(count: before + 1)
        stream.instanceSends(Data(established.utf8))
        let answer = try await client.receive(count: established.utf8.count)
        XCTAssertEqual(String(decoding: answer, as: UTF8.self), established)
        return stream
    }

    @MainActor
    private func establishPublic(
        _ client: LoopbackClient,
        harness: Harness
    ) async throws -> StandInDirectStream {
        let before = harness.publicOrigin.streams.opened.count
        try await client.send(
            "CONNECT \(one):443 HTTP/1.1\r\nHost: \(one):443\r\n\r\n"
        )
        let stream = try await harness.publicOrigin.streams.waitForStream(count: before + 1)
        let answer = try await client.receive(count: established.utf8.count)
        XCTAssertEqual(String(decoding: answer, as: UTF8.self), established)
        return stream
    }
}

// MARK: - Harness

/// The same wiring `AppModel` has, around stand-ins.
@MainActor
private final class Harness {
    let websiteDataStore: AccountWebsiteDataStore
    let account = StandInAccountTransport()
    let transport = StandInDirectTransport()
    /// The page gives its word with every `direct.status` call that it
    /// holds its writes (`direct` version 4).
    var saysWritesHeld = false
    let publicOrigin = StandInPublicOrigin()
    private let stores = InMemoryAccountStores()
    private let notifications = NotificationCenter()
    private let timing: DirectPathTiming
    /// `preferred` for instance-1 each time the controller announced a change.
    private(set) var preferences: [DirectPathStatus.Preference] = []
    /// Every announcement, whatever changed.
    private(set) var announcements = 0
    /// How many times the controller said a load gate may have changed.
    private(set) var availabilityChanges = 0
    /// How many times a selection-keeping account operation returned to `.ready`.
    private(set) var selectionKeepingOperationEnds = 0
    private(set) var lastOpened: MobileRuntimeContext?
    /// What the shell answers when asked whether the page's document is
    /// still loading, and the runtimes it was told to load again.
    var loadingDocument: () -> Bool = { false }
    private(set) var loadingPageCuts: [MobileRuntimeContext] = []

    /// The probation rule's clocks and stored levels: time passes only when
    /// the test moves it.
    let probationTime: DirectProbationTestClock
    let probationStore: DirectProbationMemoryStore

    /// This harness's own account of path use, on a clock the test moves.
    let pathUseClock = DirectPathUseTestClock()
    private(set) lazy var pathUse = DirectPathUse(seconds: { [pathUseClock] in pathUseClock.now })

    private(set) lazy var controller: DirectPathController = DirectPathController(
        websiteDataStore: websiteDataStore,
        transport: transport,
        isCurrentRuntime: { [unowned self] in
            self.coordinator.isCurrentRuntime($0)
        },
        publicBackend: DirectPublicBackend(resolver: publicOrigin, dialer: publicOrigin),
        limits: .patient,
        timing: timing,
        notificationCenter: notifications,
        pathUse: pathUse,
        probationStore: probationStore,
        probationClock: probationTime.clock,
        controlPlaneHost: Harness.controlPlaneHost,
        onStatusChanged: { [unowned self] in
            self.announcements += 1
            let status = self.status("instance-1")
            if self.preferences.last != status.preferred {
                self.preferences.append(status.preferred)
            }
        },
        onAvailabilityChanged: { [unowned self] in
            self.availabilityChanges += 1
        },
        isLoadingDocument: { [unowned self] _ in
            self.loadingDocument()
        },
        onLoadingPageCut: { [unowned self] in
            self.loadingPageCuts.append($0)
        }
    )

    private(set) lazy var coordinator: MobileSessionCoordinator = MobileSessionCoordinator(
        defaults: defaults,
        controlPlane: MobileControlPlaneConfiguration(
            testBaseURL: URL(string: "http://127.0.0.1:43127")!
        ),
        websiteDataStore: websiteDataStore,
        transportFactory: { [account] _, _, identifier in
            account.storeIdentifier = identifier
            return account
        },
        onOpenRuntime: { [unowned self] in
            self.lastOpened = $0
        },
        onPrepareAccountTransition: { [unowned self] in
            self.controller.runtimeDidStop()
            return []
        },
        onSelectionKeepingOperationEnded: { [unowned self] in
            self.selectionKeepingOperationEnds += 1
            self.controller.recomputePreference()
        }
    )

    private let defaults: UserDefaults

    init(
        // The watchdog's bound is far away on the real clock: these tests
        // are about what a loaded simulator does within its other bounds.
        timing: DirectPathTiming = DirectPathTiming(
            listenerWaitSeconds: 30,
            rebindSeconds: 10,
            foregroundSeconds: 600
        ),
        probation: [String: DirectProbationRecord] = [:],
        probationTime: DirectProbationTestClock = DirectProbationTestClock(),
        test: XCTestCase
    ) throws {
        self.probationTime = probationTime
        probationStore = DirectProbationMemoryStore(probation)
        let suiteName = "DirectPathControllerTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        test.addTeardownBlock {
            defaults.removePersistentDomain(forName: suiteName)
        }
        self.defaults = defaults
        self.timing = timing
        websiteDataStore = AccountWebsiteDataStore(
            defaults: defaults,
            operations: stores.operations
        )
        account.session = Self.session(accountID: "account-1")
        _ = controller
        test.addTeardownBlock { [self] in
            await self.stop()
        }
    }

    /// Closes what the test left open: the account transition closes every
    /// relay, and the controller's listener goes with the controller.
    func stop() {
        controller.accountWillChange()
    }

    var currentRoutes: [ProxyConfiguration] {
        websiteDataStore.dataStore.proxyConfigurations
    }

    func status(_ instanceID: String) -> DirectPathStatus {
        controller.currentStatus(for: origin(instanceID))
    }

    /// Asks `direct.status` the way the bridge does; the answer comes later
    /// when it is held.
    func requestStatus(_ instanceID: String) -> Recorder<DirectPathStatus?> {
        let replies = Recorder<DirectPathStatus?>()
        if saysWritesHeld {
            // As the bridge does: the word is noted before the call.
            controller.pageWrites(held: true, for: origin(instanceID))
        }
        controller.status(for: origin(instanceID)) { replies.record($0) }
        return replies
    }

    /// The controller's listener, which it keeps to itself: read through
    /// reflection, so that a test can do to its lifecycle what Network does
    /// when a serving socket fails, without the App exposing it.
    func listener() throws -> DirectConnectListener {
        try XCTUnwrap(
            Mirror(reflecting: controller).descendant("listener") as? DirectConnectListener
        )
    }

    /// Returns to the foreground and fails the bind that return makes, by
    /// telling the lifecycle what Network, or the attempt's own bound,
    /// tells it, before anyone else hears: `binding` if the bind is caught
    /// while it is binding (`nil`: not then), `ready` once its socket has
    /// become ready.
    /// The attempt binds off the main actor and can only be confirmed on
    /// it, so this watches the lifecycle and gives the main actor up only
    /// while the bind has not begun. Returns the cause it recorded and the
    /// status request it made right after the return, which that return
    /// holds.
    func enterForegroundFailingItsBind(
        binding: DirectListenerFailureCause?,
        ready: DirectListenerFailureCause
    ) async throws -> (cause: DirectListenerFailureCause, held: Recorder<DirectPathStatus?>) {
        let lifecycle = try await listener().lifecycle
        for attempt in 1...5 {
            enterForeground()
            let held = requestStatus("instance-1")
            let deadline = ContinuousClock.now.advanced(by: .seconds(10))
            watching: while ContinuousClock.now < deadline {
                switch lifecycle.phase {
                case .binding(let generation, true):
                    // With no cause for a bind still binding, wait here for
                    // its socket to be ready, without giving the main actor
                    // up: the attempt cannot be confirmed meanwhile.
                    if let binding, lifecycle.reject(generation, binding) {
                        return (binding, held)
                    }
                case .verifying(let generation, true):
                    if lifecycle.reject(generation, ready) {
                        return (ready, held)
                    }
                case .serving, .stopped:
                    // Confirmed before this looked.
                    break watching
                case .idle, .closing, .closed, .failed, .binding, .verifying:
                    await Task.yield()
                }
            }
            print("[iOS fixture] stage=the return's bind was not caught, attempt=\(attempt), phase=\(lifecycle.phase)")
            enterBackground()
            let closed = ContinuousClock.now.advanced(by: .seconds(10))
            while controller.listenerState != .closedForBackground, ContinuousClock.now < closed {
                try await Task.sleep(for: .milliseconds(20))
            }
        }
        XCTFail("The return's bind was never caught while it was under way: \(lifecycle.phase)")
        throw DirectTestTimeout()
    }

    func listenerPort(since baseline: Set<ListeningSocket>) throws -> NWEndpoint.Port {
        let socket = try XCTUnwrap(try newListeners(since: baseline).first)
        return try XCTUnwrap(NWEndpoint.Port(rawValue: socket.port))
    }

    func origin(_ instanceID: String) -> WebOrigin {
        let instance = Self.session(accountID: "account-1").instances
            .first { $0.id == instanceID }!
        return WebOrigin(url: instance.url)!
    }

    func signIn() async throws {
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
    }

    /// Selects an instance and opens its runtime the way `AppModel` does:
    /// the previous runtime stops, the route is prepared, then it opens.
    func select(_ instanceID: String) async throws {
        _ = try coordinator.selectInstance(id: instanceID)
        let runtime = try XCTUnwrap(lastOpened)
        controller.runtimeDidStop()
        let coordinator = coordinator
        await controller.prepareRoute(for: runtime) {
            coordinator.isCurrentRuntime(runtime)
        }
        guard coordinator.isCurrentRuntime(runtime) else {
            return
        }
        controller.runtimeDidOpen(runtime)
    }

    func enterBackground() {
        notifications.post(
            name: UIApplication.didEnterBackgroundNotification,
            object: nil
        )
    }

    func enterForeground() {
        notifications.post(
            name: UIApplication.willEnterForegroundNotification,
            object: nil
        )
    }

    /// The control plane's host in these tests, as avibe.bot is in the App.
    static let controlPlaneHost = "service.example"

    static func session(accountID: String) -> MobileSessionSnapshot {
        func instance(_ id: String, _ url: String) -> MobileInstance {
            let url = URL(string: url)!
            return MobileInstance(
                id: id,
                name: id,
                host: url.host!,
                url: url,
                relationship: "owner",
                ownerEmail: "max@example.com",
                available: true
            )
        }
        return MobileSessionSnapshot(
            account: MobileAccount(id: accountID, email: "max@example.com"),
            instances: [
                instance("instance-1", "https://instance-one.example"),
                instance("instance-2", "https://instance-two.example"),
                instance("instance-custom-port", "https://instance-three.example:8443"),
                instance("instance-unqualified", "https://avibe-direct-test"),
                // Under the control plane's host (`controlPlaneHost`), as an
                // instance is under avibe.bot; and under another domain.
                instance("instance-under-service", "https://team.\(controlPlaneHost)"),
                instance("instance-under-service-2", "https://lab.\(controlPlaneHost)"),
                instance("instance-under-other", "https://app.other.example"),
            ]
        )
    }
}

extension DirectPathTiming {
    /// Patient bounds, and the next attempt a tenth of a second after a
    /// failed one, so that a test of the recovery does not wait seconds.
    static let recovering = DirectPathTiming(
        listenerWaitSeconds: 30,
        rebindSeconds: 10,
        foregroundSeconds: 600,
        retrySeconds: [0.1]
    )
}

/// The public origin in a test: every host resolves to one public address,
/// and every dial hands back a stand-in stream. Shared with the App-level
/// tests.
final class StandInPublicOrigin: DirectHostResolving, DirectPublicDialing, @unchecked Sendable {
    let streams = StandInStreamSource()

    func resolve(_ host: String) async throws -> [DirectResolvedAddress] {
        [DirectResolvedAddress(ipv4: [104, 16, 132, 229])!]
    }

    func dial(_ address: DirectResolvedAddress, port: UInt16) async throws -> any DirectByteStream {
        try await streams.open()
    }
}

/// Account stores that exist only in memory, all kept so a test can look at
/// one after it was rotated away.
@MainActor
private final class InMemoryAccountStores {
    private(set) var created: [WKWebsiteDataStore] = []

    var operations: AccountWebsiteDataStoreOperations {
        AccountWebsiteDataStoreOperations(
            makeDataStore: { [self] _ in
                let store = WKWebsiteDataStore.nonPersistent()
                created.append(store)
                return store
            },
            removeIdentifier: { _ in
                nil
            },
            // Nothing here is a named store on disk.
            listIdentifiers: {
                []
            }
        )
    }
}

/// The account transport, reduced to the session it answers with.
@MainActor
private final class StandInAccountTransport: MobileAuthTransporting {
    var storeIdentifier = UUID()
    var session: MobileSessionSnapshot?

    func requestOTP(email: String) async throws -> Int {
        0
    }

    func verifyOTP(
        email: String,
        code: String
    ) async throws -> MobileOTPVerificationDiscovery {
        throw MobileAccountError.network
    }

    func signInWithPassword(
        email: String,
        password: String
    ) async throws -> MobilePasswordSignInDiscovery {
        throw MobileAccountError.network
    }

    func fetchSession() async throws -> MobileSessionDiscovery? {
        session.map(MobileSessionDiscovery.signedIn)
    }

    func signInMethods() async -> MobileSignInMethods? {
        MobileSignInMethods(providers: [], passkey: false)
    }

    func providerStart(
        provider: MobileSignInProvider,
        challenge: String,
        state: String
    ) async throws -> MobileProviderStart {
        throw MobileAccountError.network
    }

    func providerExchange(
        transactionID: String,
        code: String,
        verifier: String
    ) async throws -> MobileProviderExchange {
        throw MobileAccountError.network
    }

    func appleExchange(
        transactionID: String,
        identityToken: String,
        authorizationCode: String,
        verifier: String
    ) async throws -> MobileProviderExchange {
        throw MobileAccountError.network
    }

    func passkeyChallenge() async throws -> MobilePasskeyChallenge {
        throw MobileAccountError.passkeyUnavailable
    }

    func verifySecondFactor(
        _ proof: MobileSecondFactorProof
    ) async throws -> MobileSessionDiscovery {
        throw MobileAccountError.network
    }

    func primaryPasskeyStart() async throws -> MobilePrimaryPasskeyStart {
        throw MobileAccountError.providerUnavailable
    }

    func primaryPasskeyVerify(
        flow: String,
        response: [String: Any]
    ) async throws {
        throw MobileAccountError.network
    }

    func primaryPasskeyCancel(flow: String) async {}

    func logout() async throws {}

    func pushManagementRequest(
        _ request: PushManagementRequest
    ) async throws -> PushManagementResponse {
        if let pushManagementHold {
            isHoldingPushManagement = true
            await pushManagementHold.wait()
            isHoldingPushManagement = false
        }
        return PushManagementResponse(statusCode: 200, body: [:])
    }

    func cancelAll() async {}

    func invalidate() -> WebsiteDataStoreReleaseBarrier? {
        nil
    }

    private var pushManagementHold: Hold?
    private(set) var isHoldingPushManagement = false

    /// The next push management request waits until the returned hold is
    /// resumed.
    func holdPushManagement() -> Hold {
        let hold = Hold()
        pushManagementHold = hold
        return hold
    }

    @MainActor
    final class Hold {
        private var continuation: CheckedContinuation<Void, Never>?
        private var resumed = false

        func wait() async {
            guard !resumed else {
                return
            }
            await withCheckedContinuation { continuation = $0 }
        }

        func resume() {
            resumed = true
            continuation?.resume()
            continuation = nil
        }
    }
}

/// Counts every call of WebKit's `proxyConfigurations` setter in this
/// process, on any store, from the first time it is asked. It replaces the
/// setter's implementation with one that counts and then calls the original,
/// so it sees a write wherever it comes from, including one that sets the
/// value the store already had, and on stores made later. Shared with the
/// App-level tests.
enum ProxyConfigurationWrites {
    struct SetterNotFound: Error {}
    private struct Entry {
        let store: ObjectIdentifier
        let allowFailover: [Bool]
    }

    private static let lock = NSLock()
    private static var calls = 0
    private static var history: [Entry] = []
    private static let installed: Bool = {
        let selector = NSSelectorFromString("setProxyConfigurations:")
        guard
            let method = class_getInstanceMethod(
                WKWebsiteDataStore.self,
                selector
            )
        else {
            return false
        }
        typealias Setter = @convention(c) (AnyObject, Selector, AnyObject?) -> Void
        let original = unsafeBitCast(
            method_getImplementation(method),
            to: Setter.self
        )
        let counting: @convention(block) (AnyObject, AnyObject?) -> Void = {
            store, configurations in
            original(store, selector, configurations)
            let allowFailover: [Bool]
            if Thread.isMainThread {
                allowFailover = MainActor.assumeIsolated {
                    (store as? WKWebsiteDataStore)?.proxyConfigurations.map(\.allowFailover) ?? []
                }
            } else {
                allowFailover = []
            }
            lock.withLock {
                calls += 1
                history.append(Entry(store: ObjectIdentifier(store), allowFailover: allowFailover))
            }
        }
        method_setImplementation(method, imp_implementationWithBlock(counting))
        return true
    }()

    /// The calls so far. Throws if the setter cannot be found, so a count
    /// that cannot see is never read as "no writes".
    static func count() throws -> Int {
        guard installed else {
            throw SetterNotFound()
        }
        return lock.withLock { calls }
    }

    /// Recorded `allowFailover` vectors written to `store` since `baseline`
    /// (as returned by `count()`).
    static func allowFailoverWrites(for store: WKWebsiteDataStore, since baseline: Int) throws -> [[Bool]] {
        guard installed else {
            throw SetterNotFound()
        }
        let target = ObjectIdentifier(store)
        return lock.withLock {
            history.dropFirst(min(baseline, history.count))
                .filter { $0.store == target }
                .map(\.allowFailover)
        }
    }
}

/// A direct transport the test speaks for. Shared with the App-level tests.
final class StandInDirectTransport: DirectTransporting, @unchecked Sendable {
    let streams = StandInStreamSource()
    let openedTags = Recorder<DirectStreamTag>()
    @MainActor private(set) var selections: [DirectTarget] = []
    @MainActor private(set) var deselectCount = 0
    @MainActor private(set) var failedTags: [DirectStreamTag] = []
    @MainActor private var reporters: [Int: @MainActor (DirectPathReport) -> Void] = [:]
    /// Optional hook invoked synchronously inside `select(_:report:)`.
    @MainActor var onSelect: (@MainActor (DirectTarget, @escaping @MainActor (DirectPathReport) -> Void) -> Void)?
    /// The kind of path the stand-in says its connection runs on.
    @MainActor var currentPath: DirectPathKind?
    /// That path's class and round-trip time, as the transport reads them.
    @MainActor var selectedPath: DirectSelectedPath?
    /// How often the stand-in says it checked its path again.
    @MainActor var counts = DirectPathCounts.zero
    /// The mark the stand-in gives the path it has selected
    /// (`DirectPathMark`); nil as a transport that cannot watch.
    @MainActor var pathMark: DirectPathMark? = DirectPathMark(connection: 1, moves: 0)

    /// As the transport reads it: the selected path with its mark, whatever
    /// `currentPath` this stand-in has reported to the controller.
    @MainActor
    var markedPath: DirectMarkedPath? {
        guard let pathMark, let selectedPath else {
            return nil
        }
        return DirectMarkedPath(mark: pathMark, path: selectedPath)
    }

    @MainActor
    var pathDiagnostics: DirectPathDiagnostics {
        DirectPathDiagnostics(current: currentPath, attempts: [], selected: selectedPath)
    }

    @MainActor
    var pathCounts: DirectPathCounts {
        counts
    }

    @MainActor
    func select(
        _ target: DirectTarget,
        report: @escaping @MainActor (DirectPathReport) -> Void
    ) {
        selections.append(target)
        reporters[target.selection] = report
        onSelect?(target, report)
    }

    /// As the protocol says: stop, and close every stream.
    @MainActor
    func deselect() {
        deselectCount += 1
        for stream in streams.opened {
            stream.cancel()
        }
    }

    @MainActor
    func pathDidFail(for tag: DirectStreamTag) {
        failedTags.append(tag)
    }

    /// Whether the stand-in says its usable path reads ahead of the yes,
    /// how often the controller began and ended that, and what the stand-in
    /// does when it is begun (the transport reports the path usable there).
    @MainActor var readsAheadNow = false
    @MainActor private(set) var readAheadBegun = 0
    @MainActor private(set) var readAheadEnded = 0
    @MainActor var onBeginReadingAhead: (@MainActor () -> Void)?

    @MainActor
    var readsAhead: Bool {
        readsAheadNow
    }

    @MainActor
    func beginReadingAhead() {
        readAheadBegun += 1
        readsAheadNow = true
        onBeginReadingAhead?()
    }

    @MainActor
    func endReadingAhead() {
        readAheadEnded += 1
        readsAheadNow = false
    }

    /// Whether the stand-in says a connection waits for the remembered
    /// path, how many connections asked, and the ones that wait.
    @MainActor var waitsForRememberedPathNow = false
    @MainActor private(set) var rememberedPathAsked = 0
    @MainActor private var rememberedPathWaiters: [CheckedContinuation<Bool, Never>] = []

    @MainActor
    var waitsForRememberedPath: Bool {
        waitsForRememberedPathNow
    }

    @MainActor
    func rememberedPathDecided() async -> Bool {
        rememberedPathAsked += 1
        guard waitsForRememberedPathNow else {
            return true
        }
        return await withCheckedContinuation { (waiter: CheckedContinuation<Bool, Never>) in
            rememberedPathWaiters.append(waiter)
        }
    }

    /// The wait ends, as in the transport at one place: every waiting
    /// connection is let go once.
    @MainActor
    func endRememberedPathWait(inForeground: Bool = true) {
        waitsForRememberedPathNow = false
        let waiting = rememberedPathWaiters
        rememberedPathWaiters = []
        for waiter in waiting {
            waiter.resume(returning: inForeground)
        }
    }

    /// How often the controller asked for a probe of a waiting path.
    @MainActor private(set) var waitingProbes = 0

    @MainActor
    func probeWaitingPath() {
        waitingProbes += 1
    }

    func openStream(for tag: DirectStreamTag) async throws -> any DirectByteStream {
        openedTags.record(tag)
        return try await streams.open()
    }

    /// The transport reports about a target it was given, whether or not
    /// that target is still the selected one.
    @MainActor
    func report(_ report: DirectPathReport, for target: DirectTarget) {
        reporters[target.selection]?(report)
    }
}

// Apart from the tests above, so that tests added among them by another
// change meet this one nowhere.
extension DirectPathControllerTests {
    // MARK: The account of path use

    /// A connection is counted once, when the listener says what became of
    /// it, under the path its plan was made on as that path was named
    /// then, and for its own instance; a hand-over under the path in use.
    @MainActor
    func testConnectionsAndHandOversAreCountedOnceUnderThePathOfTheirOwnMoment() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let authority = try XCTUnwrap(DirectAuthority(host: one))
        let store = harness.websiteDataStore.identifier
        let scope = DirectPathUse.Scope(store: store, host: one)

        // Through the relay: two connections raced, one each way, and a
        // hand-over refused for another document.
        harness.transport.currentPath = .relay
        harness.transport.selectedPath = DirectSelectedPath(kind: .relay, local: nil, rttMs: 120)
        harness.transport.report(.usable(generation: "g1"), for: target)
        let lost = try XCTUnwrap(harness.controller.plan(for: authority))
        lost.recordRace?(DirectRaceRecord(
            direct: .cancelled, publicOrigin: .ready(80), winner: .publicOrigin, path: .relay, sticky: false
        ))
        lost.connectionSettled?(.publicOrigin)
        // A race that ended and was planned again is not a connection: its
        // record is kept for diagnosis and nothing is counted for it.
        let fenced = try XCTUnwrap(harness.controller.plan(for: authority))
        fenced.recordRace?(DirectRaceRecord(
            direct: .ready(5), publicOrigin: .cancelled, winner: .direct, path: .relay, sticky: false
        ))
        let won = try XCTUnwrap(harness.controller.plan(for: authority))
        won.recordRace?(DirectRaceRecord(
            direct: .ready(120), publicOrigin: .cancelled, winner: .direct, path: .relay, sticky: false
        ))
        won.connectionSettled?(.direct)
        try await eventually { harness.status("instance-1").races.count == 3 }
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        var answered: DirectHandoverOutcome?
        harness.controller.handover(for: harness.origin("instance-1"), other: .child) { answered = $0 }
        XCTAssertEqual(answered, .skipped(.otherDocuments))
        // And recorded by itself, with what refused it and the path present
        // when it was asked, for this instance's next request only.
        let asked = harness.pathUse.pendingHandovers(for: scope)
        XCTAssertEqual(asked.json.count, 1)
        let record = try XCTUnwrap(asked.json.first)
        XCTAssertTrue(record.hasPrefix(#"{"age_s":0,"ms":"#), record)
        XCTAssertTrue(
            record.hasSuffix(#","refused":"other_documents","other":"child","closed":0,"kept":0,"path":"relay"}"#),
            record
        )
        XCTAssertEqual(harness.pathUse.pendingHandovers(for: DirectPathUse.Scope(store: store, host: two)).json, [])

        // On a LAN address: the plan is named `lan` when it is made. Its
        // connection is settled after the path's class is no longer
        // readable, and is still counted as `lan`.
        harness.transport.selectedPath = DirectSelectedPath(kind: .ipv4, local: true, rttMs: 4)
        harness.transport.report(.pathChanged(.ipv4), for: target)
        let local = try XCTUnwrap(harness.controller.plan(for: authority))
        harness.transport.selectedPath = nil
        local.recordRace?(DirectRaceRecord(
            direct: .ready(9), publicOrigin: .none, winner: .direct, path: .ipv4, sticky: true
        ))
        local.connectionSettled?(.direct)
        // A plan made while the address's class is not known is never
        // called LAN.
        let unread = try XCTUnwrap(harness.controller.plan(for: authority))
        unread.recordRace?(DirectRaceRecord(
            direct: .ready(30), publicOrigin: .none, winner: .direct, path: .ipv4, sticky: true
        ))
        unread.connectionSettled?(.direct)

        // Nothing is reported while the minute is counting.
        XCTAssertEqual(harness.pathUse.pending(for: scope), [])
        harness.pathUseClock.now += 60
        let reports = harness.pathUse.pending(for: scope)
        XCTAssertEqual(reports.map(\.path), [.lan, .punched, .relay])
        func entry(_ index: Int) throws -> [String: Any] {
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data(reports[index].json.utf8)) as? [String: Any])
        }
        let lan = try entry(0)
        XCTAssertEqual(lan["direct"] as? Int, 1)
        XCTAssertEqual(lan["sticky"] as? Int, 1)
        XCTAssertEqual(lan["direct_ms"] as? Int, 9)
        XCTAssertEqual(try entry(1)["direct"] as? Int, 1)
        let relay = try entry(2)
        XCTAssertEqual(relay["raced"] as? Int, 2)
        XCTAssertEqual(relay["direct"] as? Int, 1)
        XCTAssertEqual(relay["tunnel"] as? Int, 1)
        XCTAssertEqual(relay["direct_won"] as? Int, 1)
        XCTAssertEqual(relay["tunnel_won"] as? Int, 1)
        XCTAssertEqual(relay["direct_ms"] as? Int, 120)
        XCTAssertEqual(relay["tunnel_ms"] as? Int, 80)
        XCTAssertEqual(relay["handover_asked"] as? Int, 1)
        XCTAssertEqual(relay["handover_refused"] as? Int, 1)
        XCTAssertEqual(relay["handover_rule"] as? String, "other_documents")
        XCTAssertEqual(relay["tunnel_only"] as? Int, 0)
        XCTAssertEqual(relay["strict"] as? Int, 0)
        // Another instance's request carries none of it, and an account
        // change drops what was not sent.
        XCTAssertEqual(harness.pathUse.pending(for: DirectPathUse.Scope(store: store, host: two)), [])
        harness.controller.accountWillChange()
        XCTAssertEqual(harness.pathUse.pending(for: scope), [])
        XCTAssertEqual(harness.pathUse.pendingHandovers(for: scope).json, [])
    }
}

extension DirectPathControllerTests {
    // MARK: A measurement's link

    /// 「线路测速」 measures the path in use through `measurementLink`: there
    /// only under the conditions a plan's direct candidate has, labelled by
    /// the path the transport reads as selected at that moment, and current
    /// only while the transport's mark of that path is the same. Taking it,
    /// and opening a stream over it, makes no plan and reports nothing to
    /// the transport.
    @MainActor
    func testAMeasurementsLinkIsTheAdmittedPathAndIsCurrentOnlyWhileNothingChanged() async throws {
        let harness = try Harness(test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let one = harness.origin("instance-1").url
        let two = harness.origin("instance-2").url
        let relay = DirectSelectedPath(kind: .relay, local: nil, rttMs: 120, relayRegion: "euc1")

        // No usable path: nothing to measure but the tunnel, whatever the
        // transport could read.
        harness.transport.selectedPath = relay
        XCTAssertNil(harness.controller.measurementLink(forInstanceURL: one))

        harness.transport.currentPath = .relay
        harness.transport.report(.usable(generation: "g1"), for: target)
        let relayed = try XCTUnwrap(harness.controller.measurementLink(forInstanceURL: one))
        XCTAssertEqual(relayed.authority.host, harness.origin("instance-1").host)
        XCTAssertEqual(relayed.kind, .relay)
        XCTAssertNil(relayed.local)
        XCTAssertEqual(relayed.relayRegion, "euc1")
        XCTAssertTrue(relayed.isCurrent())
        // Another instance than the selected one has no link, and an
        // address that is not an instance's has none.
        XCTAssertNil(harness.controller.measurementLink(forInstanceURL: two))
        XCTAssertNil(
            harness.controller.measurementLink(forInstanceURL: try XCTUnwrap(URL(string: "http://127.0.0.1:8080")))
        )

        // A stream over it is the transport's, under the tag a plan would
        // have. Nothing else is asked of the transport, then or later.
        _ = try await relayed.open()
        XCTAssertEqual(harness.transport.openedTags.values.count, 1)
        XCTAssertEqual(harness.transport.openedTags.values.first?.target, target)
        XCTAssertEqual(harness.transport.openedTags.values.first?.rendezvousGeneration, "g1")
        XCTAssertTrue(harness.transport.failedTags.isEmpty)
        XCTAssertEqual(harness.status("instance-1").closure, 0)
        XCTAssertTrue(relayed.isCurrent())

        // The connection moves to an address. The transport has read it,
        // and this controller has not been told yet: it still says relay.
        harness.transport.selectedPath = DirectSelectedPath(kind: .ipv6, local: false, rttMs: 30)
        harness.transport.pathMark = DirectPathMark(connection: 1, moves: 1)
        XCTAssertEqual(harness.status("instance-1").path, .relay)
        // The link taken before the move is no longer the one measured,
        XCTAssertFalse(relayed.isCurrent())
        // and one taken now is labelled as the path the mark is of: an
        // address across networks, with no relay's region.
        let early = try XCTUnwrap(harness.controller.measurementLink(forInstanceURL: one))
        XCTAssertEqual(early.kind, .ipv6)
        XCTAssertEqual(early.local, false)
        XCTAssertNil(early.relayRegion)
        XCTAssertTrue(early.isCurrent())
        // The news of that same move reaches the controller. It is no
        // second move: the link is still the one being measured.
        harness.transport.currentPath = .ipv6
        harness.transport.report(.pathChanged(.ipv6), for: target)
        XCTAssertEqual(harness.status("instance-1").path, .ipv6)
        XCTAssertTrue(early.isCurrent())

        // Another path of the same kind: another address, on the same
        // network this time. This controller is told nothing at all.
        harness.transport.selectedPath = DirectSelectedPath(kind: .ipv6, local: true, rttMs: 4)
        harness.transport.pathMark = DirectPathMark(connection: 1, moves: 2)
        XCTAssertFalse(early.isCurrent())
        let moved = try XCTUnwrap(harness.controller.measurementLink(forInstanceURL: one))
        XCTAssertEqual(moved.kind, .ipv6)
        XCTAssertEqual(moved.local, true)
        XCTAssertTrue(moved.isCurrent())
        // Another connection of the transport's, or none it can mark.
        harness.transport.pathMark = DirectPathMark(connection: 2, moves: 2)
        XCTAssertFalse(moved.isCurrent())
        harness.transport.pathMark = nil
        XCTAssertNil(harness.controller.measurementLink(forInstanceURL: one))
        XCTAssertFalse(moved.isCurrent())
        harness.transport.pathMark = DirectPathMark(connection: 2, moves: 2)
        let direct = try XCTUnwrap(harness.controller.measurementLink(forInstanceURL: one))

        // Being checked again, lost, in the background, or another
        // selection: no link, and one taken before is no longer current.
        XCTAssertTrue(direct.isCurrent())
        harness.transport.report(.verifying, for: target)
        XCTAssertFalse(direct.isCurrent())
        XCTAssertNil(harness.controller.measurementLink(forInstanceURL: one))
        harness.transport.report(.usable(generation: "g1"), for: target)
        let recovered = try XCTUnwrap(harness.controller.measurementLink(forInstanceURL: one))
        XCTAssertTrue(recovered.isCurrent())
        XCTAssertFalse(direct.isCurrent())
        harness.transport.report(.lost(.idle), for: target)
        XCTAssertFalse(recovered.isCurrent())
        XCTAssertNil(harness.controller.measurementLink(forInstanceURL: one))
        // Nothing of all this told the transport a path had failed.
        XCTAssertTrue(harness.transport.failedTags.isEmpty)
        XCTAssertEqual(harness.transport.openedTags.values.count, 1)
    }

    /// A non-selection-keeping exclusive operation never invokes the callback,
    /// and back-to-back selection-keeping operations do not publish duplicate
    /// `direct` changes once preference has already been recomputed.
    @MainActor
    func testNonSelectionKeepingOperationDoesNotInvokeCallbackAndQuickOperationsDoNotDoublePublish()
        async throws
    {
        let harness = try Harness(test: self)
        try await harness.signIn()
        // `bootstrap()` is a non-selection-keeping exclusive operation.
        XCTAssertEqual(harness.selectionKeepingOperationEnds, 0)

        try await harness.select("instance-1")
        let target = try XCTUnwrap(harness.transport.selections.last)
        let announcementsBefore = harness.announcements
        let sequenceBefore = harness.status("instance-1").sequence

        // Another non-selection-keeping exclusive operation: callback must not run.
        harness.coordinator.activateAccountSurface()
        let nonKeeping = Task { @MainActor in
            _ = try await harness.coordinator.verifySecondFactor(
                method: .totp,
                code: "123456"
            )
        }
        _ = await nonKeeping.result
        harness.coordinator.deactivateAccountSurface()
        XCTAssertEqual(harness.selectionKeepingOperationEnds, 0)
        XCTAssertEqual(harness.announcements, announcementsBefore)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)

        // Selection-keeping operation overlaps `.usable`: ending it publishes once.
        let hold = harness.account.holdPushManagement()
        defer { hold.resume() }
        let firstOp = Task { @MainActor in
            _ = try await harness.coordinator.pushManagementRequest(
                PushManagementRequest(
                    method: "PATCH",
                    path: "/api/push/1",
                    headers: [:],
                    body: nil
                )
            )
        }
        try await eventually { harness.account.isHoldingPushManagement }
        XCTAssertTrue(harness.coordinator.isHeldBySelectionKeepingOperation)

        harness.transport.currentPath = .ipv4
        harness.transport.report(.usable(generation: "g1"), for: target)
        XCTAssertEqual(harness.status("instance-1").preferred, .tunnel)
        XCTAssertEqual(harness.announcements, announcementsBefore)

        hold.resume()
        try await firstOp.value
        XCTAssertEqual(harness.selectionKeepingOperationEnds, 1)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        XCTAssertEqual(harness.status("instance-1").path, .ipv4)
        XCTAssertEqual(harness.status("instance-1").sequence, sequenceBefore + 1)
        XCTAssertEqual(harness.announcements, announcementsBefore + 1)

        // Two quick back-to-back selection-keeping operations must not publish again.
        _ = try await harness.coordinator.pushManagementRequest(
            PushManagementRequest(
                method: "PATCH",
                path: "/api/push/2",
                headers: [:],
                body: nil
            )
        )
        _ = try await harness.coordinator.pushManagementRequest(
            PushManagementRequest(
                method: "PATCH",
                path: "/api/push/3",
                headers: [:],
                body: nil
            )
        )
        XCTAssertEqual(harness.selectionKeepingOperationEnds, 3)
        XCTAssertEqual(harness.announcements, announcementsBefore + 1)
        XCTAssertEqual(harness.status("instance-1").sequence, sequenceBefore + 1)
        XCTAssertEqual(harness.status("instance-1").preferred, .direct)
        XCTAssertEqual(harness.status("instance-1").path, .ipv4)
    }
}

private extension Harness {
    /// Returns to the foreground and yields on `@MainActor` only until the
    /// bounded fail-over hold timer has registered on `probationTime`, while
    /// the real re-bind is still in flight (`.rebinding` / `isResuming`).
    /// Retries if a fast loopback bind settled before the timer task ran.
    func enterForegroundWhileRebinding(
        beforeReturn: (() throws -> Void)? = nil
    ) async throws -> Recorder<DirectPathStatus?> {
        let lifecycle = try await listener().lifecycle
        for _ in 1...5 {
            try beforeReturn?()
            enterForeground()
            let held = requestStatus("instance-1")
            // `foregroundFailoverHoldWake` is queued on `@MainActor` ahead of
            // any off-actor re-bind completion; yielding lets it register on
            // `probationTime` in microseconds while the socket is still
            // re-binding.
            for _ in 0..<20 where probationTime.sleeping == 0 && controller.listenerState == .rebinding {
                switch lifecycle.phase {
                case .binding(_, true), .verifying(_, true):
                    _ = lifecycle.beginClose()
                default:
                    break
                }
                await Task.yield()
            }
            if controller.listenerState == .rebinding, held.values.isEmpty, probationTime.sleeping > 0 {
                return held
            }
            enterBackground()
            let closed = ContinuousClock.now.advanced(by: .seconds(10))
            while controller.listenerState != .closedForBackground, ContinuousClock.now < closed {
                try await Task.sleep(for: .milliseconds(20))
            }
        }
        XCTFail("The return's bind finished before the fail-over hold was observed: \(lifecycle.phase)")
        throw DirectTestTimeout()
    }
}

extension DirectPathControllerTests {
    // MARK: Foreground fail-over hold while re-binding

    /// On a return to the foreground while the real listener is re-binding,
    /// automatic hosts keep `allowFailover == false` until `finishResume()`
    /// runs after the re-bind completes (both when the background left
    /// fail-over off and when a background App request had reopened it).
    @MainActor
    func testForegroundReturnHoldsFailoverOffWhileRebindingAndRestoresItAfterRebind() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0
            ),
            test: self
        )
        try await harness.signIn()
        let initialBaseline = try ProxyConfigurationWrites.count()
        try await harness.select("instance-1")
        let dataStore = harness.websiteDataStore.dataStore
        let storeID = harness.websiteDataStore.identifier
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])

        harness.enterBackground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: initialBaseline),
            [[true], [false]]
        )
        try await eventually { harness.controller.listenerState == .closedForBackground }

        var returnBaseline = 0
        let heldStatus = try await harness.enterForegroundWhileRebinding {
            returnBaseline = try ProxyConfigurationWrites.count()
        }
        XCTAssertEqual(heldStatus.values, [], "status stays held while isResuming")
        XCTAssertEqual(harness.controller.listenerState, .rebinding)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertFalse(harness.controller.routeOwner.allowsFailover(one, store: storeID))
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: returnBaseline),
            []
        )

        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertTrue(harness.controller.routeOwner.allowsFailover(one, store: storeID))
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: returnBaseline),
            [[true]]
        )
        // Warm automatic return detaches `heldStatus` until direct preference
        // or the remaining 1 s deadline; failover is already restored.
        try await harness.settleWarmReturnHeldStatusIfWaiting(heldStatus)
        try await eventually { heldStatus.values.count == 1 }
        XCTAssertEqual(harness.probationTime.sleeping, 0)
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: returnBaseline),
            [[true]]
        )

        // When a background App request reopened fail-over during the stay,
        // the foreground return explicitly writes `allowFailover == false`
        // while re-binding and restores `true` once the re-bind completes.
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        var reopenedBaseline = 0
        let held2 = try await harness.enterForegroundWhileRebinding {
            reopenedBaseline = try ProxyConfigurationWrites.count()
            harness.controller.beginAppRequest()()
            XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        }
        XCTAssertEqual(held2.values, [])
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: reopenedBaseline),
            [[true], [false]]
        )

        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        try await harness.settleWarmReturnHeldStatusIfWaiting(held2)
        try await eventually { held2.values.count == 1 }
        XCTAssertEqual(harness.probationTime.sleeping, 0)
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: reopenedBaseline),
            [[true], [false], [true]]
        )
    }

    /// When a foreground re-bind fails, `loadGate` and `nativeRoute` stay held
    /// during the unheard-failure window while the route still carries
    /// `allowFailover == false`; once the failure is heard, `finishResume()`
    /// restores `allowFailover == true` and opens the gate so the page and
    /// native device channel can load.
    @MainActor
    func testForegroundReturnRestoresFailoverWhenRebindFails() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                retrySeconds: [600],
                backgroundRouteSettleSeconds: 0
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let storeID = harness.websiteDataStore.identifier

        harness.enterBackground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let (_, held) = try await harness.enterForegroundFailingItsBind(
            binding: DirectListenerFailureCause(.waiting, code: ENETDOWN),
            ready: DirectListenerFailureCause(.socket, code: ENETDOWN)
        )
        // Unheard failure window: route still has allowFailover == false, so
        // both WebKit loads and nativeRoute stay held until finishResume().
        XCTAssertEqual(held.values, [])
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .held)
        XCTAssertEqual(harness.controller.nativeRoute(forInstanceURL: runtime.instance.url), .unavailable)

        try await eventually { held.values.count == 1 }
        XCTAssertEqual(harness.controller.listenerState, .failed)
        XCTAssertEqual(harness.probationTime.sleeping, 0)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertTrue(harness.controller.routeOwner.allowsFailover(one, store: storeID))
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
        if case .listener(_, let allowsFailover) = harness.controller.nativeRoute(
            forInstanceURL: runtime.instance.url
        ) {
            XCTAssertTrue(allowsFailover)
        } else {
            XCTFail("Expected .listener route after non-foreign rebind failure")
        }

        // The 1 s bounded hold timer also releases `.held` for an unheard
        // failure (while a strict host stays `.held` and `allowFailover == false`).
        let strictURL = try XCTUnwrap(URL(string: "https://\(two)"))
        let timed = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                retrySeconds: [600],
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await timed.signIn()
        timed.controller.setDirectOnly(true, forInstanceURL: strictURL)
        try await timed.select("instance-2")
        try await timed.select("instance-1")
        let automaticRuntime = try XCTUnwrap(timed.lastOpened)
        timed.enterBackground()
        try await eventually { timed.controller.listenerState == .closedForBackground }

        // Register the bounded hold timer first while re-binding, then record
        // an unheard non-foreign failure on the lifecycle and advance the
        // virtual clock BEFORE `rebindDidComplete` settles the failure.
        let timedLifecycle = try await timed.listener().lifecycle
        var timedHeld: Recorder<DirectPathStatus?>?
        for _ in 1...5 {
            let heldAttempt = try await timed.enterForegroundWhileRebinding()
            let rejectDeadline = ContinuousClock.now.advanced(by: .seconds(5))
            var rejected = false
            watching: while ContinuousClock.now < rejectDeadline {
                switch timedLifecycle.phase {
                case .binding(let generation, true), .verifying(let generation, true):
                    if timedLifecycle.reject(generation, DirectListenerFailureCause(.waiting, code: ENETDOWN)) {
                        rejected = true
                        break watching
                    }
                case .serving, .stopped:
                    break watching
                default:
                    await Task.yield()
                }
            }
            if rejected, heldAttempt.values.isEmpty, timed.probationTime.sleeping == 1 {
                timedHeld = heldAttempt
                break
            }
            timed.enterBackground()
            try await eventually { timed.controller.listenerState == .closedForBackground }
        }
        let unheardHeld = try XCTUnwrap(timedHeld, "bind finished before the hold was observed")
        XCTAssertEqual(unheardHeld.values, [], "failure must still be unheard before timer fires")
        XCTAssertEqual(timed.probationTime.sleeping, 1, "hold timer must still be armed before advance")
        XCTAssertEqual(timed.controller.loadGate(for: automaticRuntime), .held)
        XCTAssertEqual(timed.controller.loadGate(forInstanceURL: strictURL), .held)

        timed.probationTime.advance(1_000)
        for _ in 0..<20 where timed.controller.loadGate(for: automaticRuntime) != .open {
            await Task.yield()
        }
        XCTAssertEqual(timed.probationTime.sleeping, 0)
        XCTAssertEqual(
            unheardHeld.values,
            [],
            "the 1 s hold timer must release .held before finishResume() hears the failure"
        )
        XCTAssertEqual(timed.controller.loadGate(for: automaticRuntime), .open)
        XCTAssertTrue(timed.controller.routeOwner.allowsFailover(one, store: timed.websiteDataStore.identifier))
        XCTAssertFalse(timed.controller.routeOwner.allowsFailover(two, store: timed.websiteDataStore.identifier))
        XCTAssertEqual(timed.controller.loadGate(forInstanceURL: strictURL), .held)
        try await eventually { unheardHeld.values.count == 1 }
    }

    /// The foreground fail-over hold is bounded by
    /// `DirectPathTiming.foregroundFailoverHoldSeconds` (default 1 s): a hung
    /// re-bind restores fail-over at the exact bound via the deterministic
    /// clock, and a re-bind that finishes first cancels the hold timer so no
    /// second write can occur.
    @MainActor
    func testForegroundFailoverHoldIsBoundedAndCancelledWhenRebindFinishesFirst() async throws {
        XCTAssertEqual(DirectPathTiming.defaultForegroundFailoverHoldSeconds, 1)
        XCTAssertEqual(DirectPathTiming.standard.foregroundFailoverHoldSeconds, 1)

        // Sub-case 1: real re-bind in flight when the 1 s bound expires.
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        let dataStore = harness.websiteDataStore.dataStore
        let lifecycle = try await harness.listener().lifecycle

        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        var baseline = 0
        let heldStatus = try await harness.enterForegroundWhileRebinding {
            baseline = try ProxyConfigurationWrites.count()
        }
        XCTAssertEqual(harness.probationTime.sleeping, 1)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])

        // Keep the current attempt unconfirmed across the two virtual-clock
        // ticks so we observe the exact 999 ms vs 1000 ms boundary while
        // `listenerState == .rebinding`.
        if case .binding(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
        if case .verifying(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
        // 999 ms: still held.
        harness.probationTime.advance(999)
        await Task.yield()
        XCTAssertEqual(harness.probationTime.sleeping, 1)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: baseline),
            []
        )

        if case .binding(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
        if case .verifying(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
        // +1 ms (exact 1000 ms bound): fail-over restored while rebind is still in flight.
        harness.probationTime.advance(1)
        for _ in 0..<20 where harness.currentRoutes.map(\.allowFailover) != [true] {
            if case .binding(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
            if case .verifying(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
            await Task.yield()
        }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(harness.probationTime.sleeping, 0)
        XCTAssertEqual(harness.controller.listenerState, .rebinding, "bind finished before the hold was observed")
        XCTAssertEqual(heldStatus.values, [], "bind finished before the hold was observed")
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: baseline),
            [[true]]
        )
        let writesAfterTimeout = try ProxyConfigurationWrites.count()

        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertEqual(heldStatus.values.count, 1)
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writesAfterTimeout)

        // Sub-case 2: re-bind finishes before the bound -> hold timer is
        // cancelled deterministically (`sleeping == 0`) and advancing the clock
        // past the bound causes no second write.
        let fast = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await fast.signIn()
        try await fast.select("instance-1")
        fast.enterBackground()
        try await eventually { fast.controller.listenerState == .closedForBackground }

        let fastBaseline = try ProxyConfigurationWrites.count()
        fast.enterForeground()
        try await eventually { fast.controller.listenerState == .ready }
        XCTAssertEqual(fast.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(fast.probationTime.sleeping, 0, "hold timer must be cancelled on finishResume")
        let writesAfterFinish = try ProxyConfigurationWrites.count()
        XCTAssertEqual(writesAfterFinish, fastBaseline + 1)

        fast.probationTime.advance(10_000)
        await Task.yield()
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writesAfterFinish)
    }

    /// A strict host (「仅直连和中继」) never allows fail-over at any point
    /// (during the hold, after the bounded timer, or after finish); an
    /// automatic host with no listener or nothing to re-bind settles with
    /// fail-over allowed immediately and arms no hold timer.
    @MainActor
    func testStrictHostNeverAllowsFailoverAndAutomaticHostWithNothingToRebindAllowsImmediately() async throws {
        let strict = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await strict.signIn()
        let url = try XCTUnwrap(URL(string: "https://\(one)"))
        strict.controller.setDirectOnly(true, forInstanceURL: url)
        try await strict.select("instance-1")
        XCTAssertEqual(strict.currentRoutes.map(\.allowFailover), [false])
        let strictWrites = try ProxyConfigurationWrites.count()

        strict.enterBackground()
        try await eventually { strict.controller.listenerState == .closedForBackground }
        _ = try await strict.enterForegroundWhileRebinding()
        strict.probationTime.advance(10_000)
        try await eventually { strict.probationTime.sleeping == 0 }
        XCTAssertEqual(strict.currentRoutes.map(\.allowFailover), [false])
        try await eventually { strict.controller.listenerState == .ready }
        XCTAssertEqual(strict.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(try ProxyConfigurationWrites.count(), strictWrites)

        // Automatic host with no listener: foreground return does not hold.
        let noListener = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 10
            ),
            test: self
        )
        try await noListener.signIn()
        noListener.enterBackground()
        noListener.enterForeground()
        XCTAssertEqual(noListener.probationTime.sleeping, 0)
        XCTAssertEqual(noListener.requestStatus("instance-1").values.count, 1)
        try await noListener.select("instance-1")
        XCTAssertEqual(noListener.currentRoutes.map(\.allowFailover), [true])

        // Automatic host already routed when there is nothing to re-bind:
        // fail-over becomes true synchronously on foreground return.
        let nothingToRebind = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 10
            ),
            test: self
        )
        try await nothingToRebind.signIn()
        try await nothingToRebind.select("instance-1")
        nothingToRebind.enterBackground()
        XCTAssertEqual(nothingToRebind.currentRoutes.map(\.allowFailover), [false])
        try await eventually { nothingToRebind.controller.listenerState == .closedForBackground }
        try await nothingToRebind.listener().stop()
        XCTAssertEqual(nothingToRebind.controller.listenerState, .none)
        nothingToRebind.enterForeground()
        XCTAssertEqual(nothingToRebind.probationTime.sleeping, 0)
        XCTAssertEqual(nothingToRebind.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(nothingToRebind.requestStatus("instance-1").values.count, 1)
    }

    /// Re-entering the background while the foreground fail-over hold is
    /// active cancels the bounded hold timer so the background rule wins
    /// (`allowFailover == false`) with no stale write afterwards.
    @MainActor
    func testBackgroundDuringForegroundFailoverHoldCancelsTimerAndKeepsFailoverOff() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        let dataStore = harness.websiteDataStore.dataStore

        harness.enterBackground()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        try await eventually { harness.controller.listenerState == .closedForBackground }

        var baseline = 0
        _ = try await harness.enterForegroundWhileRebinding {
            baseline = try ProxyConfigurationWrites.count()
        }
        XCTAssertEqual(harness.probationTime.sleeping, 1)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])

        harness.enterBackground()
        XCTAssertEqual(harness.probationTime.sleeping, 0, "background must cancel the foreground hold timer")
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])

        harness.probationTime.advance(10_000)
        await Task.yield()
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: baseline), [])

        try await eventually { harness.controller.listenerState == .closedForBackground }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: baseline), [])
    }

    /// `accountWillChange()` during the foreground fail-over hold cancels the
    /// timer and never writes to the old store, whereas `runtimeDidStop()` on
    /// the same store preserves the 1 s bound so fail-over is still restored
    /// on time if the re-bind remains in flight.
    @MainActor
    func testAccountOrSelectionChangeDuringForegroundFailoverHoldDoesNotWriteOldStore() async throws {
        // Sub-case 1: `accountWillChange()` called directly mid-hold cancels
        // the timer and bumps `accountEpoch`, and store rotation leaves the
        // old store completely untouched even past the bound and after rebind.
        let accountHarness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await accountHarness.signIn()
        try await accountHarness.select("instance-1")
        let oldStore = accountHarness.websiteDataStore.dataStore

        accountHarness.enterBackground()
        try await eventually { accountHarness.controller.listenerState == .closedForBackground }

        var baseline = 0
        _ = try await accountHarness.enterForegroundWhileRebinding {
            baseline = try ProxyConfigurationWrites.count()
        }
        XCTAssertEqual(accountHarness.probationTime.sleeping, 1)
        XCTAssertEqual(oldStore.proxyConfigurations.map(\.allowFailover), [false])

        // Exercise `accountWillChange()` directly (not only `runtimeDidStop`)
        // before rotating the store.
        accountHarness.controller.accountWillChange()
        XCTAssertEqual(accountHarness.probationTime.sleeping, 0, "accountWillChange must cancel hold timer")
        XCTAssertEqual(try ProxyConfigurationWrites.allowFailoverWrites(for: oldStore, since: baseline), [])
        XCTAssertEqual(oldStore.proxyConfigurations.map(\.allowFailover), [false])

        await accountHarness.websiteDataStore.rotate()
        XCTAssertFalse(accountHarness.websiteDataStore.dataStore === oldStore)
        accountHarness.probationTime.advance(10_000)
        await Task.yield()

        try await eventually { accountHarness.controller.listenerState == .ready }
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: oldStore, since: baseline),
            []
        )
        XCTAssertEqual(oldStore.proxyConfigurations.map(\.allowFailover), [false])

        // Sub-case 2: `runtimeDidStop()` mid-hold on the same store does NOT
        // drop the 1 s bound: advancing the clock to the bound restores
        // fail-over on the current store even while the re-bind is still held.
        let selectionHarness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await selectionHarness.signIn()
        try await selectionHarness.select("instance-1")
        let sameStore = selectionHarness.websiteDataStore.dataStore
        let selectionLifecycle = try await selectionHarness.listener().lifecycle

        selectionHarness.enterBackground()
        try await eventually { selectionHarness.controller.listenerState == .closedForBackground }

        var selectionBaseline = 0
        _ = try await selectionHarness.enterForegroundWhileRebinding {
            selectionBaseline = try ProxyConfigurationWrites.count()
        }
        XCTAssertEqual(selectionHarness.probationTime.sleeping, 1)
        selectionHarness.controller.runtimeDidStop()
        XCTAssertEqual(selectionHarness.probationTime.sleeping, 1, "bounded timer must remain armed across runtimeDidStop")
        XCTAssertEqual(sameStore.proxyConfigurations.map(\.allowFailover), [false])

        if case .binding(_, true) = selectionLifecycle.phase { _ = selectionLifecycle.beginClose() }
        if case .verifying(_, true) = selectionLifecycle.phase { _ = selectionLifecycle.beginClose() }
        selectionHarness.probationTime.advance(1_000)
        for _ in 0..<20 where sameStore.proxyConfigurations.map(\.allowFailover) != [true] {
            if case .binding(_, true) = selectionLifecycle.phase { _ = selectionLifecycle.beginClose() }
            if case .verifying(_, true) = selectionLifecycle.phase { _ = selectionLifecycle.beginClose() }
            await Task.yield()
        }
        XCTAssertEqual(sameStore.proxyConfigurations.map(\.allowFailover), [true])
        XCTAssertEqual(selectionHarness.probationTime.sleeping, 0)
        XCTAssertEqual(selectionHarness.controller.listenerState, .rebinding, "bind finished before the hold was observed")
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: sameStore, since: selectionBaseline),
            [[true]]
        )
        let writesAfterBound = try ProxyConfigurationWrites.count()

        try await eventually { selectionHarness.controller.listenerState == .ready }
        XCTAssertEqual(try ProxyConfigurationWrites.count(), writesAfterBound)
    }

    /// A quick `foreground -> background -> foreground` bounce while a re-bind
    /// is still in flight (`rebinds.inFlight == true`) cancels the first
    /// return's timer on background, arms a fresh bounded hold on the second
    /// return, and restores fail-over once that re-bind completes.
    @MainActor
    func testRebindInFlightAcrossQuickBackgroundAndReturnKeepsFailoverHeldUntilReady() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        let dataStore = harness.websiteDataStore.dataStore
        let lifecycle = try await harness.listener().lifecycle

        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let firstHeld = try await harness.enterForegroundWhileRebinding()
        XCTAssertEqual(harness.probationTime.sleeping, 1)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])

        // Spend 900 ms in return A before bouncing to background while the
        // re-bind is still in flight (`rebinds.inFlight == true` branch).
        harness.probationTime.advance(900)
        XCTAssertEqual(harness.controller.listenerState, .rebinding)
        XCTAssertEqual(firstHeld.values, [])

        let bounceBaseline = try ProxyConfigurationWrites.count()
        harness.enterBackground()
        XCTAssertEqual(harness.probationTime.sleeping, 0)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])

        harness.probationTime.advance(50)
        harness.enterForeground()
        let secondHeld = harness.requestStatus("instance-1")
        let registerDeadline = ContinuousClock.now.advanced(by: .seconds(10))
        while harness.probationTime.sleeping == 0 && harness.controller.listenerState == .rebinding {
            guard ContinuousClock.now < registerDeadline else {
                XCTFail("Timed out waiting for return B hold timer registration")
                throw DirectTestTimeout()
            }
            if case .binding(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
            if case .verifying(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
            await Task.yield()
        }
        XCTAssertEqual(harness.probationTime.sleeping, 1)
        XCTAssertEqual(harness.controller.listenerState, .rebinding)
        XCTAssertEqual(firstHeld.values, [])
        XCTAssertEqual(secondHeld.values, [])
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])
        XCTAssertEqual(try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: bounceBaseline), [])

        // Spend 100 ms in return B before the re-bind confirms (1050 ms past
        // return A's ask, 100 ms into return B's 1000 ms budget).
        harness.probationTime.advance(100)

        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        // Return A's carried entry settles immediately at bind rather than
        // inheriting return B's fresh deadline; return B's entry waits only
        // for return B's remaining 900 ms.
        XCTAssertEqual(firstHeld.values.count, 1)
        XCTAssertEqual(firstHeld.values.first??.preferred, .tunnel)
        try await eventually { harness.probationTime.sleeping == 1 }
        XCTAssertEqual(secondHeld.values, [])

        harness.probationTime.advance(899)
        await Task.yield()
        XCTAssertEqual(secondHeld.values, [])
        XCTAssertEqual(harness.probationTime.sleeping, 1)

        harness.probationTime.advance(1)
        try await eventually { secondHeld.values.count == 1 }
        XCTAssertEqual(firstHeld.values.count, 1)
        XCTAssertEqual(harness.probationTime.sleeping, 0)
        XCTAssertEqual(
            try ProxyConfigurationWrites.allowFailoverWrites(for: dataStore, since: bounceBaseline),
            [[true]]
        )
    }

    /// If a re-bind fails and its failure generation is already heard while
    /// the App is in the background, then the App returns while that attempt's
    /// completion is still in flight (`rebinds.inFlight == true`),
    /// `attemptFailed` still settles `finishResume()` and restores fail-over
    /// instead of leaving the return stranded until the bounded timer expires.
    @MainActor
    func testAttemptFailedAfterBackgroundHeardFailureSettlesForegroundReturnAndRestoresFailover() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                retrySeconds: [600],
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 10
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        let runtime = try XCTUnwrap(harness.lastOpened)
        let lifecycle = try await harness.listener().lifecycle

        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        var settled = false
        for _ in 1...5 {
            harness.enterForeground()
            let deadline = ContinuousClock.now.advanced(by: .seconds(5))
            var rejected = false
            watching: while ContinuousClock.now < deadline {
                switch lifecycle.phase {
                case .binding(let generation, true), .verifying(let generation, true):
                    // Record the failure on the lifecycle, then immediately
                    // enter background (which calls `settleRecordedFault()` and
                    // hears `generation` while `isInBackground == true`) and
                    // return while the attempt is still in flight
                    // (`rebinds.inFlight == true`).
                    let cause = DirectListenerFailureCause(.waiting, code: ENETDOWN)
                    if lifecycle.reject(generation, cause) {
                        harness.enterBackground()
                        harness.enterForeground()
                        rejected = true
                        break watching
                    }
                    break watching
                case .serving, .stopped:
                    break watching
                default:
                    await Task.yield()
                }
            }
            if rejected {
                settled = true
                break
            }
            harness.enterBackground()
            try await eventually { harness.controller.listenerState == .closedForBackground }
        }
        XCTAssertTrue(settled, "Expected to reject an in-flight re-bind after hearing its failure in background")

        // Still in the same main-actor turn: `isResuming` and the foreground
        // hold are active before `rebindDidComplete` -> `attemptFailed` runs.
        let held = harness.requestStatus("instance-1")
        XCTAssertEqual(held.values, [])
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])

        // Without advancing `probationTime` (hold bound is 10 s), `attemptFailed`
        // settles `finishResume()`, cancels the hold timer, and restores fail-over.
        try await eventually { held.values.count == 1 }
        XCTAssertEqual(harness.controller.listenerState, .failed)
        XCTAssertEqual(harness.probationTime.sleeping, 0)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(harness.controller.loadGate(for: runtime), .open)
    }
}

private extension Harness {
    /// Waits until `held` has either already settled or registered its
    /// post-bind detached-wait sleeper on `probationTime`, then advances
    /// `probationTime` if still waiting so the sleeper cannot register late
    /// against an already-advanced clock.
    func settleWarmReturnHeldStatusIfWaiting(
        _ held: Recorder<DirectPathStatus?>,
        by milliseconds: Int64 = 1_000,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async throws {
        try await eventually(file: file, line: line) {
            !held.values.isEmpty || self.probationTime.sleeping > 0
        }
        if held.values.isEmpty {
            probationTime.advance(milliseconds)
        }
    }

    /// Returns to the foreground, holds a status request for `instance-1`
    /// while re-binding, optionally advances `probationTime` while re-binding,
    /// and waits until re-bind confirms and the detached post-bind status wait
    /// has armed on `probationTime`.
    func enterForegroundToDetachedStatusWait(
        rebindElapsedMs: Int64 = 0,
        awayMs: Int64 = 0,
        whileRebinding: (() -> Void)? = nil
    ) async throws -> (held: Recorder<DirectPathStatus?>, target: DirectTarget) {
        let held = try await enterForegroundWhileRebinding(
            beforeReturn: awayMs > 0 ? { self.probationTime.advance(awayMs) } : nil
        )
        let selectionsBefore = transport.selections.count
        if rebindElapsedMs > 0 {
            XCTAssertEqual(controller.listenerState, .rebinding)
            probationTime.advance(rebindElapsedMs)
        }
        whileRebinding?()
        try await eventually {
            self.controller.listenerState == .ready && self.transport.selections.count > selectionsBefore
        }
        try await eventually {
            self.probationTime.sleeping > 0 || !held.values.isEmpty
        }
        let target = try XCTUnwrap(transport.selections.last)
        return (held, target)
    }
}

extension DirectPathControllerTests {
    // MARK: Bounded post-bind wait of held status replies on warm automatic return

    /// On a warm automatic return, held status replies wait past re-bind
    /// confirmation until direct preference is authorised (both asynchronously
    /// and synchronously during `select()`), then answer once with `direct`
    /// and cancel the wake.
    @MainActor
    func testWarmAutomaticReturnHoldsStatusUntilDirectPreferenceOrSynchronousSelect() async throws {
        // Sub-case 1: asynchronous `.usable` during the remaining 1 s window.
        let listening = try listeningSockets()
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        let initialTarget = try XCTUnwrap(harness.transport.selections.last)
        let port = try harness.listenerPort(since: listening)
        harness.transport.report(.usable(generation: "g1"), for: initialTarget)
        let client = LoopbackClient(port: port)
        defer { client.close() }
        let stream = try await establishDirect(client, harness: harness)

        harness.enterBackground()
        try await eventually { stream.isCancelled }
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let (held, reselected) = try await harness.enterForegroundToDetachedStatusWait(rebindElapsedMs: 200)
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [true], "fail-over must already be restored")
        XCTAssertEqual(held.values, [], "held status must wait for direct preference after re-bind")
        XCTAssertEqual(harness.probationTime.sleeping, 1)
        XCTAssertEqual(harness.status("instance-1").closure, 1, "pending closure must already be published")

        harness.probationTime.advance(200)
        await Task.yield()
        XCTAssertEqual(held.values, [])

        harness.transport.report(.usable(generation: "g2"), for: reselected)
        XCTAssertEqual(held.values.count, 1)
        XCTAssertEqual(held.values.first??.preferred, .direct)
        XCTAssertEqual(held.values.first??.closure, 1)
        XCTAssertEqual(harness.probationTime.sleeping, 0)

        // Advancing past the original deadline must never answer a second time.
        harness.probationTime.advance(10_000)
        await Task.yield()
        XCTAssertEqual(held.values.count, 1)

        // Sub-case 2: synchronous direct authorization during `select()`.
        let syncHarness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await syncHarness.signIn()
        try await syncHarness.select("instance-1")
        syncHarness.enterBackground()
        try await eventually { syncHarness.controller.listenerState == .closedForBackground }

        syncHarness.transport.onSelect = { _, report in
            report(.usable(generation: "g-sync"))
        }
        let syncHeld = try await syncHarness.enterForegroundWhileRebinding()
        try await eventually { syncHarness.controller.listenerState == .ready }
        XCTAssertEqual(syncHeld.values.count, 1)
        XCTAssertEqual(syncHeld.values.first??.preferred, .direct)
        XCTAssertEqual(syncHarness.probationTime.sleeping, 0)
    }

    /// The post-bind wait uses only the REMAINING time before the original
    /// foreground hold deadline (no fresh second). If the original hold already
    /// expired during a hung re-bind (#5458 escape unchanged), `finishResume()`
    /// settles immediately at bind with no extra wait.
    @MainActor
    func testWarmAutomaticReturnReleasesHeldStatusAtRemainingOriginalDeadline() async throws {
        // Sub-case 1: re-bind consumes 300 ms -> post-bind wait gets 700 ms left.
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let (held, _) = try await harness.enterForegroundToDetachedStatusWait(rebindElapsedMs: 300)
        XCTAssertEqual(held.values, [])
        XCTAssertEqual(harness.probationTime.sleeping, 1)

        // +699 ms (999 ms total since original hold start): still held.
        harness.probationTime.advance(699)
        await Task.yield()
        XCTAssertEqual(held.values, [])
        XCTAssertEqual(harness.probationTime.sleeping, 1)

        // +1 ms (exact 1000 ms original deadline): released once as `.tunnel`.
        harness.probationTime.advance(1)
        try await eventually { held.values.count == 1 }
        XCTAssertEqual(held.values.first??.preferred, .tunnel)
        XCTAssertEqual(harness.probationTime.sleeping, 0)

        harness.probationTime.advance(10_000)
        await Task.yield()
        XCTAssertEqual(held.values.count, 1)

        // Sub-case 2: hung re-bind past 1 s (#5458 escape restores failover ON
        // while keeping status held during `isResuming`; when re-bind later
        // finishes, status settles immediately at bind with no fresh second).
        let expired = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await expired.signIn()
        try await expired.select("instance-1")
        let lifecycle = try await expired.listener().lifecycle
        expired.enterBackground()
        try await eventually { expired.controller.listenerState == .closedForBackground }

        let expiredHeld = try await expired.enterForegroundWhileRebinding()
        if case .binding(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
        if case .verifying(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
        expired.probationTime.advance(1_000)
        let escapeDeadline = ContinuousClock.now.advanced(by: .seconds(10))
        while expired.currentRoutes.map(\.allowFailover) != [true] {
            guard ContinuousClock.now < escapeDeadline else {
                XCTFail("Timed out waiting for #5458 foreground hold escape")
                throw DirectTestTimeout()
            }
            if case .binding(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
            if case .verifying(_, true) = lifecycle.phase { _ = lifecycle.beginClose() }
            await Task.yield()
        }
        // #5458 escape: failover restored, status STILL held while re-binding.
        XCTAssertEqual(expired.currentRoutes.map(\.allowFailover), [true])
        XCTAssertEqual(expired.controller.listenerState, .rebinding)
        XCTAssertEqual(expiredHeld.values, [])
        XCTAssertEqual(expired.probationTime.sleeping, 0)

        // Once re-bind confirms, status settles immediately (no fresh second).
        try await eventually { expired.controller.listenerState == .ready }
        XCTAssertEqual(expiredHeld.values.count, 1)
        XCTAssertEqual(expiredHeld.values.first??.preferred, .tunnel)
        XCTAssertEqual(expired.probationTime.sleeping, 0)

        // Sub-case 3: pre-bind cross-return isolation (return A asks at 0 ms,
        // bounces to background at 900 ms before bind, return B asks at 950 ms,
        // bind confirms at 1050 ms): return A's carried entry settles at bind
        // and never inherits return B's deadline; return B waits its 900 ms.
        let crossReturn = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await crossReturn.signIn()
        try await crossReturn.select("instance-1")
        let crossLifecycle = try await crossReturn.listener().lifecycle
        crossReturn.enterBackground()
        try await eventually { crossReturn.controller.listenerState == .closedForBackground }

        let returnAHeld = try await crossReturn.enterForegroundWhileRebinding()
        crossReturn.probationTime.advance(900)
        XCTAssertEqual(crossReturn.controller.listenerState, .rebinding)
        XCTAssertEqual(returnAHeld.values, [])

        crossReturn.enterBackground()
        XCTAssertEqual(crossReturn.probationTime.sleeping, 0)
        crossReturn.probationTime.advance(50)

        crossReturn.enterForeground()
        let returnBHeld = crossReturn.requestStatus("instance-1")
        let registerDeadline = ContinuousClock.now.advanced(by: .seconds(10))
        while crossReturn.probationTime.sleeping == 0 && crossReturn.controller.listenerState == .rebinding {
            guard ContinuousClock.now < registerDeadline else {
                XCTFail("Timed out waiting for return B hold timer registration")
                throw DirectTestTimeout()
            }
            if case .binding(_, true) = crossLifecycle.phase { _ = crossLifecycle.beginClose() }
            if case .verifying(_, true) = crossLifecycle.phase { _ = crossLifecycle.beginClose() }
            await Task.yield()
        }
        XCTAssertEqual(crossReturn.probationTime.sleeping, 1)
        XCTAssertEqual(crossReturn.controller.listenerState, .rebinding)
        crossReturn.probationTime.advance(100)

        try await eventually { crossReturn.controller.listenerState == .ready }
        XCTAssertEqual(returnAHeld.values.count, 1)
        XCTAssertEqual(returnAHeld.values.first??.preferred, .tunnel)
        try await eventually { crossReturn.probationTime.sleeping == 1 }
        XCTAssertEqual(returnBHeld.values, [])

        crossReturn.probationTime.advance(899)
        await Task.yield()
        XCTAssertEqual(returnBHeld.values, [])
        XCTAssertEqual(crossReturn.probationTime.sleeping, 1)

        crossReturn.probationTime.advance(1)
        try await eventually { returnBHeld.values.count == 1 }
        XCTAssertEqual(returnAHeld.values.count, 1)
        XCTAssertEqual(crossReturn.probationTime.sleeping, 0)
    }

    /// Negative transport, probation, path-loss, verifying, synchronous
    /// negative, and listener-failure events each release the detached status
    /// batch immediately and exactly once as `.tunnel`.
    @MainActor
    func testNegativeProbationAndLossReportsReleaseDetachedHeldStatusOnce() async throws {
        let timing = DirectPathTiming(
            listenerWaitSeconds: 30,
            rebindSeconds: 10,
            foregroundSeconds: 600,
            retrySeconds: [600],
            backgroundRouteSettleSeconds: 0,
            foregroundFailoverHoldSeconds: 1
        )

        // 1. `.answeredWithoutLink`
        let unlinked = try Harness(timing: timing, test: self)
        try await unlinked.signIn()
        try await unlinked.select("instance-1")
        unlinked.enterBackground()
        try await eventually { unlinked.controller.listenerState == .closedForBackground }
        let (unlinkedHeld, unlinkedTarget) = try await unlinked.enterForegroundToDetachedStatusWait()
        unlinked.transport.report(.answeredWithoutLink, for: unlinkedTarget)
        XCTAssertEqual(unlinkedHeld.values.count, 1)
        XCTAssertEqual(unlinkedHeld.values.first??.preferred, .tunnel)
        XCTAssertEqual(unlinked.probationTime.sleeping, 0)
        unlinked.transport.report(.lost(.connectionEnded), for: unlinkedTarget)
        unlinked.probationTime.advance(10_000)
        await Task.yield()
        XCTAssertEqual(unlinkedHeld.values.count, 1)

        // 2. Probation holds `.usable` (level 1 = 30 s) -> releases immediately.
        let clock = DirectProbationTestClock()
        let probationKey = DirectProbationDefaultsStore.entry(accountID: "account-1", host: one)
        let probated = try Harness(
            timing: timing,
            probation: [probationKey: DirectProbationRecord(level: 1, lastEarlyWallMs: clock.clock.wall())],
            probationTime: clock,
            test: self
        )
        try await probated.signIn()
        try await probated.select("instance-1")
        probated.enterBackground()
        try await eventually { probated.controller.listenerState == .closedForBackground }
        let (probatedHeld, probatedTarget) = try await probated.enterForegroundToDetachedStatusWait()
        probated.transport.report(.usable(generation: "g-prob"), for: probatedTarget)
        XCTAssertEqual(probatedHeld.values.count, 1)
        XCTAssertEqual(probatedHeld.values.first??.preferred, .tunnel)
        // Only probation wake + probe remain; detached status wake is gone.
        try await eventually { probated.probationTime.sleeping == 2 }
        probated.probationTime.advance(30_000)
        try await eventually { probated.status("instance-1").preferred == .direct }
        XCTAssertEqual(probatedHeld.values.count, 1, "probation adoption must not answer a second time")

        // 3. `.lost(.connectionEnded)` and `.verifying`
        for report in [DirectPathReport.lost(.connectionEnded), .verifying] {
            let lossHarness = try Harness(timing: timing, test: self)
            try await lossHarness.signIn()
            try await lossHarness.select("instance-1")
            lossHarness.enterBackground()
            try await eventually { lossHarness.controller.listenerState == .closedForBackground }
            let (lossHeld, lossTarget) = try await lossHarness.enterForegroundToDetachedStatusWait()
            lossHarness.transport.report(report, for: lossTarget)
            XCTAssertEqual(lossHeld.values.count, 1)
            XCTAssertEqual(lossHeld.values.first??.preferred, .tunnel)
            XCTAssertEqual(lossHarness.probationTime.sleeping, 0)
            lossHarness.probationTime.advance(10_000)
            await Task.yield()
            XCTAssertEqual(lossHeld.values.count, 1)
        }

        // 4. Synchronous `.answeredWithoutLink` inside `select()`.
        let syncNeg = try Harness(timing: timing, test: self)
        try await syncNeg.signIn()
        try await syncNeg.select("instance-1")
        syncNeg.enterBackground()
        try await eventually { syncNeg.controller.listenerState == .closedForBackground }
        syncNeg.transport.onSelect = { _, report in
            report(.answeredWithoutLink)
        }
        let syncNegHeld = try await syncNeg.enterForegroundWhileRebinding()
        try await eventually { syncNeg.controller.listenerState == .ready }
        XCTAssertEqual(syncNegHeld.values.count, 1)
        XCTAssertEqual(syncNegHeld.values.first??.preferred, .tunnel)
        XCTAssertEqual(syncNeg.probationTime.sleeping, 0)

        // 5. Listener socket failure during the post-bind wait.
        let failedListener = try Harness(timing: timing, test: self)
        try await failedListener.signIn()
        try await failedListener.select("instance-1")
        failedListener.enterBackground()
        try await eventually { failedListener.controller.listenerState == .closedForBackground }
        let (failHeld, _) = try await failedListener.enterForegroundToDetachedStatusWait()
        let listener = try failedListener.listener()
        let lifecycle = await listener.lifecycle
        if case .serving(let generation) = lifecycle.phase {
            XCTAssertTrue(lifecycle.socketFailed(generation, DirectListenerFailureCause(.socket, code: ENETDOWN)))
        } else {
            XCTFail("Expected serving listener during post-bind wait")
        }
        failedListener.controller.listenerDidFail(listener)
        XCTAssertEqual(failHeld.values.count, 1)
        XCTAssertEqual(failHeld.values.first??.preferred, .tunnel)
        XCTAssertEqual(failedListener.probationTime.sleeping, 0)
    }

    /// Leaving for the background during the post-bind status wait cancels the
    /// wake immediately, settles the detached batch as `nil` (`.stale`), and
    /// leaves the next return unaffected.
    @MainActor
    func testBackgroundBounceDuringPostBindStatusWaitCancelsWakeAndSettlesNil() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let (firstHeld, _) = try await harness.enterForegroundToDetachedStatusWait(rebindElapsedMs: 200)
        XCTAssertEqual(firstHeld.values, [])
        XCTAssertEqual(harness.probationTime.sleeping, 1)

        // Bounce to background during the wait.
        harness.enterBackground()
        XCTAssertEqual(harness.probationTime.sleeping, 0, "background must cancel the post-bind wake")
        XCTAssertEqual(firstHeld.values, [nil])
        XCTAssertEqual(harness.currentRoutes.map(\.allowFailover), [false])

        harness.probationTime.advance(10_000)
        await Task.yield()
        XCTAssertEqual(firstHeld.values, [nil])

        // Subsequent return starts fresh and settles cleanly on preference.
        try await eventually { harness.controller.listenerState == .closedForBackground }
        let (secondHeld, secondTarget) = try await harness.enterForegroundToDetachedStatusWait()
        XCTAssertEqual(secondHeld.values, [])
        harness.transport.report(.usable(generation: "g-after-bounce"), for: secondTarget)
        XCTAssertEqual(secondHeld.values.count, 1)
        XCTAssertEqual(secondHeld.values.first??.preferred, .direct)
        XCTAssertEqual(firstHeld.values, [nil])
    }

    /// Stopping the runtime, rotating the account/store, or opening a different
    /// runtime during the post-bind wait cancels the wake and settles `nil`.
    /// Non-selected host status reads settle immediately at bind while the
    /// selected host waits.
    @MainActor
    func testAccountStoreOrRuntimeChangeDuringPostBindStatusWaitSettlesNil() async throws {
        let timing = DirectPathTiming(
            listenerWaitSeconds: 30,
            rebindSeconds: 10,
            foregroundSeconds: 600,
            backgroundRouteSettleSeconds: 0,
            foregroundFailoverHoldSeconds: 1
        )

        // 1. `runtimeDidStop()`
        let stopHarness = try Harness(timing: timing, test: self)
        try await stopHarness.signIn()
        try await stopHarness.select("instance-1")
        stopHarness.enterBackground()
        try await eventually { stopHarness.controller.listenerState == .closedForBackground }
        let (stopHeld, _) = try await stopHarness.enterForegroundToDetachedStatusWait()
        stopHarness.controller.runtimeDidStop()
        XCTAssertEqual(stopHeld.values, [nil])
        XCTAssertEqual(stopHarness.probationTime.sleeping, 0)

        // 2. Account / store rotation (`websiteDataStore.rotate()`)
        let storeHarness = try Harness(timing: timing, test: self)
        try await storeHarness.signIn()
        try await storeHarness.select("instance-1")
        storeHarness.enterBackground()
        try await eventually { storeHarness.controller.listenerState == .closedForBackground }
        let (storeHeld, _) = try await storeHarness.enterForegroundToDetachedStatusWait()
        await storeHarness.websiteDataStore.rotate()
        XCTAssertEqual(storeHeld.values, [nil])
        XCTAssertEqual(storeHarness.probationTime.sleeping, 0)

        // 3. Selection change (`runtimeDidOpen` for another runtime)
        let switchHarness = try Harness(timing: timing, test: self)
        try await switchHarness.signIn()
        try await switchHarness.select("instance-1")
        switchHarness.enterBackground()
        try await eventually { switchHarness.controller.listenerState == .closedForBackground }
        let (switchHeld, _) = try await switchHarness.enterForegroundToDetachedStatusWait()
        _ = try switchHarness.coordinator.selectInstance(id: "instance-2")
        let secondRuntime = try XCTUnwrap(switchHarness.lastOpened)
        switchHarness.controller.runtimeDidOpen(secondRuntime)
        XCTAssertEqual(switchHeld.values, [nil])
        XCTAssertEqual(switchHarness.probationTime.sleeping, 0)

        // 4. Non-selected host entry answers immediately at bind while selected
        // host entry waits in the detached batch.
        let mixedHarness = try Harness(timing: timing, test: self)
        try await mixedHarness.signIn()
        try await mixedHarness.select("instance-1")
        mixedHarness.enterBackground()
        try await eventually { mixedHarness.controller.listenerState == .closedForBackground }
        var otherHostHeld: Recorder<DirectPathStatus?>?
        let (selectedHeld, selectedTarget) = try await mixedHarness.enterForegroundToDetachedStatusWait {
            otherHostHeld = mixedHarness.requestStatus("instance-2")
        }
        XCTAssertEqual(otherHostHeld?.values.count, 1, "non-selected host must answer at bind")
        XCTAssertEqual(otherHostHeld?.values.first??.preferred, .tunnel)
        XCTAssertEqual(selectedHeld.values, [], "selected host stays in detached wait")
        XCTAssertEqual(mixedHarness.probationTime.sleeping, 1)
        mixedHarness.transport.report(.usable(generation: "g-mixed"), for: selectedTarget)
        XCTAssertEqual(selectedHeld.values.count, 1)
        XCTAssertEqual(selectedHeld.values.first??.preferred, .direct)
        XCTAssertEqual(otherHostHeld?.values.count, 1)
    }

    /// New `status()` reads arriving after `finishResume()` never join the
    /// detached batch: they answer immediately while the detached batch stays
    /// held until direct preference or deadline.
    @MainActor
    func testNewStatusReadDuringPostBindWaitAnswersImmediatelyWithoutJoiningBatch() async throws {
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let (detachedHeld, target) = try await harness.enterForegroundToDetachedStatusWait()
        XCTAssertEqual(detachedHeld.values, [])
        XCTAssertEqual(harness.probationTime.sleeping, 1)

        // New status read during the post-bind wait answers synchronously.
        let freshRead = harness.requestStatus("instance-1")
        XCTAssertEqual(freshRead.values.count, 1)
        XCTAssertEqual(freshRead.values.first??.preferred, .tunnel)
        XCTAssertEqual(detachedHeld.values, [], "detached batch stays held")

        harness.transport.report(.usable(generation: "g-fresh"), for: target)
        XCTAssertEqual(detachedHeld.values.count, 1)
        XCTAssertEqual(detachedHeld.values.first??.preferred, .direct)
        XCTAssertEqual(freshRead.values.count, 1)
        XCTAssertEqual(harness.probationTime.sleeping, 0)
    }

    /// Strict hosts, cold starts / no-listener returns, and returns with no
    /// target selected settle immediately at bind and never enter the
    /// post-bind status wait.
    @MainActor
    func testStrictColdAndNoTargetReturnsDoNotWaitPastRebind() async throws {
        let timing = DirectPathTiming(
            listenerWaitSeconds: 30,
            rebindSeconds: 10,
            foregroundSeconds: 600,
            backgroundRouteSettleSeconds: 0,
            foregroundFailoverHoldSeconds: 1
        )

        // 1. Strict host on warm return.
        let strict = try Harness(timing: timing, test: self)
        try await strict.signIn()
        let strictURL = try XCTUnwrap(URL(string: "https://\(one)"))
        strict.controller.setDirectOnly(true, forInstanceURL: strictURL)
        try await strict.select("instance-1")
        strict.enterBackground()
        try await eventually { strict.controller.listenerState == .closedForBackground }

        let strictHeld = try await strict.enterForegroundWhileRebinding()
        try await eventually { strict.controller.listenerState == .ready }
        XCTAssertEqual(strictHeld.values.count, 1)
        XCTAssertEqual(strictHeld.values.first??.preferred, .tunnel)
        XCTAssertEqual(strict.probationTime.sleeping, 0)
        XCTAssertEqual(strict.currentRoutes.map(\.allowFailover), [false])

        // 2. Cold start & no-listener return.
        let cold = try Harness(timing: timing, test: self)
        try await cold.signIn()
        XCTAssertEqual(cold.requestStatus("instance-1").values.count, 1)
        cold.enterBackground()
        cold.enterForeground()
        XCTAssertEqual(cold.requestStatus("instance-1").values.count, 1)
        XCTAssertEqual(cold.probationTime.sleeping, 0)

        // 3. No target selected (runtime stopped before return).
        let noTarget = try Harness(timing: timing, test: self)
        try await noTarget.signIn()
        try await noTarget.select("instance-1")
        noTarget.controller.runtimeDidStop()
        noTarget.enterBackground()
        try await eventually { noTarget.controller.listenerState == .closedForBackground }
        let noTargetHeld = try await noTarget.enterForegroundWhileRebinding()
        try await eventually { noTarget.controller.listenerState == .ready }
        XCTAssertEqual(noTargetHeld.values.count, 1)
        XCTAssertEqual(noTargetHeld.values.first??.preferred, .tunnel)
        XCTAssertEqual(noTarget.probationTime.sleeping, 0)
    }

    /// Bind failures settle held status immediately as today, preserving the
    /// foreign-port guard and arming no post-bind wait.
    @MainActor
    func testFailedBindSettlesHeldStatusImmediatelyAndKeepsForeignPortGuard() async throws {
        // 1. Non-foreign failure.
        let failed = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                retrySeconds: [600],
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await failed.signIn()
        try await failed.select("instance-1")
        failed.enterBackground()
        try await eventually { failed.controller.listenerState == .closedForBackground }
        let (_, failedHeld) = try await failed.enterForegroundFailingItsBind(
            binding: DirectListenerFailureCause(.waiting, code: ENETDOWN),
            ready: DirectListenerFailureCause(.socket, code: ENETDOWN)
        )
        try await eventually { failedHeld.values.count == 1 }
        XCTAssertEqual(failedHeld.values.first??.preferred, .tunnel)
        XCTAssertEqual(failed.probationTime.sleeping, 0)

        // 2. Foreign-port squatter failure: closure withheld and gate `.fault`.
        let listening = try listeningSockets()
        let foreign = try Harness(timing: .recovering, test: self)
        try await foreign.signIn()
        try await foreign.select("instance-1")
        let runtime = try XCTUnwrap(foreign.lastOpened)
        let target = try XCTUnwrap(foreign.transport.selections.last)
        let port = try foreign.listenerPort(since: listening)
        foreign.transport.report(.usable(generation: "g1"), for: target)
        let relayed = LoopbackClient(port: port)
        defer { relayed.close() }
        let stream = try await establishDirect(relayed, harness: foreign)

        foreign.enterBackground()
        try await eventually { stream.isCancelled }
        relayed.close()
        try await eventually { await !LoopbackClient.canConnect(to: port) }
        let squatter = try ControlListener(
            family: AF_INET,
            address: "127.0.0.1",
            port: port.rawValue,
            reuseAddress: true
        )
        defer { squatter.close() }

        foreign.enterForeground()
        let foreignHeld = foreign.requestStatus("instance-1")
        try await eventually { foreignHeld.values.count == 1 }
        XCTAssertEqual(foreignHeld.values.first??.preferred, .tunnel)
        XCTAssertEqual(foreignHeld.values.first??.closure, 0, "foreign-port guard must keep closure withheld")
        XCTAssertEqual(foreign.controller.loadGate(for: runtime), .fault)
        XCTAssertEqual(foreign.probationTime.sleeping, 0)
    }

    /// Re-entrant controller calls made from inside a held status reply
    /// closure (`.lost`, `runtimeDidStop`, `accountWillChange`, background,
    /// `status`, `.usable`) can never cause any entry in the detached batch to
    /// be answered more than once.
    @MainActor
    func testDetachedHeldStatusBatchIsAnsweredExactlyOnceUnderReentrancy() async throws {
        let timing = DirectPathTiming(
            listenerWaitSeconds: 30,
            rebindSeconds: 10,
            foregroundSeconds: 600,
            backgroundRouteSettleSeconds: 0,
            foregroundFailoverHoldSeconds: 1
        )

        // Sub-case 1: re-entrancy during `.preference` release.
        let prefHarness = try Harness(timing: timing, test: self)
        try await prefHarness.signIn()
        try await prefHarness.select("instance-1")
        prefHarness.enterBackground()
        try await eventually { prefHarness.controller.listenerState == .closedForBackground }

        var firstPrefAnswers: [DirectPathStatus?] = []
        var secondPrefAnswers: [DirectPathStatus?] = []
        var reentrantRead: DirectPathStatus??
        let (prefLeadHeld, prefTarget) = try await prefHarness.enterForegroundToDetachedStatusWait {
            prefHarness.controller.status(for: prefHarness.origin("instance-1")) { status in
                firstPrefAnswers.append(status)
                // Re-enter every release & invalidation path synchronously.
                prefHarness.controller.status(for: prefHarness.origin("instance-1")) { reentrantRead = $0 }
                if let currentTarget = prefHarness.transport.selections.last {
                    prefHarness.transport.report(.lost(.connectionEnded), for: currentTarget)
                }
                prefHarness.controller.runtimeDidStop()
                prefHarness.controller.accountWillChange()
                prefHarness.enterBackground()
            }
            prefHarness.controller.status(for: prefHarness.origin("instance-1")) { status in
                secondPrefAnswers.append(status)
            }
        }
        prefHarness.transport.report(.usable(generation: "g-reent"), for: prefTarget)
        XCTAssertEqual(prefLeadHeld.values.count, 1)
        XCTAssertEqual(prefLeadHeld.values.first??.preferred, .direct)
        XCTAssertEqual(firstPrefAnswers.count, 1)
        XCTAssertEqual(firstPrefAnswers.first??.preferred, .direct)
        // Entry 2 ran after entry 1 stopped the runtime, so it gets `nil` once.
        XCTAssertEqual(secondPrefAnswers, [nil])
        XCTAssertNotNil(reentrantRead)
        XCTAssertEqual(prefHarness.probationTime.sleeping, 0)
        prefHarness.probationTime.advance(10_000)
        await Task.yield()
        XCTAssertEqual(prefLeadHeld.values.count, 1)
        XCTAssertEqual(firstPrefAnswers.count, 1)
        XCTAssertEqual(secondPrefAnswers.count, 1)

        // Sub-case 2: re-entrancy during `.deadline` release.
        let deadlineHarness = try Harness(timing: timing, test: self)
        try await deadlineHarness.signIn()
        try await deadlineHarness.select("instance-1")
        deadlineHarness.enterBackground()
        try await eventually { deadlineHarness.controller.listenerState == .closedForBackground }

        var firstDeadlineAnswers: [DirectPathStatus?] = []
        var secondDeadlineAnswers: [DirectPathStatus?] = []
        let (deadlineLeadHeld, deadlineTarget) = try await deadlineHarness.enterForegroundToDetachedStatusWait {
            deadlineHarness.controller.status(for: deadlineHarness.origin("instance-1")) { status in
                firstDeadlineAnswers.append(status)
                if let currentTarget = deadlineHarness.transport.selections.last {
                    deadlineHarness.transport.report(.usable(generation: "g-late"), for: currentTarget)
                }
                deadlineHarness.enterBackground()
            }
            deadlineHarness.controller.status(for: deadlineHarness.origin("instance-1")) { status in
                secondDeadlineAnswers.append(status)
            }
        }
        XCTAssertEqual(deadlineHarness.probationTime.sleeping, 1)
        deadlineHarness.probationTime.advance(1_000)
        try await eventually { firstDeadlineAnswers.count == 1 }
        deadlineHarness.transport.report(.usable(generation: "g-after"), for: deadlineTarget)
        XCTAssertEqual(deadlineLeadHeld.values.count, 1)
        XCTAssertEqual(deadlineLeadHeld.values.first??.preferred, .tunnel)
        XCTAssertEqual(firstDeadlineAnswers.count, 1)
        XCTAssertEqual(firstDeadlineAnswers.first??.preferred, .tunnel)
        XCTAssertEqual(secondDeadlineAnswers, [nil])
        XCTAssertEqual(deadlineHarness.probationTime.sleeping, 0)

        // Sub-case 3: re-entrancy during `.negative` release.
        let negHarness = try Harness(timing: timing, test: self)
        try await negHarness.signIn()
        try await negHarness.select("instance-1")
        negHarness.enterBackground()
        try await eventually { negHarness.controller.listenerState == .closedForBackground }

        var firstNegAnswers: [DirectPathStatus?] = []
        var secondNegAnswers: [DirectPathStatus?] = []
        let (negLeadHeld, negTarget) = try await negHarness.enterForegroundToDetachedStatusWait {
            negHarness.controller.status(for: negHarness.origin("instance-1")) { status in
                firstNegAnswers.append(status)
                if let currentTarget = negHarness.transport.selections.last {
                    negHarness.transport.report(.usable(generation: "g-neg-reent"), for: currentTarget)
                }
                negHarness.controller.runtimeDidStop()
            }
            negHarness.controller.status(for: negHarness.origin("instance-1")) { status in
                secondNegAnswers.append(status)
            }
        }
        negHarness.transport.report(.answeredWithoutLink, for: negTarget)
        XCTAssertEqual(negLeadHeld.values.count, 1)
        XCTAssertEqual(negLeadHeld.values.first??.preferred, .tunnel)
        XCTAssertEqual(firstNegAnswers.count, 1)
        XCTAssertEqual(firstNegAnswers.first??.preferred, .tunnel)
        XCTAssertEqual(secondNegAnswers, [nil])
        XCTAssertEqual(negHarness.probationTime.sleeping, 0)
        negHarness.probationTime.advance(10_000)
        await Task.yield()
        XCTAssertEqual(negLeadHeld.values.count, 1)
        XCTAssertEqual(firstNegAnswers.count, 1)
        XCTAssertEqual(secondNegAnswers.count, 1)
    }
}

private extension Harness {
    /// Claims and decodes the completed foreground-return JSON records
    /// currently queued in `pathUse` for `host` under this harness's account
    /// store.
    func pendingReturnObjects(for host: String) throws -> [[String: Any]] {
        let scope = DirectPathUse.Scope(store: websiteDataStore.identifier, host: host)
        return try pathUse.takePendingReturns(for: scope).map { row in
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data(row.utf8)) as? [String: Any])
        }
    }

    /// Drains any completed return records queued from setup or fast-bind
    /// retry cycles before inspecting the currently open measured visit.
    func clearPendingReturns(for host: String) {
        let scope = DirectPathUse.Scope(store: websiteDataStore.identifier, host: host)
        _ = pathUse.takePendingReturns(for: scope)
    }

    /// Waits on the `@MainActor` serial executor until the `Task { @MainActor in }`
    /// enqueued by `plan.connectionSettled` has run.
    func drainReturnSettlement() async {
        await Task { @MainActor in }.value
    }
}

extension DirectPathControllerTests {
    // MARK: Foreground return records

    /// A warm automatic return records monotonic timings (`age_s`, `bg`,
    /// `off_ms`, `bind_ms`, `on_ms`, `select_ms`, `usable_ms`, `pref_ms`,
    /// `release_ms`, `reason`, `old_public`, `connect_ms`, `backend`,
    /// `first_ms`, `end_ms`, `result`), is never queued while the visit is
    /// still open, and distinguishes `bg = off | kept | reopened`.
    @MainActor
    func testForegroundReturnRecordsTimingsReasonHandoverAndDirectConnectOnlyAfterVisitEnds() async throws {
        let timing = DirectPathTiming(
            listenerWaitSeconds: 30,
            rebindSeconds: 10,
            foregroundSeconds: 600,
            backgroundRouteSettleSeconds: 0,
            foregroundFailoverHoldSeconds: 1
        )
        let harness = try Harness(timing: timing, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let scope = DirectPathUse.Scope(store: harness.websiteDataStore.identifier, host: one)
        let authority = try XCTUnwrap(DirectAuthority(host: one))

        // Stay 1: bg == "off", 42 s away (re-applied on any fast-bind retry).
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let (held, target) = try await harness.enterForegroundToDetachedStatusWait(
            rebindElapsedMs: 45,
            awayMs: 42_000
        )
        // Isolate the measured open visit from any fast-bind retry cycles.
        harness.clearPendingReturns(for: one)
        // Still open: nothing queued for rendezvous yet.
        XCTAssertEqual(harness.pathUse.takePendingReturns(for: scope), [])

        // First CONNECT at +52 ms settles on public origin.
        harness.probationTime.advance(7)
        let publicPlan = try XCTUnwrap(harness.controller.plan(for: authority))
        publicPlan.connectionSettled?(.publicOrigin)
        await harness.drainReturnSettlement()

        // Direct becomes usable + authorised at +355 ms, releasing held status.
        harness.probationTime.advance(303)
        harness.transport.report(.usable(generation: "g-rec-1"), for: target)
        XCTAssertEqual(held.values.count, 1)
        XCTAssertEqual(held.values.first??.preferred, .direct)

        // Quiet handover runs with 0 public relays -> old_public == 0.
        let handoverDone = Recorder<DirectHandoverOutcome>()
        harness.controller.handover(for: harness.origin("instance-1"), other: .sole) {
            handoverDone.record($0)
        }
        try await eventually { handoverDone.values.count == 1 }

        // Second CONNECT at +360 ms settles on direct -> first_ms == 360.
        harness.probationTime.advance(5)
        let directPlan = try XCTUnwrap(harness.controller.plan(for: authority))
        directPlan.connectionSettled?(.direct)
        await harness.drainReturnSettlement()

        // Still open before background -> still not queued.
        XCTAssertEqual(harness.pathUse.takePendingReturns(for: scope), [])

        // End visit 1 at +1_000 ms total.
        harness.probationTime.advance(640)
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let records1 = try harness.pendingReturnObjects(for: one)
        XCTAssertEqual(records1.count, 1)
        let rec1 = try XCTUnwrap(records1.first)
        XCTAssertEqual(rec1["client"] as? String, "ios")
        XCTAssertGreaterThanOrEqual(rec1["age_s"] as? Int ?? -1, 42)
        XCTAssertEqual(rec1["bg"] as? String, "off")
        XCTAssertEqual(rec1["off_ms"] as? Int, 0)
        XCTAssertEqual(rec1["bind_ms"] as? Int, 45)
        XCTAssertEqual(rec1["on_ms"] as? Int, 45)
        XCTAssertEqual(rec1["select_ms"] as? Int, 45)
        XCTAssertEqual(rec1["usable_ms"] as? Int, 355)
        XCTAssertEqual(rec1["pref_ms"] as? Int, 355)
        XCTAssertEqual(rec1["release_ms"] as? Int, 355)
        XCTAssertEqual(rec1["reason"] as? String, "pref")
        XCTAssertEqual(rec1["old_public"] as? Int, 0)
        XCTAssertEqual(rec1["connect_ms"] as? Int, 52)
        XCTAssertEqual(rec1["backend"] as? String, "public")
        XCTAssertEqual(rec1["first_ms"] as? Int, 360)
        XCTAssertEqual(rec1["end_ms"] as? Int, 1_000)
        XCTAssertEqual(rec1["result"] as? String, "direct")
        XCTAssertEqual(harness.pathUse.takePendingReturns(for: scope), [])

        // Stay 2: background App request reopens failover -> bg == "reopened".
        harness.controller.beginAppRequest()()
        harness.enterForeground()
        try await eventually { harness.controller.listenerState == .ready }
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        let rec2 = try XCTUnwrap(try harness.pendingReturnObjects(for: one).last)
        XCTAssertEqual(rec2["bg"] as? String, "reopened")
        XCTAssertEqual(rec2["result"] as? String, "idle")
        harness.clearPendingReturns(for: one)

        // Stay 3: App request in flight when entering background -> bg == "kept".
        harness.enterForeground()
        try await eventually { harness.controller.listenerState == .ready }
        let endAppRequest = harness.controller.beginAppRequest()
        harness.enterBackground()
        endAppRequest()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        harness.clearPendingReturns(for: one)
        harness.enterForeground()
        try await eventually { harness.controller.listenerState == .ready }
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        let rec4 = try XCTUnwrap(try harness.pendingReturnObjects(for: one).last)
        XCTAssertEqual(rec4["bg"] as? String, "kept")
    }

    /// Replanned fenced CONNECTs preserve the original acceptance timestamp
    /// and identity across replacement plans even when a later CONNECT settles
    /// first, and an accepted CONNECT that never settles before background
    /// records `result = "other_only"` with `backend = "none"` (not `"idle"`).
    @MainActor
    func testForegroundReturnRecordsOutOfOrderConnectSettlementsAndOtherOnlyResult() async throws {
        let timing = DirectPathTiming(
            listenerWaitSeconds: 30,
            rebindSeconds: 10,
            foregroundSeconds: 600,
            backgroundRouteSettleSeconds: 0,
            foregroundFailoverHoldSeconds: 1
        )
        let harness = try Harness(timing: timing, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let authority = try XCTUnwrap(DirectAuthority(host: one))

        // Sub-case 1: C1 accepted at +20 ms, C2 accepted at +80 ms and settles
        // first (.publicOrigin at +90 ms), then C1 is fenced and replanned at
        // +300 ms (same connectID) and settles (.direct at +310 ms).
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        harness.enterForeground()
        try await eventually { harness.controller.listenerState == .ready }
        harness.clearPendingReturns(for: one)

        let firstConnectID = UUID()
        let secondConnectID = UUID()
        harness.probationTime.advance(20)
        _ = try XCTUnwrap(harness.controller.plan(for: authority, connectID: firstConnectID))
        harness.probationTime.advance(60)
        let secondPlan = try XCTUnwrap(harness.controller.plan(for: authority, connectID: secondConnectID))

        // C2 settles first as public at +90 ms.
        harness.probationTime.advance(10)
        secondPlan.connectionSettled?(.publicOrigin)
        await harness.drainReturnSettlement()

        // C1 is fenced and replanned at +300 ms under the same connectID, then
        // settles on direct at +310 ms.
        harness.probationTime.advance(210)
        let firstReplan = try XCTUnwrap(harness.controller.plan(for: authority, connectID: firstConnectID))
        harness.probationTime.advance(10)
        firstReplan.connectionSettled?(.direct)
        await harness.drainReturnSettlement()

        harness.probationTime.advance(40)
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let rec1 = try XCTUnwrap(try harness.pendingReturnObjects(for: one).last)
        XCTAssertEqual(rec1["connect_ms"] as? Int, 20, "replan preserves earliest accepted CONNECT timestamp")
        XCTAssertEqual(rec1["backend"] as? String, "direct", "backend reflects C1, not earlier-settling C2")
        XCTAssertEqual(rec1["first_ms"] as? Int, 310)
        XCTAssertEqual(rec1["result"] as? String, "direct")
        harness.clearPendingReturns(for: one)

        // Sub-case 2: CONNECT accepted at +35 ms, then backgrounded before
        // settlement -> result == "other_only", backend == "none" (not "idle").
        harness.enterForeground()
        try await eventually { harness.controller.listenerState == .ready }
        harness.probationTime.advance(35)
        _ = try XCTUnwrap(harness.controller.plan(for: authority))
        harness.probationTime.advance(65)
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let rec2 = try XCTUnwrap(try harness.pendingReturnObjects(for: one).last)
        XCTAssertEqual(rec2["connect_ms"] as? Int, 35)
        XCTAssertEqual(rec2["backend"] as? String, "none")
        XCTAssertEqual(rec2["first_ms"] as? Int, -1)
        XCTAssertEqual(rec2["result"] as? String, "other_only")
        harness.clearPendingReturns(for: one)

        // Sub-case 3: public-only settled CONNECT -> result == "other_only".
        harness.enterForeground()
        try await eventually { harness.controller.listenerState == .ready }
        harness.probationTime.advance(40)
        let pubOnly = try XCTUnwrap(harness.controller.plan(for: authority))
        pubOnly.connectionSettled?(.publicOrigin)
        await harness.drainReturnSettlement()
        harness.probationTime.advance(100)
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let rec3 = try XCTUnwrap(try harness.pendingReturnObjects(for: one).last)
        XCTAssertEqual(rec3["connect_ms"] as? Int, 40)
        XCTAssertEqual(rec3["backend"] as? String, "public")
        XCTAssertEqual(rec3["first_ms"] as? Int, -1)
        XCTAssertEqual(rec3["result"] as? String, "other_only")
    }

    /// Idle returns emit `result = "idle"`, visits ended by `runtimeDidStop()`
    /// before any CONNECT emit `result = "unknown"`, and account/store change
    /// drops both the active visit and all pending return records.
    @MainActor
    func testForegroundReturnRecordsIdleAndUnknownEndingsAndDropsOnAccountChange() async throws {
        let timing = DirectPathTiming(
            listenerWaitSeconds: 30,
            rebindSeconds: 10,
            foregroundSeconds: 600,
            backgroundRouteSettleSeconds: 0,
            foregroundFailoverHoldSeconds: 1
        )
        let harness = try Harness(timing: timing, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")
        let scope = DirectPathUse.Scope(store: harness.websiteDataStore.identifier, host: one)

        // 1. Idle return (no CONNECT, no held status).
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        harness.enterForeground()
        try await eventually { harness.controller.listenerState == .ready }
        harness.clearPendingReturns(for: one)
        harness.probationTime.advance(250)
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }

        let idleRec = try XCTUnwrap(try harness.pendingReturnObjects(for: one).last)
        XCTAssertEqual(idleRec["connect_ms"] as? Int, -1)
        XCTAssertEqual(idleRec["backend"] as? String, "none")
        XCTAssertEqual(idleRec["first_ms"] as? Int, -1)
        XCTAssertEqual(idleRec["release_ms"] as? Int, -1)
        XCTAssertEqual(idleRec["reason"] as? String, "none")
        XCTAssertEqual(idleRec["end_ms"] as? Int, 250)
        XCTAssertEqual(idleRec["result"] as? String, "idle")

        // 2. Visit ended by `runtimeDidStop()` during post-bind wait ->
        // `result == "unknown"` and `reason == "stale"`.
        let (stopHeld, _) = try await harness.enterForegroundToDetachedStatusWait(rebindElapsedMs: 100)
        harness.clearPendingReturns(for: one)
        harness.probationTime.advance(50)
        harness.controller.runtimeDidStop()
        XCTAssertEqual(stopHeld.values, [nil])

        let recordsAfterStop = try harness.pendingReturnObjects(for: one)
        XCTAssertEqual(recordsAfterStop.count, 1)
        let stopRec = try XCTUnwrap(recordsAfterStop.first)
        XCTAssertEqual(stopRec["reason"] as? String, "stale")
        XCTAssertEqual(stopRec["release_ms"] as? Int, 150)
        XCTAssertEqual(stopRec["end_ms"] as? Int, 150)
        XCTAssertEqual(stopRec["result"] as? String, "unknown")

        // 3. Account change drops both queued records and any active visit.
        try await harness.select("instance-1")
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        _ = try await harness.enterForegroundToDetachedStatusWait()
        await harness.websiteDataStore.rotate()
        XCTAssertEqual(harness.pathUse.takePendingReturns(for: scope), [])
        let newScope = DirectPathUse.Scope(store: harness.websiteDataStore.identifier, host: one)
        XCTAssertEqual(harness.pathUse.takePendingReturns(for: newScope), [])
    }

    /// The controller records the matching `reason` and `release_ms` on return
    /// records across `bind`, `negative`, `deadline`, and `stale` releases.
    @MainActor
    func testForegroundReturnRecordsReleaseReasonsAcrossBindNegativeDeadlineAndStale() async throws {
        let timing = DirectPathTiming(
            listenerWaitSeconds: 30,
            rebindSeconds: 10,
            foregroundSeconds: 600,
            backgroundRouteSettleSeconds: 0,
            foregroundFailoverHoldSeconds: 1
        )
        let harness = try Harness(timing: timing, test: self)
        try await harness.signIn()
        try await harness.select("instance-1")

        // 1. `negative` (`.answeredWithoutLink`)
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        let (negHeld, negTarget) = try await harness.enterForegroundToDetachedStatusWait(rebindElapsedMs: 100)
        harness.clearPendingReturns(for: one)
        harness.probationTime.advance(80)
        harness.transport.report(.answeredWithoutLink, for: negTarget)
        XCTAssertEqual(negHeld.values.count, 1)
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        let negRec = try XCTUnwrap(try harness.pendingReturnObjects(for: one).last)
        XCTAssertEqual(negRec["reason"] as? String, "negative")
        XCTAssertEqual(negRec["release_ms"] as? Int, 180)
        harness.clearPendingReturns(for: one)

        // 2. `deadline` (remaining 1 s elapsed)
        let (deadHeld, _) = try await harness.enterForegroundToDetachedStatusWait(rebindElapsedMs: 250)
        harness.clearPendingReturns(for: one)
        XCTAssertEqual(harness.probationTime.sleeping, 1)
        harness.probationTime.advance(750)
        try await eventually { deadHeld.values.count == 1 }
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        let deadRec = try XCTUnwrap(try harness.pendingReturnObjects(for: one).last)
        XCTAssertEqual(deadRec["reason"] as? String, "deadline")
        XCTAssertEqual(deadRec["release_ms"] as? Int, 1_000)
        harness.clearPendingReturns(for: one)

        // 3. `stale` (background bounce during post-bind wait)
        let (staleHeld, _) = try await harness.enterForegroundToDetachedStatusWait(rebindElapsedMs: 120)
        harness.clearPendingReturns(for: one)
        harness.probationTime.advance(30)
        harness.enterBackground()
        XCTAssertEqual(staleHeld.values, [nil])
        try await eventually { harness.controller.listenerState == .closedForBackground }
        let staleRec = try XCTUnwrap(try harness.pendingReturnObjects(for: one).last)
        XCTAssertEqual(staleRec["reason"] as? String, "stale")
        XCTAssertEqual(staleRec["release_ms"] as? Int, 150)
        harness.clearPendingReturns(for: one)

        // 4. `bind` (strict host settles immediately at re-bind)
        let strictURL = try XCTUnwrap(URL(string: "https://\(one)"))
        harness.controller.setDirectOnly(true, forInstanceURL: strictURL)
        let strictHeld = try await harness.enterForegroundWhileRebinding()
        harness.clearPendingReturns(for: one)
        harness.probationTime.advance(60)
        try await eventually { harness.controller.listenerState == .ready }
        XCTAssertEqual(strictHeld.values.count, 1)
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        let bindRec = try XCTUnwrap(try harness.pendingReturnObjects(for: one).last)
        XCTAssertEqual(bindRec["reason"] as? String, "bind")
        XCTAssertEqual(bindRec["release_ms"] as? Int, 60)
        XCTAssertEqual(bindRec["on_ms"] as? Int, -1, "strict host never writes failover ON")
    }
}

extension DirectPathControllerTests {
    // MARK: Reading ahead of the yes

    /// A warm automatic return whose `direct.status` read is held past the
    /// re-bind, 200 ms into its second. `holding`: the page said with its
    /// calls that it holds its writes.
    @MainActor
    private func returnWithAHeldRead(
        holding: Bool
    ) async throws -> (harness: Harness, held: Recorder<DirectPathStatus?>, target: DirectTarget) {
        let harness = try Harness(
            timing: DirectPathTiming(
                listenerWaitSeconds: 30,
                rebindSeconds: 10,
                foregroundSeconds: 600,
                backgroundRouteSettleSeconds: 0,
                foregroundFailoverHoldSeconds: 1
            ),
            test: self
        )
        try await harness.signIn()
        try await harness.select("instance-1")
        // A word of the stay before says nothing of this return: it is
        // given again with the return's own read, or not at all.
        harness.controller.pageWrites(held: true, for: harness.origin("instance-1"))
        harness.saysWritesHeld = holding
        harness.enterBackground()
        try await eventually { harness.controller.listenerState == .closedForBackground }
        let (held, target) = try await harness.enterForegroundToDetachedStatusWait(rebindElapsedMs: 200)
        XCTAssertEqual(held.values, [])
        let transport = harness.transport
        transport.onBeginReadingAhead = { [unowned transport] in
            transport.currentPath = .ipv4
            transport.report(.usable(generation: "g2"), for: target)
        }
        return (harness, held, target)
    }

    /// A path from memory that stands carries reads ahead of the yes only
    /// for a page that holds its writes: the held read is answered `direct`
    /// with `yes: owed`, no load is started meanwhile, and the yes advances
    /// the sequence.
    @MainActor
    func testAStandingPathReadsAheadForAPageThatHoldsItsWritesAndTheStatusSaysTheYesIsOwed() async throws {
        let (harness, held, target) = try await returnWithAHeldRead(holding: true)
        let url = harness.origin("instance-1").url

        harness.transport.report(.standing, for: target)
        XCTAssertEqual(harness.transport.readAheadBegun, 1)
        XCTAssertEqual(held.values.count, 1)
        XCTAssertEqual(held.values.first??.preferred, .direct)
        XCTAssertEqual(held.values.first??.yesOwed, true)
        XCTAssertEqual(held.values.first??.eventObject["yes"] as? String, "owed")
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: url), .held)
        let owed = harness.status("instance-1")
        XCTAssertTrue(owed.yesOwed)

        // The yes: the page is told by a newer status without the word.
        harness.transport.readsAheadNow = false
        harness.transport.report(.confirmed, for: target)
        let after = harness.status("instance-1")
        XCTAssertEqual(after.preferred, .direct)
        XCTAssertFalse(after.yesOwed)
        XCTAssertNil(after.eventObject["yes"])
        XCTAssertEqual(after.sequence, owed.sequence + 1)
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: url), .open)
        XCTAssertEqual(harness.transport.readAheadEnded, 0)
        XCTAssertEqual(held.values.count, 1)
    }

    // MARK: A connection waits for the remembered path

    /// A connection for the selected instance's own host is not planned
    /// while the transport waits for the remembered path of the return;
    /// when the wait has ended each is planned once, over the path that
    /// then carries. Another host never waits. The return's row counts them.
    @MainActor
    func testAConnectionForTheInstanceWaitsForTheRememberedPathAndIsPlannedOnceOverIt() async throws {
        let (harness, _, target) = try await returnWithAHeldRead(holding: true)
        let transport = harness.transport
        let controller = harness.controller
        let authority = target.authority
        harness.clearPendingReturns(for: authority.host)
        transport.waitsForRememberedPathNow = true

        // Another host is planned at once: it never asks for the wait.
        let other = try XCTUnwrap(DirectAuthority(host: "elsewhere.example"))
        let otherPlan = await controller.planAfterRememberedPath(for: other)
        XCTAssertNil(otherPlan)
        XCTAssertEqual(transport.rememberedPathAsked, 0)

        let waiting = [0, 1].map { _ in
            Task { @MainActor () -> Bool in
                await controller.planAfterRememberedPath(for: authority)?.openDirect != nil
            }
        }
        try await eventually { transport.rememberedPathAsked == 2 }

        // The path stands, the window opens, and the wait ends.
        transport.report(.standing, for: target)
        XCTAssertEqual(transport.readAheadBegun, 1)
        transport.endRememberedPathWait()
        for connection in waiting {
            let overThePath = await connection.value
            XCTAssertTrue(overThePath)
        }
        // One that comes now is planned at once.
        let later = await controller.planAfterRememberedPath(for: authority)
        XCTAssertNotNil(later?.openDirect)
        XCTAssertEqual(transport.rememberedPathAsked, 2)

        // The return's row says how many waited.
        harness.enterBackground()
        let row = try XCTUnwrap(try harness.pendingReturnObjects(for: authority.host).last)
        XCTAssertEqual(row["waited"] as? Int, 2)
        XCTAssertNotNil(row["wait_ms"] as? Int)
    }

    /// In the background nothing is planned for a connection that waited:
    /// it is refused, not sent by the public name.
    @MainActor
    func testAConnectionThatWaitedIsRefusedWhenTheWaitEndsInTheBackground() async throws {
        let (harness, _, target) = try await returnWithAHeldRead(holding: true)
        let transport = harness.transport
        let controller = harness.controller
        let authority = target.authority
        transport.waitsForRememberedPathNow = true
        let waiting = Task { @MainActor () -> Bool in
            await controller.planAfterRememberedPath(for: authority) == nil
        }
        try await eventually { transport.rememberedPathAsked == 1 }
        // The return ends while it waits: its row counts it all the same.
        harness.clearPendingReturns(for: authority.host)
        harness.enterBackground()
        let row = try XCTUnwrap(try harness.pendingReturnObjects(for: authority.host).last)
        XCTAssertEqual(row["waited"] as? Int, 1)
        XCTAssertNotNil(row["wait_ms"] as? Int)
        transport.endRememberedPathWait(inForeground: false)
        let refused = await waiting.value
        XCTAssertTrue(refused)
    }

    /// The connection that waited is planned by the rules as they are at
    /// that moment: for an instance set to direct and relay only, and
    /// linked, over the path and never by the public name.
    @MainActor
    func testAConnectionThatWaitedIsPlannedByTheRulesOfThatMomentAlsoUnderTheStrictChoice() async throws {
        let baseline = try listeningSockets()
        let harness = try Harness(test: self)
        let controller = harness.controller
        let transport = harness.transport
        let url = try XCTUnwrap(URL(string: "https://team.service.example"))
        try await harness.signIn()
        controller.setDirectOnly(true, forInstanceURL: url)
        try await harness.select("instance-under-service")
        let target = try XCTUnwrap(transport.selections.last)
        _ = try harness.listenerPort(since: baseline)
        transport.currentPath = .ipv4
        transport.report(.usable(generation: "g1"), for: target)
        try await eventually { controller.isDirectOnlyLinked(forInstanceURL: url) }
        let authority = target.authority

        transport.waitsForRememberedPathNow = true
        let waiting = Task { @MainActor () -> [Bool] in
            let plan = await controller.planAfterRememberedPath(for: authority)
            return [plan != nil, plan?.openPublic == nil, plan?.openDirect != nil]
        }
        try await eventually { transport.rememberedPathAsked == 1 }
        transport.endRememberedPathWait()
        let waited = await waiting.value
        // As `plan` decides then: planned, with no tunnel candidate, over the path.
        XCTAssertEqual(waited, [true, true, true])
    }

    /// Without the page's word, or with too little of the return's hold
    /// left for the answer to reach the page inside it, nothing is begun.
    @MainActor
    func testAStandingPathIsNotBegunWithoutThePagesWordOrLateInTheHold() async throws {
        let silent = try await returnWithAHeldRead(holding: false)
        silent.harness.transport.report(.standing, for: silent.target)
        XCTAssertEqual(silent.harness.transport.readAheadBegun, 0)
        XCTAssertEqual(silent.held.values, [])

        // 750 ms into the second: less than the margin is left.
        let late = try await returnWithAHeldRead(holding: true)
        late.harness.probationTime.advance(550)
        await Task.yield()
        XCTAssertEqual(late.held.values, [])
        late.harness.transport.report(.standing, for: late.target)
        XCTAssertEqual(late.harness.transport.readAheadBegun, 0)
        XCTAssertEqual(late.held.values, [])

        // The word was given with the held read and taken back before the
        // path stood: another call of the page without it, a full load, or
        // a window the page opened.
        let revoked = try await returnWithAHeldRead(holding: true)
        revoked.harness.controller.pageWrites(held: false, for: revoked.harness.origin("instance-1"))
        revoked.harness.transport.report(.standing, for: revoked.target)
        XCTAssertEqual(revoked.harness.transport.readAheadBegun, 0)
        XCTAssertEqual(revoked.harness.transport.readAheadEnded, 0)

        // The page asked again, with its word, after the port was open: that call is answered
        // at once with the tunnel, so the page has heard a status since the held read. Nothing
        // is begun on the older call.
        let asked = try await returnWithAHeldRead(holding: true)
        let newer = asked.harness.requestStatus("instance-1")
        XCTAssertEqual(newer.values.count, 1)
        XCTAssertEqual(newer.values.first??.preferred, .tunnel)
        XCTAssertEqual(newer.values.first??.yesOwed, false)
        asked.harness.transport.report(.standing, for: asked.target)
        XCTAssertEqual(asked.harness.transport.readAheadBegun, 0)
        XCTAssertEqual(asked.held.values, [])
    }

    /// A page that calls again without the word while the yes is owed no
    /// longer holds its writes: the reading ahead is ended at once.
    @MainActor
    func testAPageThatNoLongerHoldsItsWritesEndsTheReadingAhead() async throws {
        let (harness, _, target) = try await returnWithAHeldRead(holding: true)
        harness.transport.report(.standing, for: target)
        XCTAssertEqual(harness.transport.readAheadBegun, 1)
        XCTAssertTrue(harness.status("instance-1").yesOwed)

        let url = harness.origin("instance-1").url
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: url), .held)
        harness.controller.pageWrites(held: false, for: harness.origin("instance-1"))
        XCTAssertEqual(harness.transport.readAheadEnded, 1)
        // The transport reports the path it closed as lost.
        harness.transport.currentPath = nil
        harness.transport.report(.lost(.superseded), for: target)
        let after = harness.status("instance-1")
        XCTAssertEqual(after.preferred, .tunnel)
        XCTAssertFalse(after.yesOwed)
        // A load that waited at the gate goes on.
        XCTAssertEqual(harness.controller.loadGate(forInstanceURL: url), .open)
        // And a second call without the word finds nothing more to end.
        harness.controller.pageWrites(held: false, for: harness.origin("instance-1"))
        XCTAssertEqual(harness.transport.readAheadEnded, 1)
    }
}
