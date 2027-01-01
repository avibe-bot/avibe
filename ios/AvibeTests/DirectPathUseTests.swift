import XCTest
@testable import Avibe

/// Seconds the tests move by hand.
final class DirectPathUseTestClock: @unchecked Sendable {
    private let lock = NSLock()
    private var value = 600

    var now: Int {
        get { lock.withLock { value } }
        set { lock.withLock { value = newValue } }
    }
}

final class DirectPathUseTests: XCTestCase {
    private typealias Connection = DirectPathUseConnection

    private func record(
        _ direct: DirectRaceRecord.Leg,
        _ publicOrigin: DirectRaceRecord.Leg,
        _ winner: DirectRelayBackend?,
        sticky: Bool = false
    ) -> DirectRaceRecord {
        DirectRaceRecord(direct: direct, publicOrigin: publicOrigin, winner: winner, path: .relay, sticky: sticky)
    }

    /// One account's store and one instance: whose connections are counted.
    private let scope = DirectPathUse.Scope(store: UUID(), host: "instance-one.example")

    private func object(_ report: DirectPathUse.Report) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: Data(report.json.utf8)) as? [String: Any])
    }

    func testAConnectionIsReadFromTheListenersRecordAndThePlansOwnFacts() {
        XCTAssertEqual(
            Connection(record: record(.ready(120), .cancelled, .direct), carried: .direct, strict: false, tunnelOnly: false),
            Connection(carrier: .direct, plan: .raced, readyMs: 120)
        )
        XCTAssertEqual(
            Connection(record: record(.cancelled, .ready(80), .publicOrigin), carried: .publicOrigin, strict: false, tunnelOnly: false),
            Connection(carrier: .tunnel, plan: .raced, readyMs: 80)
        )
        // No direct candidate: for want of a path, or because there is no
        // direct session for the host at all.
        XCTAssertEqual(
            Connection(record: record(.none, .ready(70), .publicOrigin), carried: .publicOrigin, strict: false, tunnelOnly: false),
            Connection(carrier: .tunnel, plan: .noDirect, readyMs: 70)
        )
        XCTAssertEqual(
            Connection(record: record(.none, .ready(70), .publicOrigin), carried: .publicOrigin, strict: false, tunnelOnly: true),
            Connection(carrier: .tunnel, plan: .tunnelOnly, readyMs: 70)
        )
        // A sticky attempt that missed its bound, carried by the tunnel.
        XCTAssertEqual(
            Connection(
                record: record(.timedOut, .ready(90), .publicOrigin, sticky: true),
                carried: .publicOrigin, strict: false, tunnelOnly: false
            ),
            Connection(carrier: .tunnel, plan: .sticky, readyMs: 90, directTimedOut: true)
        )
        // A race the direct leg won, and the listener gave the connection
        // up all the same: nothing carried it, and no time is kept for it.
        XCTAssertEqual(
            Connection(record: record(.ready(120), .cancelled, .direct), carried: nil, strict: false, tunnelOnly: false),
            Connection(carrier: .none, plan: .raced)
        )
        // Strict, and the direct leg failed: nothing carried it.
        XCTAssertEqual(
            Connection(record: record(.failed, .none, nil), carried: nil, strict: true, tunnelOnly: false),
            Connection(carrier: .none, plan: .strict, directFailed: true)
        )
    }

    func testAPathIsNamedInTheInstancesWords() {
        XCTAssertEqual(DirectPathUse.Path(kind: nil, local: nil), DirectPathUse.Path.none)
        XCTAssertEqual(DirectPathUse.Path(kind: .relay, local: nil), .relay)
        XCTAssertEqual(DirectPathUse.Path(kind: .ipv4, local: true), .lan)
        XCTAssertEqual(DirectPathUse.Path(kind: .ipv6, local: false), .punched)
        // An address path whose class is not known yet is never called LAN.
        XCTAssertEqual(DirectPathUse.Path(kind: .ipv4, local: nil), .punched)
    }

    func testAMinuteIsReportedOnceItIsOverWithExactlyTheInstancesKeys() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: nil)
        use.connection(Connection(carrier: .direct, plan: .raced, readyMs: 120), scope: scope, path: .relay)
        use.connection(Connection(carrier: .tunnel, plan: .raced, readyMs: 80), scope: scope, path: .relay)
        use.connection(Connection(carrier: .tunnel, plan: .raced, readyMs: 60), scope: scope, path: .relay)
        use.connection(Connection(carrier: .tunnel, plan: .sticky, readyMs: 90, directTimedOut: true), scope: scope, path: .relay)
        use.connection(Connection(carrier: .none, plan: .strict, directFailed: true), scope: scope, path: .relay)
        use.connection(Connection(carrier: .tunnel, plan: .noDirect, readyMs: 30), scope: scope, path: .none)
        use.handover(refused: .otherDocuments, scope: scope, path: .relay)
        use.handover(refused: .otherDocuments, scope: scope, path: .relay)
        use.handover(refused: .notUsable, scope: scope, path: .relay)
        use.handover(refused: nil, scope: scope, path: .relay)
        use.retired(.background, scope: scope, path: .relay)
        // Nothing while the minute is still counting.
        XCTAssertEqual(use.pending(for: scope), [])

        clock.now += 60
        use.connection(Connection(carrier: .direct, plan: .raced, readyMs: 10), scope: scope, path: .lan)
        let first = use.pending(for: scope)
        XCTAssertEqual(first.map(\.path), [.none, .relay])
        XCTAssertEqual(
            first[1].json,
            "{\"client\":\"ios\",\"path\":\"relay\",\"handover_rule\":\"other_documents\",\"retired_rule\":\"background\""
                + ",\"age_min\":1,\"direct\":1,\"tunnel\":3,\"raced\":3,\"direct_won\":1,\"tunnel_won\":2"
                + ",\"no_direct\":0,\"sticky\":1,\"strict\":1,\"tunnel_only\":0,\"direct_failed\":1,\"direct_timed_out\":1"
                + ",\"direct_ms\":120,\"tunnel_ms\":80"
                + ",\"handover_asked\":4,\"handover_done\":1,\"handover_refused\":3,\"retired\":1}"
        )
        // Exactly the keys the instance requires (`_PATH_USE_KEYS` in
        // vibe/direct_rendezvous.py): one more or one fewer and it ignores
        // the whole report.
        XCTAssertEqual(
            Set(try object(first[0]).keys),
            [
                "client", "age_min", "path", "handover_rule", "retired_rule",
                "direct", "tunnel", "raced", "direct_won", "tunnel_won", "no_direct", "sticky", "strict",
                "tunnel_only", "direct_failed", "direct_timed_out", "handover_asked", "handover_done",
                "handover_refused", "retired", "direct_ms", "tunnel_ms",
            ]
        )
        XCTAssertEqual(try object(first[0])["no_direct"] as? Int, 1)
        XCTAssertEqual(try object(first[0])["handover_rule"] as? String, "none")

        // Asking changed nothing: a request that failed reports them again,
        // older by then.
        clock.now += 120
        let again = use.pending(for: scope)
        XCTAssertEqual(again.map(\.path), [.none, .relay, .lan])
        XCTAssertEqual(try object(again[1])["age_min"] as? Int, 3)
        // Answered: gone, and the others stay.
        use.answered(first)
        XCTAssertEqual(use.pending(for: scope).map(\.path), [.lan])
        use.answered(use.pending(for: scope))
        XCTAssertEqual(use.pending(for: scope), [])
    }

    /// The App's build rides each entry as `app` when the instance would
    /// accept it (1–32 printable ASCII characters), escaped for JSON; an
    /// unknown or unacceptable build sends no `app` at all.
    func testEachEntryCarriesTheAppsBuildWhenItIsAcceptable() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: "57.1")
        use.connection(Connection(carrier: .direct, plan: .raced, readyMs: 12), scope: scope, path: .lan)
        clock.now += 60
        let entry = try object(XCTUnwrap(use.pending(for: scope).first))
        XCTAssertEqual(entry["app"] as? String, "57.1")
        XCTAssertEqual(entry.count, 23)
        XCTAssertTrue(try XCTUnwrap(use.pending(for: scope).first).json.hasSuffix(",\"retired\":0,\"app\":\"57.1\"}"))

        let quoted = DirectPathUse(seconds: { clock.now }, app: #"a"b\c"#)
        quoted.connection(Connection(carrier: .tunnel, plan: .noDirect, readyMs: 3), scope: scope, path: .none)
        clock.now += 60
        XCTAssertEqual(try object(XCTUnwrap(quoted.pending(for: scope).first))["app"] as? String, #"a"b\c"#)

        XCTAssertEqual(DirectPathUse.acceptedBuild("3.2.9-rc.4"), "3.2.9-rc.4")
        XCTAssertEqual(DirectPathUse.acceptedBuild(String(repeating: "9", count: 32))?.count, 32)
        XCTAssertNil(DirectPathUse.acceptedBuild(""))
        XCTAssertNil(DirectPathUse.acceptedBuild(String(repeating: "9", count: 33)))
        XCTAssertNil(DirectPathUse.acceptedBuild("57.1\n"))
        XCTAssertNil(DirectPathUse.acceptedBuild("版本"))
        XCTAssertNil(DirectPathUse(app: "").app)
        XCTAssertNil(DirectPathUse(app: nil).app)
    }

    func testCountsStayWithTheirOwnInstanceAndAccount() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: nil)
        let other = DirectPathUse.Scope(store: scope.store, host: "instance-two.example")
        let nextAccount = DirectPathUse.Scope(store: UUID(), host: scope.host)
        use.connection(Connection(carrier: .direct, plan: .raced, readyMs: 20), scope: scope, path: .lan)
        use.connection(Connection(carrier: .tunnel, plan: .tunnelOnly, readyMs: 90), scope: other, path: .none)
        use.handover(refused: .notUsable, scope: other, path: .none)
        clock.now += 60
        // A request to one instance carries that instance's minutes only.
        let mine = use.pending(for: scope)
        XCTAssertEqual(mine.map(\.path), [.lan])
        XCTAssertEqual(try object(mine[0])["tunnel_only"] as? Int, 0)
        let theirs = use.pending(for: other)
        XCTAssertEqual(theirs.map(\.path), [DirectPathUse.Path.none])
        XCTAssertEqual(try object(theirs[0])["tunnel_only"] as? Int, 1)
        XCTAssertEqual(try object(theirs[0])["handover_refused"] as? Int, 1)
        // The same host under another account's store has none of them.
        XCTAssertEqual(use.pending(for: nextAccount), [])
        // Answering one instance's leaves the other's.
        use.answered(mine)
        XCTAssertEqual(use.pending(for: scope), [])
        XCTAssertEqual(use.pending(for: other).count, 1)
        // An account change drops everything.
        use.removeAll()
        XCTAssertEqual(use.pending(for: other), [])
    }

    /// A hand-over's own record: what it closed and kept, how long it took
    /// and what refused it, in exactly the seven keys the instance accepts
    /// (`log_handovers` in vibe/direct_rendezvous.py), oldest first.
    func testEachHandoverIsRecordedWithExactlyTheInstancesKeys() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: nil)
        XCTAssertEqual(use.pendingHandovers(for: scope).json, [])

        // Taken, and it moved part: one closed, two busy ones kept, after
        // 2.4 s of waiting for them to go quiet.
        use.handoverAnswered(
            .done(closed: 1, kept: 2), refusedBy: .sole, took: .milliseconds(2_400), scope: scope, path: .punched
        )
        clock.now += 7
        // Refused for a window the page opened, at once.
        use.handoverAnswered(
            .skipped(.otherDocuments), refusedBy: .child, took: .microseconds(300), scope: scope, path: .lan
        )
        // Refused because the path was not usable: no document is named,
        // whatever the caller passed.
        use.handoverAnswered(.skipped(.notUsable), refusedBy: .runtime, took: .zero, scope: scope, path: .none)
        clock.now += 3

        let report = use.pendingHandovers(for: scope)
        XCTAssertEqual(report.json, [
            #"{"age_s":12,"ms":2400,"refused":"none","other":"none","closed":1,"kept":2,"path":"punched"}"#,
            #"{"age_s":3,"ms":0,"refused":"other_documents","other":"child","closed":0,"kept":0,"path":"lan"}"#,
            #"{"age_s":3,"ms":0,"refused":"not_usable","other":"none","closed":0,"kept":0,"path":"none"}"#,
        ])
        for entry in report.json {
            let object = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(entry.utf8)) as? [String: Any])
            XCTAssertEqual(Set(object.keys), ["age_s", "ms", "refused", "other", "closed", "kept", "path"])
        }
        // Asking changes nothing; an answered request ends them.
        XCTAssertEqual(use.pendingHandovers(for: scope).json, report.json)
        use.answered(report)
        XCTAssertEqual(use.pendingHandovers(for: scope).json, [])

        // The oldest ask is first, also when it was answered last: a window
        // was refused at once while the page's own hand-over, asked three
        // seconds before, still waited for its connections to go quiet.
        use.handoverAnswered(.skipped(.otherDocuments), refusedBy: .runtime, took: .zero, scope: scope, path: .lan)
        clock.now += 1
        use.handoverAnswered(.done(closed: 2, kept: 0), refusedBy: .sole, took: .seconds(3), scope: scope, path: .lan)
        XCTAssertEqual(use.pendingHandovers(for: scope).json, [
            #"{"age_s":3,"ms":3000,"refused":"none","other":"none","closed":2,"kept":0,"path":"lan"}"#,
            #"{"age_s":1,"ms":0,"refused":"other_documents","other":"runtime","closed":0,"kept":0,"path":"lan"}"#,
        ])
    }

    /// The instance accepts a document's kind with `other_documents` and
    /// only with it, and ignores the whole list otherwise: a refusal for
    /// another document always names one, `unknown` when the App could not
    /// tell, and every kind is one of the instance's words.
    func testARefusalForAnotherDocumentAlwaysNamesOne() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: nil)
        let kinds: [DirectOtherDocument] = [.sole, .child, .runtime, .unloaded, .unknown]
        for kind in kinds {
            use.handoverAnswered(.skipped(.otherDocuments), refusedBy: kind, took: .zero, scope: scope, path: .relay)
        }
        let sent = try use.pendingHandovers(for: scope).json.map {
            try XCTUnwrap((JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any])?["other"] as? String)
        }
        XCTAssertEqual(sent, ["unknown", "child", "runtime", "unloaded", "unknown"])
    }

    func testHandoversStayWithTheirOwnInstanceAndAreBounded() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: nil)
        let other = DirectPathUse.Scope(store: scope.store, host: "instance-two.example")
        func closed(_ report: DirectPathUse.HandoverReport) throws -> [Int] {
            try report.json.map {
                try XCTUnwrap((JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any])?["closed"] as? Int)
            }
        }
        // Many for one instance: its newest eight are kept, oldest first,
        // and they push out nothing of another instance's.
        use.handoverAnswered(.done(closed: 100, kept: 0), refusedBy: .sole, took: .zero, scope: other, path: .lan)
        for index in 0..<40 {
            use.handoverAnswered(.done(closed: index, kept: 0), refusedBy: .sole, took: .zero, scope: scope, path: .lan)
        }
        XCTAssertEqual(try closed(use.pendingHandovers(for: scope)), Array(32..<40))
        // Another instance's request carries only its own, and answering it
        // ends only its own.
        let theirs = use.pendingHandovers(for: other)
        XCTAssertEqual(try closed(theirs), [100])
        use.answered(theirs)
        XCTAssertEqual(use.pendingHandovers(for: other).json, [])
        XCTAssertEqual(use.pendingHandovers(for: scope).json.count, DirectPathUse.handoverLimit)

        // Over every instance no more than `handoversKept`: the oldest go.
        for index in 0..<5 {
            let scope = DirectPathUse.Scope(store: scope.store, host: "instance-\(index).example")
            for _ in 0..<DirectPathUse.handoverLimit {
                use.handoverAnswered(.skipped(.notUsable), refusedBy: .sole, took: .zero, scope: scope, path: .none)
            }
        }
        XCTAssertEqual(use.pendingHandovers(for: scope).json, [])
        XCTAssertEqual(
            (0..<5).map { index in
                use.pendingHandovers(for: DirectPathUse.Scope(store: scope.store, host: "instance-\(index).example")).json.count
            },
            [0, 8, 8, 8, 8]
        )

        // The age is from the ask, never more than the instance accepts,
        // and one older than that is dropped unsent.
        let late = DirectPathUse.Scope(store: scope.store, host: "instance-late.example")
        use.handoverAnswered(.done(closed: 0, kept: 1), refusedBy: .sole, took: .seconds(3), scope: late, path: .lan)
        clock.now += DirectPathUse.maxHandoverAgeSeconds - 3
        XCTAssertTrue(try XCTUnwrap(use.pendingHandovers(for: late).json.first).hasPrefix(#"{"age_s":86400,"ms":3000,"#))
        clock.now += 1
        XCTAssertEqual(use.pendingHandovers(for: late).json, [])

        // An account change drops them all.
        use.handoverAnswered(.done(closed: 0, kept: 0), refusedBy: .sole, took: .zero, scope: scope, path: .lan)
        use.removeAll()
        XCTAssertEqual(use.pendingHandovers(for: scope).json, [])
    }

    /// `path_guard`: one row for a finished minute that had a probation
    /// note, with exactly the keys the instance requires and a level and a
    /// reason that agree; carried until answered, never the minute still
    /// running, and only this instance's.
    func testTheProbationLevelIsReportedPerFinishedMinuteUntilAnswered() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: nil)
        let other = DirectPathUse.Scope(store: scope.store, host: "instance-two.example")
        func rows(_ report: DirectPathUse.GuardReport) throws -> [[String: Any]] {
            try report.json.map {
                try XCTUnwrap(JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any])
            }
        }

        // Two links held in one minute, the second on another kind of path.
        use.probation(scope: scope, path: .lan, levelSeconds: 30, rose: .adopted, held: true)
        use.probation(scope: scope, path: .punched, levelSeconds: 600, rose: .probation, held: true)
        use.probation(scope: scope, path: .punched, levelSeconds: 600, rose: .probation, held: false)
        use.probation(scope: other, path: .relay, levelSeconds: 30, rose: .adopted, held: false)
        // The minute is not over: nothing yet.
        XCTAssertEqual(use.pendingGuard(for: scope).json, [])

        clock.now += 120
        let pending = use.pendingGuard(for: scope)
        XCTAssertEqual(
            pending.json,
            [#"{"client":"ios","age_min":2,"path":"punched","guard_level_s":600,"guard_rose":"probation","held":2}"#]
        )
        XCTAssertEqual(try rows(use.pendingGuard(for: other)).first?["path"] as? String, "relay")
        // Asking changes nothing; an answer ends it, for its own instance.
        XCTAssertEqual(use.pendingGuard(for: scope).json, pending.json)
        use.answered(pending)
        XCTAssertEqual(use.pendingGuard(for: scope).json, [])
        XCTAssertEqual(use.pendingGuard(for: other).json.count, 1)

        // A level and a reason that do not agree are never sent: one such
        // row would cost the request its whole list.
        use.probation(scope: scope, path: .lan, levelSeconds: 0, rose: .adopted, held: true)
        clock.now += 60
        use.probation(scope: scope, path: .lan, levelSeconds: 30, rose: .none, held: false)
        clock.now += 60
        use.probation(scope: scope, path: .lan, levelSeconds: 0, rose: .none, held: false)
        clock.now += 60
        XCTAssertEqual(
            use.pendingGuard(for: scope).json,
            [#"{"client":"ios","age_min":1,"path":"lan","guard_level_s":0,"guard_rose":"none","held":0}"#]
        )

        // At most ten rows, the newest; and an account change drops them.
        for _ in 0..<14 {
            use.probation(scope: scope, path: .lan, levelSeconds: 30, rose: .adopted, held: true)
            clock.now += 60
        }
        let many = try rows(use.pendingGuard(for: scope))
        XCTAssertEqual(many.count, DirectPathUse.guardLimit)
        XCTAssertEqual(many.first?["age_min"] as? Int, 10)
        XCTAssertEqual(many.last?["age_min"] as? Int, 1)
        use.removeAll()
        XCTAssertEqual(use.pendingGuard(for: scope).json, [])
        XCTAssertEqual(use.pendingGuard(for: other).json, [])
    }

    /// Every cause the transport gives for a loss has its own word in the
    /// report, and each is one the instance accepts for `retired_rule`.
    func testEveryLossCauseIsReportedByItsOwnWord() throws {
        let accepted: Set<String> = [
            "idle", "connection_ended", "timeout", "revocation", "closed_by_peer", "not_ready", "lease",
            "superseded", "network_change", "other", "background",
        ]
        XCTAssertEqual(Set(DirectPathUse.RetiredRule.allCases.map(\.rawValue)), accepted)
        let causes: [DirectLossCause] = [
            .idle, .connectionEnded, .probeTimeout, .revocation, .closedByPeer, .notReady, .leaseExpired,
            .superseded, .networkChange, .withdrawn,
        ]
        for cause in causes {
            XCTAssertEqual(DirectPathUse.RetiredRule(cause).rawValue, cause.rawValue)
        }
        // What the binding says of a closed connection, in both its forms.
        XCTAssertEqual(DirectLossCause(closeText: "timed out"), .idle)
        XCTAssertEqual(DirectLossCause(closeText: "TimedOut"), .idle)
        XCTAssertEqual(DirectLossCause(closeText: "closed by peer: admission ended (code 1)"), .revocation)
        XCTAssertEqual(DirectLossCause(closeText: "closed by peer: idle (code 2)"), .closedByPeer)
        XCTAssertEqual(DirectLossCause(closeText: "ApplicationClosed(ApplicationClose { error_code: 2, reason: b\"idle\" })"), .closedByPeer)
        XCTAssertEqual(DirectLossCause(closeText: "closed"), .withdrawn)
        XCTAssertEqual(DirectLossCause(closeText: "LocallyClosed"), .withdrawn)
        XCTAssertEqual(DirectLossCause(closeText: "reset by peer"), .connectionEnded)
        XCTAssertEqual(DirectLossCause(closeText: ""), .connectionEnded)
        // Only a death of the path is one the probation rule counts.
        XCTAssertEqual(causes.filter { $0.linkEnd == .lost }, [.idle, .connectionEnded, .probeTimeout])
    }

    func testWhatIsKeptAndSentIsBounded() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: nil)
        for minute in 0..<40 {
            clock.now += 60
            use.retired(.idle, scope: scope, path: minute % 2 == 0 ? .lan : .punched)
        }
        clock.now += 60
        // At most ten in one request, the oldest kept first.
        let many = use.pending(for: scope)
        XCTAssertEqual(many.count, DirectPathUse.reportLimit)
        XCTAssertEqual(try object(many[0])["age_min"] as? Int, DirectPathUse.kept)
        XCTAssertEqual(try object(many[0])["retired_rule"] as? String, "idle")
        // At most thirty kept: the oldest ten were dropped.
        var total = 0
        while true {
            let next = use.pending(for: scope)
            if next.isEmpty {
                break
            }
            total += next.count
            use.answered(next)
        }
        XCTAssertEqual(total, DirectPathUse.kept)

        // A minute older than the instance accepts is dropped unsent.
        use.retired(.superseded, scope: scope, path: .relay)
        clock.now += 60 * (DirectPathUse.maxAgeMinutes + 2)
        XCTAssertEqual(use.pending(for: scope), [])

        // A minute's median is of the times kept, and the counts are of all.
        for ms in 0..<100 {
            use.connection(Connection(carrier: .direct, plan: .raced, readyMs: ms), scope: scope, path: .lan)
        }
        clock.now += 60
        let busy = try object(try XCTUnwrap(use.pending(for: scope).first))
        XCTAssertEqual(busy["direct"] as? Int, 100)
        XCTAssertEqual(busy["direct_ms"] as? Int, 15)
        XCTAssertEqual(DirectPathUse.median([]), 0)
        XCTAssertEqual(DirectPathUse.median([9, 1, 5, 7]), 5)
    }

    func testPageLoadsReloadReasonsAndStreamReconnectsAreCountedPerMinuteAndOmittedWhenZero() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: "57.1")
        let other = DirectPathUse.Scope(store: scope.store, host: "instance-two.example")

        // A quiet minute with only a connection carries none of the new keys.
        use.connection(Connection(carrier: .direct, plan: .raced, readyMs: 12), scope: scope, path: .lan)
        clock.now += 60
        let quiet = try object(XCTUnwrap(use.pending(for: scope).first))
        XCTAssertNil(quiet["page_loads"])
        XCTAssertNil(quiet["stream_reconnects"])
        use.answered(use.pending(for: scope))

        // A minute with page loads (fg and bg), page-initiated reload reasons,
        // and live-stream reconnects records every reason in its own bounded key.
        use.pageLoad(.first, foreground: true, scope: scope, path: .lan)
        use.pageLoad(.processEnded, foreground: false, scope: scope, path: .lan)
        use.pageLoad(.cutWhileLoading, foreground: true, scope: scope, path: .lan)
        use.pageLoad(.staleReplacement, foreground: true, scope: scope, path: .lan)
        use.pageLoad(.return, foreground: true, scope: scope, path: .lan)
        use.pageLoad(.user, foreground: true, scope: scope, path: .lan)
        use.pageLoad(.other, foreground: false, scope: scope, path: .lan)
        use.pageReload(.upgradeReload, scope: scope, path: .lan)
        use.pageReload(.loginRedirect, scope: scope, path: .lan)
        use.pageReload(.errorReload, scope: scope, path: .lan)
        use.streamReconnect(.linkEnded, scope: scope, path: .lan)
        use.streamReconnect(.error, scope: scope, path: .lan)
        use.streamReconnect(.liveness, scope: scope, path: .lan)
        use.streamReconnect(.other, scope: scope, path: .lan)
        use.pageLoad(.first, foreground: true, scope: other, path: .none)

        // Still running: nothing pending yet.
        XCTAssertEqual(use.pending(for: scope), [])

        clock.now += 60
        let report = try XCTUnwrap(use.pending(for: scope).first)
        let decoded = try object(report)
        XCTAssertEqual(decoded["page_loads"] as? Int, 7)
        XCTAssertEqual(decoded["load_fg"] as? Int, 5)
        XCTAssertEqual(decoded["load_bg"] as? Int, 2)
        XCTAssertEqual(decoded["load_first_fg"] as? Int, 1)
        XCTAssertNil(decoded["load_first_bg"])
        XCTAssertEqual(decoded["load_process_ended_bg"] as? Int, 1)
        XCTAssertNil(decoded["load_process_ended_fg"])
        XCTAssertEqual(decoded["load_cut_while_loading_fg"] as? Int, 1)
        XCTAssertEqual(decoded["load_stale_replacement_fg"] as? Int, 1)
        XCTAssertEqual(decoded["load_return_fg"] as? Int, 1)
        XCTAssertEqual(decoded["load_user_fg"] as? Int, 1)
        XCTAssertEqual(decoded["load_other_bg"] as? Int, 1)
        XCTAssertEqual(decoded["page_upgrade_reload"] as? Int, 1)
        XCTAssertEqual(decoded["page_login_redirect"] as? Int, 1)
        XCTAssertEqual(decoded["page_error_reload"] as? Int, 1)
        XCTAssertEqual(decoded["stream_reconnects"] as? Int, 4)
        XCTAssertEqual(decoded["stream_link_ended"] as? Int, 1)
        XCTAssertEqual(decoded["stream_error"] as? Int, 1)
        XCTAssertEqual(decoded["stream_liveness"] as? Int, 1)
        XCTAssertEqual(decoded["stream_other"] as? Int, 1)

        // Scope isolation and account change clear.
        let theirs = try object(XCTUnwrap(use.pending(for: other).first))
        XCTAssertEqual(theirs["page_loads"] as? Int, 1)
        XCTAssertEqual(theirs["load_first_fg"] as? Int, 1)
        XCTAssertNil(theirs["stream_reconnects"])
        use.removeAll()
        XCTAssertEqual(use.pending(for: scope), [])
        XCTAssertEqual(use.pending(for: other), [])
    }

    func testAReturnRowNamesWhatWasMissingOnlyWhenSomethingWas() {
        let missing = DirectReturnRecord(
            ageSeconds: 3, bg: .off, usableMs: 700, endMs: 900, result: .otherOnly, lack: .account
        ).json(app: "105.1")
        XCTAssertTrue(missing.hasSuffix(#","result":"other_only","lack":"account","app":"105.1"}"#), missing)
        let whole = DirectReturnRecord(
            ageSeconds: 3, bg: .off, usableMs: 700, prefMs: 700, endMs: 900, result: .direct
        ).json(app: "105.1")
        XCTAssertFalse(whole.contains("lack"), whole)
        // A connection that waited for the remembered path is counted, with the longest wait;
        // a row without one says nothing of it.
        XCTAssertFalse(whole.contains("waited"), whole)
        let waitedRow = DirectReturnRecord(
            ageSeconds: 3, bg: .off, usableMs: 80, endMs: 900, result: .direct, waited: 2, waitMs: 61
        ).json(app: "108.1")
        XCTAssertTrue(waitedRow.hasSuffix(#","result":"direct","waited":2,"wait_ms":61,"app":"108.1"}"#), waitedRow)
        let capped = DirectReturnRecord(
            ageSeconds: 3, bg: .off, usableMs: 80, endMs: 900, result: .direct, waited: 500, waitMs: 61
        ).json(app: "108.1")
        XCTAssertTrue(capped.contains(#""waited":99,"#), capped)
    }

    func testReturnRecordsEncodeExactInstanceContractAndClampBounds() throws {
        let clock = DirectPathUseTestClock()
        let validAppUse = DirectPathUse(seconds: { clock.now }, app: "92.2")
        let record = DirectReturnRecord(
            ageSeconds: 99_999,
            bg: .reopened,
            offMs: 0,
            bindMs: 45,
            onMs: 46,
            selectMs: 46,
            usableMs: 355,
            prefMs: 356,
            releaseMs: 356,
            reason: .preference,
            oldPublic: 1,
            connectMs: 52,
            backend: .public,
            firstMs: 700_000,
            endMs: -50,
            result: .direct
        )
        validAppUse.recordReturn(record, scope: scope)
        let rows = validAppUse.takePendingReturns(for: scope)
        XCTAssertEqual(rows.count, 1)

        let decoded = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(rows[0].utf8)) as? [String: Any]
        )
        let expectedKeys: Set<String> = [
            "client", "age_s", "bg", "off_ms", "bind_ms", "on_ms", "select_ms",
            "usable_ms", "pref_ms", "release_ms", "reason", "old_public",
            "connect_ms", "backend", "first_ms", "end_ms", "result", "app",
        ]
        XCTAssertEqual(Set(decoded.keys), expectedKeys)
        XCTAssertEqual(decoded["client"] as? String, "ios")
        XCTAssertEqual(decoded["app"] as? String, "92.2")
        XCTAssertEqual(decoded["age_s"] as? Int, 86_400)
        XCTAssertEqual(decoded["bg"] as? String, "reopened")
        XCTAssertEqual(decoded["off_ms"] as? Int, 0)
        XCTAssertEqual(decoded["bind_ms"] as? Int, 45)
        XCTAssertEqual(decoded["on_ms"] as? Int, 46)
        XCTAssertEqual(decoded["select_ms"] as? Int, 46)
        XCTAssertEqual(decoded["usable_ms"] as? Int, 355)
        XCTAssertEqual(decoded["pref_ms"] as? Int, 356)
        XCTAssertEqual(decoded["release_ms"] as? Int, 356)
        XCTAssertEqual(decoded["reason"] as? String, "pref")
        XCTAssertEqual(decoded["old_public"] as? Int, 1)
        XCTAssertEqual(decoded["connect_ms"] as? Int, 52)
        XCTAssertEqual(decoded["backend"] as? String, "public")
        XCTAssertEqual(decoded["first_ms"] as? Int, 600_000)
        XCTAssertEqual(decoded["end_ms"] as? Int, -1)
        XCTAssertEqual(decoded["result"] as? String, "direct")

        // Invalid app strings (non-digit/dot, empty, > 32 chars) omit `app`
        // rather than emitting a value the strict instance parser rejects.
        for badApp in ["", "92.2-beta", "v92.2", String(repeating: "1", count: 33)] {
            let badUse = DirectPathUse(seconds: { clock.now }, app: badApp)
            badUse.recordReturn(DirectReturnRecord(ageSeconds: -5, bg: .off, oldPublic: 9, result: .idle), scope: scope)
            let row = try XCTUnwrap(
                JSONSerialization.jsonObject(with: Data(XCTUnwrap(badUse.takePendingReturns(for: scope).first).utf8)) as? [String: Any]
            )
            XCTAssertNil(row["app"], "non-conforming app string must be omitted: \(badApp)")
            XCTAssertEqual(row["age_s"] as? Int, 0)
            XCTAssertEqual(row["old_public"] as? Int, -1)
        }

        // Closed alphabets match `vibe/direct_rendezvous.py` `_RETURN_WORDS`.
        XCTAssertEqual(DirectReturnRecord.BackgroundFailover.off.rawValue, "off")
        XCTAssertEqual(DirectReturnRecord.BackgroundFailover.kept.rawValue, "kept")
        XCTAssertEqual(DirectReturnRecord.BackgroundFailover.reopened.rawValue, "reopened")
        XCTAssertEqual(DirectReturnRecord.ReleaseReason.bind.rawValue, "bind")
        XCTAssertEqual(DirectReturnRecord.ReleaseReason.preference.rawValue, "pref")
        XCTAssertEqual(DirectReturnRecord.ReleaseReason.negative.rawValue, "negative")
        XCTAssertEqual(DirectReturnRecord.ReleaseReason.deadline.rawValue, "deadline")
        XCTAssertEqual(DirectReturnRecord.ReleaseReason.stale.rawValue, "stale")
        XCTAssertEqual(DirectReturnRecord.ReleaseReason.none.rawValue, "none")
        XCTAssertEqual(DirectReturnRecord.Backend.public.rawValue, "public")
        XCTAssertEqual(DirectReturnRecord.Backend.direct.rawValue, "direct")
        XCTAssertEqual(DirectReturnRecord.Backend.none.rawValue, "none")
        XCTAssertEqual(DirectReturnRecord.Result.direct.rawValue, "direct")
        XCTAssertEqual(DirectReturnRecord.Result.otherOnly.rawValue, "other_only")
        XCTAssertEqual(DirectReturnRecord.Result.idle.rawValue, "idle")
        XCTAssertEqual(DirectReturnRecord.Result.unknown.rawValue, "unknown")
    }

    func testReturnRecordsAreScopedBoundedToEightAndClearedByAckOrAccountChange() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: "92.2")
        let otherHost = DirectPathUse.Scope(store: scope.store, host: "instance-two.example")
        let otherStore = DirectPathUse.Scope(store: UUID(), host: scope.host)

        // Cap at 8: oldest dropped, newest 8 kept oldest-first.
        for idx in 1...10 {
            use.recordReturn(DirectReturnRecord(ageSeconds: idx, bg: .off, endMs: idx * 100, result: .idle), scope: scope)
        }
        // Scoped strictly: taking from other scopes finds nothing and leaves
        // `scope`'s 8 rows intact.
        XCTAssertEqual(use.takePendingReturns(for: otherHost), [])
        XCTAssertEqual(use.takePendingReturns(for: otherStore), [])

        let firstTake = use.takePendingReturns(for: scope)
        XCTAssertEqual(firstTake.count, DirectPathUse.returnLimit)
        let ages = try firstTake.map { row -> Int in
            let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(row.utf8)) as? [String: Any])
            return try XCTUnwrap(obj["age_s"] as? Int)
        }
        XCTAssertEqual(ages, Array(3...10))
        // Claiming drains `scope` atomically so a second take returns nothing.
        XCTAssertEqual(use.takePendingReturns(for: scope), [])

        // Taking `scope` leaves another scope's records untouched.
        use.recordReturn(DirectReturnRecord(ageSeconds: 77, bg: .kept, endMs: 500, result: .otherOnly), scope: otherHost)
        use.recordReturn(DirectReturnRecord(ageSeconds: 78, bg: .off, endMs: 500, result: .idle), scope: scope)
        XCTAssertEqual(use.takePendingReturns(for: scope).count, 1)
        XCTAssertEqual(use.takePendingReturns(for: otherHost).count, 1)

        // Account change drops everything.
        use.recordReturn(DirectReturnRecord(ageSeconds: 88, bg: .reopened, endMs: 500, result: .unknown), scope: otherStore)
        use.recordReturn(DirectReturnRecord(ageSeconds: 89, bg: .off, endMs: 500, result: .idle), scope: otherHost)
        use.removeAll()
        XCTAssertEqual(use.takePendingReturns(for: otherHost), [])
        XCTAssertEqual(use.takePendingReturns(for: otherStore), [])
    }

    func testFailedRendezvousFetchDiscardsAttemptedReturnRecordsWithoutRetry() async throws {
        final class ContinuationGate: @unchecked Sendable {
            private let lock = NSLock()
            private var continuation: CheckedContinuation<Void, Never>?
            private var resumed = false

            func wait() async {
                await withCheckedContinuation { cont in
                    let alreadyResumed: Bool = lock.withLock {
                        if resumed { return true }
                        continuation = cont
                        return false
                    }
                    if alreadyResumed {
                        cont.resume()
                    }
                }
            }

            func open() {
                let cont: CheckedContinuation<Void, Never>? = lock.withLock {
                    resumed = true
                    let existing = continuation
                    continuation = nil
                    return existing
                }
                cont?.resume()
            }
        }

        final class LateResultBox: @unchecked Sendable {
            private let lock = NSLock()
            private var stored: [String] = []
            func set(_ rows: [String]) { lock.withLock { stored = rows } }
            var value: [String] { lock.withLock { stored } }
        }

        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: "92.2")
        let targetScope = scope
        let otherScope = DirectPathUse.Scope(store: targetScope.store, host: "instance-two.example")

        use.recordReturn(DirectReturnRecord(ageSeconds: 10, bg: .off, endMs: 100, result: .idle), scope: targetScope)
        use.recordReturn(DirectReturnRecord(ageSeconds: 20, bg: .kept, endMs: 200, result: .direct), scope: targetScope)
        use.recordReturn(DirectReturnRecord(ageSeconds: 99, bg: .off, endMs: 300, result: .idle), scope: otherScope)

        // Attempt 1 runs through the real `directIrohCall` cancellation gate:
        // cancelling `callerTask` returns `CancellationError` immediately while
        // the inner operation stays suspended on `finishInner`, and its late
        // completion is routed to `discard` once `finishInner` opens.
        let started = ContinuationGate()
        let finishInner = ContinuationGate()
        let lateDone = ContinuationGate()
        let lateBox = LateResultBox()
        let callerTask = Task<[String], Error> {
            try await directIrohCall(
                allowed: { true },
                discard: { rows in
                    lateBox.set(rows)
                    lateDone.open()
                }
            ) {
                let claimed = use.takePendingReturns(for: targetScope)
                started.open()
                await finishInner.wait()
                return claimed
            }
        }

        await started.wait()
        callerTask.cancel()
        do {
            _ = try await callerTask.value
            XCTFail("Expected caller cancellation while inner fetch is still suspended")
        } catch is CancellationError {
            // Expected: caller returned immediately while the inner fetch stays suspended.
        }

        // A new visit completes while Attempt 1 is still suspended; a
        // replacement rendezvous must carry ONLY the new visit (no duplicates).
        use.recordReturn(DirectReturnRecord(ageSeconds: 30, bg: .reopened, endMs: 400, result: .otherOnly), scope: scope)
        let replacementRows = use.takePendingReturns(for: scope)
        XCTAssertEqual(replacementRows.count, 1)
        let replacementObj = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(replacementRows[0].utf8)) as? [String: Any]
        )
        XCTAssertEqual(replacementObj["age_s"] as? Int, 30)
        XCTAssertEqual(replacementObj["result"] as? String, "other_only")

        // Another visit completes before Attempt 1's late inner operation ends.
        use.recordReturn(DirectReturnRecord(ageSeconds: 40, bg: .off, endMs: 500, result: .idle), scope: scope)

        // Attempt 1 finishes late: `discard` receives its original 2 rows, and
        // it neither re-adds them nor removes the newly queued age=40 row.
        finishInner.open()
        await lateDone.wait()
        XCTAssertEqual(lateBox.value.count, 2)

        let afterLateFinish = use.takePendingReturns(for: scope)
        XCTAssertEqual(afterLateFinish.count, 1)
        let lateObj = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(afterLateFinish[0].utf8)) as? [String: Any]
        )
        XCTAssertEqual(lateObj["age_s"] as? Int, 40)

        // Nothing left for `scope`; `otherScope` stayed untouched.
        XCTAssertEqual(use.takePendingReturns(for: scope), [])
        XCTAssertEqual(use.takePendingReturns(for: otherScope).count, 1)
    }

    /// A return's row waits for the answer: a request that fails carries it
    /// again with the next, and only an answered one ends it.
    func testAReturnsRowStaysUntilARequestThatCarriedItIsAnswered() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: "105.1")
        let otherScope = DirectPathUse.Scope(store: scope.store, host: "instance-two.example")
        use.recordReturn(DirectReturnRecord(ageSeconds: 10, bg: .off, endMs: 650, result: .otherOnly), scope: scope)
        use.recordReturn(DirectReturnRecord(ageSeconds: 99, bg: .off, endMs: 300, result: .idle), scope: otherScope)

        // A request takes the row with it and is broken off: nothing is answered.
        let first = use.pendingReturns(for: scope)
        XCTAssertEqual(first.count, 1)
        // The next return ends meanwhile; the next request carries both.
        use.recordReturn(DirectReturnRecord(ageSeconds: 20, bg: .off, endMs: 800, result: .direct), scope: scope)
        let second = use.pendingReturns(for: scope)
        XCTAssertEqual(second.count, 2)
        XCTAssertEqual(second.first, first.first)
        XCTAssertTrue(second[0].json.contains(#""age_s":10"#), second[0].json)
        XCTAssertTrue(second[1].json.contains(#""age_s":20"#), second[1].json)

        // A third return ends while that request is under way; its answer
        // ends the two it carried and not the third.
        use.recordReturn(DirectReturnRecord(ageSeconds: 30, bg: .off, endMs: 900, result: .direct), scope: scope)
        use.answered(returns: second)
        let third = use.pendingReturns(for: scope)
        XCTAssertEqual(third.count, 1)
        XCTAssertTrue(third[0].json.contains(#""age_s":30"#), third[0].json)
        // An answer that comes twice, or late for rows already done, ends nothing more.
        use.answered(returns: second)
        XCTAssertEqual(use.pendingReturns(for: scope), third)
        use.answered(returns: third)
        XCTAssertEqual(use.pendingReturns(for: scope), [])
        // The other instance's row was never touched.
        XCTAssertEqual(use.pendingReturns(for: otherScope).count, 1)
    }

    /// Never more than the newest eight wait, whatever fails.
    func testTheRowsThatWaitAreTheNewestEight() {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: "105.1")
        for age in 1...11 {
            use.recordReturn(DirectReturnRecord(ageSeconds: age, bg: .off, endMs: 100, result: .idle), scope: scope)
        }
        let waiting = use.pendingReturns(for: scope)
        XCTAssertEqual(waiting.count, DirectPathUse.returnLimit)
        XCTAssertTrue(waiting[0].json.contains(#""age_s":4,"#), waiting[0].json)
        XCTAssertTrue(waiting[7].json.contains(#""age_s":11,"#), waiting[7].json)
    }

    func testTurnCardRecordsEncodeExactInstanceContractAndClampBounds() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: "92.2")
        let record = TurnCardRecord(
            outcome: .noTurn,
            lookup: .noActiveTurn,
            lookupMs: 900_000,
            runningMs: -25
        )
        use.recordTurnCard(record, scope: scope)
        clock.now += 999_999

        let rows = use.takePendingTurnCards(for: scope)
        XCTAssertEqual(rows.count, 1)
        let decoded = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(rows[0].utf8)) as? [String: Any]
        )
        let expectedKeys: Set<String> = [
            "client", "app", "age_s", "outcome", "lookup", "lookup_ms", "running_ms",
        ]
        XCTAssertEqual(Set(decoded.keys), expectedKeys)
        XCTAssertEqual(decoded["client"] as? String, "ios")
        XCTAssertEqual(decoded["app"] as? String, "92.2")
        XCTAssertEqual(decoded["age_s"] as? Int, 86_400)
        XCTAssertEqual(decoded["outcome"] as? String, "no_turn")
        XCTAssertEqual(decoded["lookup"] as? String, "no_active_turn")
        XCTAssertEqual(decoded["lookup_ms"] as? Int, 600_000)
        XCTAssertEqual(decoded["running_ms"] as? Int, -1)

        // Invalid app strings omit `app` so the strict instance parser logs `app=unknown`.
        for badApp in ["", "92.2-beta", "v92.2", String(repeating: "1", count: 33)] {
            let badUse = DirectPathUse(seconds: { clock.now }, app: badApp)
            badUse.recordTurnCard(TurnCardRecord(outcome: .settingOff, lookup: .none), scope: scope)
            let row = try XCTUnwrap(
                JSONSerialization.jsonObject(
                    with: Data(XCTUnwrap(badUse.takePendingTurnCards(for: scope).first).utf8)
                ) as? [String: Any]
            )
            XCTAssertNil(row["app"], "non-conforming app string must be omitted: \(badApp)")
            XCTAssertEqual(row["age_s"] as? Int, 0)
            XCTAssertEqual(row["lookup_ms"] as? Int, -1)
            XCTAssertEqual(row["running_ms"] as? Int, -1)
        }

        // Closed alphabets match `vibe/direct_rendezvous.py` `_TURN_CARD_WORDS`.
        XCTAssertEqual(
            TurnCardRecord.Outcome.allCases.map(\.rawValue),
            [
                "would_start", "started", "create_failed", "already_starting",
                "setting_off", "system_off", "not_active", "not_running",
                "other_instance", "not_confirmed", "no_turn", "already_shown", "no_push_registration",
            ]
        )
        XCTAssertEqual(
            TurnCardRecord.Lookup.allCases.map(\.rawValue),
            ["none", "pending", "ok", "no_active_turn", "refused", "no_answer", "bad_answer"]
        )
    }

    func testTurnCardRecordsAreScopedBoundedToEightAndClearedByTakeOrAccountChange() throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: "92.2")
        let otherHost = DirectPathUse.Scope(store: scope.store, host: "instance-two.example")
        let otherStore = DirectPathUse.Scope(store: UUID(), host: scope.host)

        // Cap at 8: oldest dropped, newest 8 kept oldest-first.
        for idx in 1...10 {
            clock.now = idx * 10
            use.recordTurnCard(
                TurnCardRecord(outcome: .noTurn, lookup: .noActiveTurn, lookupMs: idx, runningMs: idx * 100),
                scope: scope
            )
        }
        clock.now = 110
        XCTAssertEqual(use.takePendingTurnCards(for: otherHost), [])
        XCTAssertEqual(use.takePendingTurnCards(for: otherStore), [])

        let firstTake = use.takePendingTurnCards(for: scope)
        XCTAssertEqual(firstTake.count, DirectPathUse.turnCardLimit)
        let lookupTimes = try firstTake.map { row -> Int in
            let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(row.utf8)) as? [String: Any])
            return try XCTUnwrap(obj["lookup_ms"] as? Int)
        }
        XCTAssertEqual(lookupTimes, Array(3...10))
        let ages = try firstTake.map { row -> Int in
            let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(row.utf8)) as? [String: Any])
            return try XCTUnwrap(obj["age_s"] as? Int)
        }
        XCTAssertEqual(ages, (3...10).map { 110 - $0 * 10 })
        // Claiming drains `scope` atomically so a second take returns nothing.
        XCTAssertEqual(use.takePendingTurnCards(for: scope), [])

        // Taking `scope` leaves another scope's records untouched.
        use.recordTurnCard(TurnCardRecord(outcome: .settingOff, lookup: .none), scope: otherHost)
        use.recordTurnCard(TurnCardRecord(outcome: .wouldStart, lookup: .ok, lookupMs: 25, runningMs: 100), scope: scope)
        XCTAssertEqual(use.takePendingTurnCards(for: scope).count, 1)
        XCTAssertEqual(use.takePendingTurnCards(for: otherHost).count, 1)

        // Account change drops everything.
        use.recordTurnCard(TurnCardRecord(outcome: .systemOff, lookup: .none), scope: otherStore)
        use.recordTurnCard(TurnCardRecord(outcome: .notActive, lookup: .none), scope: otherHost)
        use.removeAll()
        XCTAssertEqual(use.takePendingTurnCards(for: otherHost), [])
        XCTAssertEqual(use.takePendingTurnCards(for: otherStore), [])
    }

    func testFailedRendezvousFetchDiscardsAttemptedTurnCardRecordsWithoutRetry() async throws {
        let clock = DirectPathUseTestClock()
        let use = DirectPathUse(seconds: { clock.now }, app: "92.2")
        let targetScope = scope
        let otherScope = DirectPathUse.Scope(store: targetScope.store, host: "instance-two.example")

        use.recordTurnCard(TurnCardRecord(outcome: .noTurn, lookup: .pending, lookupMs: 50, runningMs: 50), scope: targetScope)
        use.recordTurnCard(TurnCardRecord(outcome: .wouldStart, lookup: .ok, lookupMs: 20, runningMs: 200), scope: targetScope)
        use.recordTurnCard(TurnCardRecord(outcome: .settingOff, lookup: .none), scope: otherScope)

        // Atomically claimed before delivery; a failed delivery never puts them back.
        let claimed = use.takePendingTurnCards(for: targetScope)
        XCTAssertEqual(claimed.count, 2)
        XCTAssertEqual(use.takePendingTurnCards(for: targetScope), [])

        // A later leave queues only the new row, while other scopes stay intact.
        use.recordTurnCard(TurnCardRecord(outcome: .alreadyShown, lookup: .ok, lookupMs: 30, runningMs: 300), scope: targetScope)
        let nextTake = use.takePendingTurnCards(for: targetScope)
        XCTAssertEqual(nextTake.count, 1)
        let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(nextTake[0].utf8)) as? [String: Any])
        XCTAssertEqual(obj["outcome"] as? String, "already_shown")
        XCTAssertEqual(use.takePendingTurnCards(for: otherScope).count, 1)
    }

    func testTurnCardRecordsPersistAcrossRelaunchAndClearOnRemoveAll() throws {
        let suiteName = "DirectPathUseTests.turnCardPersistence.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let clock = DirectPathUseTestClock()
        clock.now = 1_798_700_000
        let first = DirectPathUse(
            seconds: { 0 },
            app: "103.1",
            turnCardDefaults: defaults,
            wallSeconds: { clock.now }
        )
        first.recordTurnCard(
            TurnCardRecord(outcome: .started, lookup: .ok, lookupMs: 42, runningMs: 1200),
            scope: scope
        )

        // Simulate App suspension/termination and relaunch 35 s later.
        clock.now += 35
        let relaunched = DirectPathUse(
            seconds: { 0 },
            app: "103.1",
            turnCardDefaults: defaults,
            wallSeconds: { clock.now }
        )
        let taken = relaunched.takePendingTurnCards(for: scope)
        XCTAssertEqual(taken.count, 1)
        let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(taken[0].utf8)) as? [String: Any])
        XCTAssertEqual(obj["outcome"] as? String, "started")
        XCTAssertEqual(obj["age_s"] as? Int, 35)
        XCTAssertEqual(obj["lookup_ms"] as? Int, 42)
        XCTAssertEqual(obj["running_ms"] as? Int, 1200)

        // After taking, a third relaunch sees nothing; removeAll clears persisted rows too.
        let afterTake = DirectPathUse(seconds: { 0 }, app: "103.1", turnCardDefaults: defaults, wallSeconds: { clock.now })
        XCTAssertEqual(afterTake.takePendingTurnCards(for: scope), [])
        afterTake.recordTurnCard(TurnCardRecord(outcome: .createFailed, lookup: .ok), scope: scope)
        afterTake.removeAll()
        let afterClear = DirectPathUse(seconds: { 0 }, app: "103.1", turnCardDefaults: defaults, wallSeconds: { clock.now })
        XCTAssertEqual(afterClear.takePendingTurnCards(for: scope), [])
    }
}
