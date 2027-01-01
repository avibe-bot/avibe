import Foundation
import os
import UIKit
import WebKit

// The direct transport over iroh (rows A1 and A2 of
// docs/plans/remote-direct-phase1.md; docs/plans/remote-direct-ios.md
// section 12). `AvibeApp` registers the binding-backed transport; the
// transport remains inactive until the selected runtime is ready.
// Design: docs/plans/remote-direct-ios-transport.md.

/// What the transport is asked to reach: one opened runtime's instance.
struct DirectIrohSelection: Equatable, Sendable {
    /// Issued by the path controller for each opened runtime and each
    /// return from the background, so two selections are never equal.
    let number: Int
    /// The instance's identifier in the mobile session: the rendezvous
    /// answer's `instance_id` must equal it.
    let instanceID: String
    /// The instance's exact host: the answer's `hostname`, and the
    /// authority of the CONNECT a probe sends.
    let host: String
    /// The account data store the runtime opened on.
    let storeIdentifier: UUID
    /// The signed-in account the runtime belongs to: with `instanceID`, whose
    /// kept transport key this selection uses (`DirectHomeKeys`). Empty where
    /// no account is known, and then no key is kept.
    let accountID: String

    init(number: Int, instanceID: String, host: String, storeIdentifier: UUID, accountID: String = "") {
        self.number = number
        self.instanceID = instanceID
        self.host = host
        self.storeIdentifier = storeIdentifier
        self.accountID = accountID
    }
}

/// The App's kept transport key for a selection's account and instance, or
/// nil when there is none to use now (`DirectHomeKeys.key`).
typealias DirectIrohKeptKey = @MainActor (DirectIrohSelection) -> DirectIrohLaunchKey?

/// What the transport remembers of an instance's endpoint between visits,
/// and the public name's word on it (`DirectHomeKeys`, `DirectHomeConfirmer`;
/// rendezvous contract, sections 4a and 6a). Without it the transport asks
/// before every dial, as it always did.
struct DirectIrohMemory {
    /// The endpoint to dial again for this selection, or nil.
    var remembered: @MainActor (DirectIrohSelection) -> DirectRendezvousOffer?
    /// An accepted answer said this key's admission is a lasting one.
    /// Returns whether the public name has still to confirm the endpoint.
    var remember: @MainActor (DirectIrohSelection, DirectRendezvousOffer) -> Bool
    /// Nothing is remembered for this selection any more.
    var forget: @MainActor (DirectIrohSelection) -> Void
    /// The public name said no to this endpoint ID: it is forgotten, if it
    /// is still the one remembered. Called for every such no, also one that
    /// arrives after the selection it was asked for has ended.
    var reject: @MainActor (DirectIrohSelection, DirectEndpointID) -> Void
    /// Asks the public name whether it still leads to this endpoint ID.
    var confirm: @Sendable (_ host: String, DirectEndpointID) async -> DirectHomeConfirmation
    /// The public name said yes.
    var confirmed: @MainActor (DirectIrohSelection, DirectEndpointID) -> Void
    /// A dial under a fresh answer sent packets to local addresses.
    var dialledLocally: @MainActor () -> Void
    /// A dial ended without a link.
    var fault: @MainActor (DirectDialFault, DirectDialSource) -> Void
    /// The public name said no for an endpoint a path had carried to: that
    /// path is closed already, and everything in the page's store that can
    /// hold code is to be removed and the page loaded again, from where the
    /// public name leads.
    var notHome: @MainActor (DirectIrohSelection) -> Void = { _ in }
    /// A rendezvous answer that came by the public name named this sign-in
    /// (`client.sign_in`), or none. "By the public name" is read from the
    /// state: no direct path stood when the request was started, and none
    /// was installed until its answer was taken. The request itself refuses
    /// a service worker and a cache (`DirectRendezvousFetcher`).
    var publicSignIn: @MainActor (DirectIrohSelection, String?) -> Void = { _, _ in }
    /// The public name asked for a sign-in, read from the state the same way.
    var signInAsked: @MainActor (DirectIrohSelection) -> Void = { _ in }
    /// A path from memory began to carry: what that return consisted of.
    var returned: @MainActor (DirectMemoryReturn) -> Void = { _ in }
    /// Whether the page's stores of this selection are clean under the
    /// sign-in the public name last gave: only then may a path carry reads
    /// ahead of the yes (`DirectReadAhead`).
    var clean: @MainActor (DirectIrohSelection) -> Bool = { _ in false }
    /// A rendezvous request ended without an accepted answer.
    var requestFault: @MainActor (DirectRequestFault, DirectRequestStanding) -> Void = { _, _ in }
}

/// The tags one direct stream is opened under.
struct DirectIrohStreamTag: Equatable, Sendable {
    let selection: DirectIrohSelection
    /// The `generation` of the rendezvous answer the path was found with.
    let rendezvousGeneration: String
    /// Issued by the path controller; it advances at every event of the
    /// path-generation table (docs/plans/remote-direct-ios.md section 7).
    let pathGeneration: Int
}

enum DirectIrohReport: Equatable, Sendable {
    /// A validated instance answer ended without a usable link. Emitted after retry scheduling
    /// so a synchronous consumer can change the selection without leaving work behind.
    case answeredWithoutLink
    /// A path to the instance answered a CONNECT. `generation` is the
    /// rendezvous answer's.
    case usable(generation: String)
    /// The network changed and the path is being probed again.
    case verifying
    /// The path is gone, or its probe failed.
    case lost(DirectLossCause)
    /// After a path was lost, the next answer named another endpoint.
    case peerBeganAgain
    /// A path from memory stands, held, and may carry reads ahead of the
    /// yes if the page holds its writes: `beginReadingAhead` begins it,
    /// within this report or not at all.
    case standing
    /// The yes came for a path that was reading ahead: it carries
    /// everything from now on.
    case confirmed
    /// The App went to the background: everything stopped, and the path is
    /// gone.
    case lostToBackground
    /// The usable path's connection now runs on another kind of path.
    case pathChanged(DirectPathKind?)
}

/// Fetches the rendezvous answer for a selection, natively and on that
/// selection's account data store (`DirectRendezvousFetcher`). It throws
/// `DirectRendezvousFetchError`.
typealias DirectIrohRendezvousFetch =
    @MainActor @Sendable (DirectIrohSelection, DirectEndpointID) async throws -> Data

/// The probe: one stream, the canonical CONNECT, and the instance's `200`.
/// It shows that the whole chain serves this host: admission, the sidecar,
/// the stream listener, and the strict ingress.
enum DirectIrohProbe {
    static let maxAnswerBytes = 4 * 1024

    /// The request head of docs/plans/remote-direct-ingress.md section 3.
    /// `nil` unless `host` is a lowercase DNS name: it is written into a
    /// request head, so it may hold only host-name characters.
    static func connectHead(for host: String) -> Data? {
        let labels = host.split(separator: ".", omittingEmptySubsequences: false)
        guard
            host.utf8.count <= 253,
            let last = labels.last,
            labels.allSatisfy({ label in
                !label.isEmpty
                    && label.utf8.allSatisfy { byte in
                        (UInt8(ascii: "a")...UInt8(ascii: "z")).contains(byte)
                            || (UInt8(ascii: "0")...UInt8(ascii: "9")).contains(byte)
                            || byte == UInt8(ascii: "-")
                    }
            }),
            // A numeric last label is how an IPv4 literal reads.
            !last.utf8.allSatisfy({ (UInt8(ascii: "0")...UInt8(ascii: "9")).contains($0) })
        else {
            return nil
        }
        return Data("CONNECT \(host):443 HTTP/1.1\r\nHost: \(host):443\r\n\r\n".utf8)
    }

    /// Whether `answer`, a complete response head, is the instance's `200`.
    static func isEstablished(_ answer: Data) -> Bool {
        guard let lineEnd = answer.range(of: Data("\r\n".utf8)) else {
            return false
        }
        let line = String(decoding: answer[answer.startIndex..<lineEnd.lowerBound], as: UTF8.self)
        return line == "HTTP/1.1 200" || line.hasPrefix("HTTP/1.1 200 ")
    }

    /// Throws unless the instance answers within `seconds`. The stream is
    /// abandoned either way: a probe carries nothing.
    ///
    /// `lease` is asked in the step that starts each of the probe's
    /// network actions: the open, the CONNECT, and each read. An action it
    /// refuses is not started, and the probe ends there with `stale`, which
    /// says nothing about the path.
    static func run(
        on connection: any DirectIrohConnection,
        host: String,
        within seconds: TimeInterval,
        lease: DirectIrohLeaseDeadline
    ) async throws {
        guard let head = connectHead(for: host) else {
            throw DirectIrohError.invalidHost
        }
        let allowed: @Sendable () -> Bool = {
            lease.allowsStart
        }
        try await directIrohDeadline(seconds) {
            let halves = try await directIrohCall(
                allowed: allowed,
                discard: { (late: DirectIrohStreamHalves) -> Void in
                    DirectIrohByteStream.abort(late)
                },
                { () async throws -> DirectIrohStreamHalves in
                    try await connection.openStream()
                }
            )
            defer {
                DirectIrohByteStream.abort(halves)
            }
            try await directIrohCall(allowed: allowed) { () async throws -> Void in
                try await halves.send.writeAll(head)
            }
            let terminator = Data("\r\n\r\n".utf8)
            var answer = Data()
            while answer.range(of: terminator) == nil {
                let limit = maxAnswerBytes - answer.count
                guard limit > 0 else {
                    throw DirectIrohError.probeRefused
                }
                let chunk = try await directIrohCall(allowed: allowed) { () async throws -> Data in
                    try await halves.receive.read(sizeLimit: limit)
                }
                guard !chunk.isEmpty else {
                    throw DirectIrohError.probeRefused
                }
                answer.append(chunk)
            }
            guard isEstablished(answer) else {
                throw DirectIrohError.probeRefused
            }
        }
    }
}

/// The direct transport: for the selected instance it fetches the
/// rendezvous, dials the instance's endpoint, probes the path, reports
/// `usable`, `verifying`, and `lost`, and opens streams on it.
///
/// Its four entry points are the `DirectTransporting` requirements of the
/// persistent-proxy seam. Its rules:
///
/// - **Nothing exists before a `ready` answer the App accepted:** no
///   endpoint, no UDP socket, and so no Local Network prompt. The key (the
///   one the App keeps for this account and instance, or, where none can be
///   read, one made for this launch) opens nothing. **One exception, since
///   2026-12-31:** an endpoint the App remembers from an answer that said
///   its key's admission is lasting is dialled again at once, beside the
///   request (`DirectIrohMemory`). Only where this installation has already
///   sent packets to local addresses after an answer, so that this dial is
///   never the first to bring up the Local Network question; only for seven
///   days after the public name last confirmed the endpoint; and the public
///   name is asked again at every such dial and every five minutes after.
///   Its "no" forgets the endpoint and closes the path at once. **A path
///   from memory carries nothing before the instance has said yes for its
///   endpoint in this stay:** by the question to the public name, or by a
///   rendezvous answer that came by the public origin and names it. Until
///   then it is held: connected, unreported, and no stream is opened on it,
///   and the public name is asked again every half minute. Nothing else
///   lets it carry.
/// - **One path at a time.** A session is one endpoint and one connection,
///   for one answer. Ending it closes its streams, its connection, and its
///   endpoint, which is also what ends every binding call left running.
/// - **Nothing starts on the network without the right to, asked where it
///   starts.** Each bind, connect, probe action, and stream open goes
///   through `directIrohCall`, which starts it only if its caller has not
///   left and its lease allows it at that moment. A dial or a probe that
///   ended, however it ended, has no caller left to start anything; a
///   stage that ends late is followed by nothing.
/// - **Everything late is dropped.** Each piece of work carries a stamp;
///   a result whose stamp is no longer the current one changes nothing,
///   and whatever it produced is closed.
/// - **Nothing lives in the background,** whatever the caller does.
@MainActor
final class DirectIrohTransport {
    private struct Link: Sendable {
        let endpoint: any DirectIrohEndpoint
        let connection: any DirectIrohConnection

        func close() {
            connection.close()
            let endpoint = endpoint
            Task {
                await endpoint.close()
            }
        }
    }

    /// An accepted answer and the moment it runs out, on the clock that
    /// never runs backwards. The deadline is data: it is compared with the
    /// clock wherever something new would be started, committed, or
    /// reported under the answer. The timer set for it only wakes the
    /// transport up.
    private struct Lease {
        let offer: DirectRendezvousOffer
        let deadline: TimeInterval
    }

    private struct WeakStream {
        weak var stream: DirectIrohByteStream?
    }

    /// How a probe ended.
    private enum ProbeVerdict {
        /// The instance answered.
        case passed
        /// It did not: the path is taken for lost.
        case failed
        /// One of the probe's actions was not allowed to start. That says
        /// something about the probe's right to act, and nothing about the
        /// path.
        case refused
    }

    private enum ProbeReason {
        /// The network changed under a usable path.
        case networkChange
        /// A direct candidate failed before anything was forwarded.
        case candidateFailure
        /// An answer that had run out was renewed.
        case renewal
        /// The path is waiting on probation and carries nothing: it is
        /// asked once a minute whether it still answers.
        case probation
    }

    /// Which path a connection was last found to have selected, and how
    /// often that was another than the time before (`DirectPathMark`).
    ///
    /// Every observation is a read of the connection made now, under this
    /// lock: after a report of the path watch, on whichever thread the
    /// binding reports on, and at each read of the mark on the main actor.
    /// What a report itself carries is not compared: it is the state as the
    /// binding found it, and may be delivered after the path has moved on.
    /// Reading under the lock keeps two observations from crossing, so the
    /// paths noted are in the order they were selected.
    private final class PathFence: @unchecked Sendable {
        private let lock = NSLock()
        private var path: String?
        private var moves = 0

        /// Reads the selected path with `read` and notes it. Returns what
        /// was read and how often, so far, a read found another path than
        /// the read before.
        func observe(_ read: () -> DirectSelectedPathRead?) -> (path: DirectSelectedPathRead?, moves: Int) {
            lock.withLock {
                let found = read()
                if found?.identity != path {
                    path = found?.identity
                    moves += 1
                }
                return (found, moves)
            }
        }
    }

    /// One endpoint and one connection, for one accepted answer.
    private final class Session {
        let id: Int
        let offer: DirectRendezvousOffer
        let link: Link
        /// `false` while the path is probed again, and once its answer has
        /// run out.
        var isUsable = true
        /// The answer's lifetime passed without a renewed answer. Nothing
        /// new is opened or probed on the path until one arrives.
        var isExpired = false
        /// The right to start streams on the path. It carries the lease's
        /// deadline, renewed by a newly accepted answer, and how many
        /// times the path stopped being usable.
        let authority: DirectIrohAuthority
        private var streams: [WeakStream] = []
        /// The kind of path last reported for the connection, and the watch
        /// that reports changes.
        var lastPath: DirectPathKind?
        var pathWatch: (any DirectPathWatch)?
        /// For a measurement's fence (`markedPath`).
        let pathFence = PathFence()

        init(id: Int, offer: DirectRendezvousOffer, link: Link, authority: DirectIrohAuthority) {
            self.id = id
            self.offer = offer
            self.link = link
            self.authority = authority
        }

        /// The path stops being usable for anything new. `true` if it was
        /// usable until now.
        func suspend() -> Bool {
            guard isUsable else {
                return false
            }
            isUsable = false
            authority.suspend()
            return true
        }

        func adopt(_ stream: DirectIrohByteStream) {
            streams.removeAll { $0.stream == nil }
            streams.append(WeakStream(stream: stream))
        }

        func cancelStreams() {
            for entry in streams {
                entry.stream?.cancel()
            }
            streams.removeAll()
        }
    }

    private static let logger = Logger(
        subsystem: Bundle.main.bundleIdentifier ?? "com.avibe",
        category: "DirectTransport"
    )

    private let engine: any DirectIrohEngine
    private let fetchRendezvous: DirectIrohRendezvousFetch
    private let keptKey: DirectIrohKeptKey?
    private let memory: DirectIrohMemory?
    private let network: any DirectIrohNetworkMonitoring
    private let scheduler: any DirectIrohScheduling
    private let timing: DirectIrohTiming
    private let notificationCenter: NotificationCenter
    /// A clock that never runs backwards: seconds since the device started.
    private let uptime: @Sendable () -> TimeInterval
    private var lifecycleObservers: [NSObjectProtocol] = []

    /// Used only where no kept key can be read: made at the first selection
    /// that needs it, kept in memory for this launch only.
    private var launchKey: DirectIrohLaunchKey?
    /// The key this selection asks and dials with, chosen at its first
    /// request and kept until the next selection: a path's admission is for
    /// the key its connection was made with, so a renewal must name that
    /// key, whatever the Keychain can give by then.
    private var selectionKey: DirectIrohLaunchKey?
    /// `selectionKey` is the App's kept key, not one made for this launch:
    /// only the kept key is admitted without a request, so only with it is
    /// anything remembered or dialled from memory.
    private var selectionKeyIsKept = false
    /// A path dialled from memory that is connected and carries nothing yet:
    /// the instance has not said yes for its endpoint in this stay
    /// (`holdOrInstall`).
    private var held: (link: Link, lease: Lease)?
    /// The public name has said yes, in this stay, for the endpoint that
    /// was dialled from memory.
    private var confirmedThisStay = false
    /// What a return from memory consisted of, for one log line when the
    /// path begins to carry: seconds on `uptime`.
    private struct ReturnTimes {
        let began: TimeInterval
        var asked: TimeInterval?
        var answered: TimeInterval?
        var dialled: TimeInterval?
    }

    private var returnTimes: ReturnTimes?
    /// The row of a return that began to carry reads ahead of the yes,
    /// kept until the yes comes or the path ends: only then is it known
    /// whether and when the yes came.
    private var aheadReturn: (began: TimeInterval, askedMs: Int, dialledMs: Int, carriedMs: Int)?
    /// Where the dial under way, or the live path, got its endpoint: from
    /// memory until an accepted answer has named the same endpoint.
    private var dialSource = DirectDialSource.answer
    /// Memory was tried for this selection on this stay and this network: a
    /// dial from memory that fails is not repeated before a fresh answer.
    private var memoryTried = false
    /// A dial from memory that failed, kept until the next answer says
    /// whether the instance's endpoint key has changed since.
    private var memoryFault: (fault: DirectDialFault, endpointID: DirectEndpointID)?
    private var confirmStamp: Int?
    /// The endpoint the question under way is about.
    private var confirmEndpoint: DirectEndpointID?
    /// How many paths have been installed: an answer whose request was
    /// started without a path, and that finds this number unchanged, came
    /// by the public name (`DirectIrohMemory.publicSignIn`).
    private var installs = 0
    /// The endpoint of a path that was lost, for the account's instance it
    /// was lost on, until that instance's next answer: one that names
    /// another endpoint says the instance began again (`.peerBeganAgain`).
    private var lostLink: (accountID: String, instanceID: String, endpointID: DirectEndpointID)?
    /// Reading ahead of the yes (`DirectReadAhead`), and the account's
    /// instance it speaks of: it outlives the selections of one instance,
    /// as every return makes a new one, and nothing else.
    private var readAhead = DirectReadAhead()
    private var readAheadFor: (accountID: String, instanceID: String, storeIdentifier: UUID)?
    /// Ends a reading ahead that got no yes in its time.
    private var aheadTimer: (any DirectIrohTimer)?
    /// The rendezvous request of this return waits, a moment, for a path
    /// from memory that may read ahead: the request is made inside the
    /// page and would travel over that path. `aheadWaited`: it has waited
    /// once in this stay and does not again.
    ///
    /// A connection of the page for this instance waits for it too
    /// (`rememberedPathDecided`): one that is sent by the public name a
    /// moment before the path stands keeps the page's requests on that way.
    /// THE ONE END OF THE WAIT is here, whatever ended it: the path stands
    /// and carries, it stands without the page's word, the dial failed, the
    /// time is over, another network, the background, another selection.
    /// Each waiting connection is released exactly once. None of them runs
    /// before the step that ended the wait has finished: releasing only
    /// marks them, and nothing below gives the main actor away between the
    /// end of the wait and the report the controller takes up
    /// (`beginReadingAhead` to `install` to the report is one call).
    private var aheadWait = false {
        didSet {
            guard oldValue, !aheadWait else {
                return
            }
            let waiting = pathWaiters
            pathWaiters = []
            for waiter in waiting {
                waiter.resume()
            }
        }
    }
    private var pathWaiters: [CheckedContinuation<Void, Never>] = []
    private var aheadWaited = false
    private var aheadWaitTimer: (any DirectIrohTimer)?
    /// Milliseconds on a clock that goes on while the phone sleeps.
    private let continuous: @Sendable () -> Int64
    private var confirmTask: Task<Void, Never>?
    private var confirmTimer: (any DirectIrohTimer)?
    private var selection: DirectIrohSelection?
    private var report: (@MainActor (DirectIrohReport) -> Void)?
    private var isInBackground: Bool

    /// Issues the stamps below and the session identifiers.
    private var stamp = 0
    private var fetchStamp: Int?
    private var fetchTask: Task<Void, Never>?
    private var dialStamp: Int?
    private var dialTask: Task<Void, Never>?
    private var probeStamp: Int?
    private var probeTask: Task<Void, Never>?
    /// Why the probe under way was started, to start it again when a newly
    /// accepted answer replaces the lease it runs under.
    private var probeReason: ProbeReason?
    /// The next rendezvous request: a retry, or the refresh of a live path.
    private var fetchTimer: (any DirectIrohTimer)?
    /// The accepted answer in force: for the dial under way, or for the
    /// session. Only a newly accepted answer replaces it.
    private var lease: Lease?
    /// A wake-up at the lease's deadline. Not the authority on it.
    private var leaseTimer: (any DirectIrohTimer)?
    private var debounceTimer: (any DirectIrohTimer)?
    private var stableTimer: (any DirectIrohTimer)?
    private var spacingTimer: (any DirectIrohTimer)?
    /// The last attempts, oldest first (`DirectPathDiagnostics`).
    private var attempts: [DirectDialAttempt] = []
    /// How often the path was checked again, and why, for this selection.
    private var counts = DirectPathCounts()
    /// The monitor's count of ignored updates when this selection began.
    private var ignoredUpdatesAtSelection = 0
    /// The live path. Whenever this is cleared or replaced, the path's
    /// authority is revoked.
    private var session: Session? {
        didSet {
            if oldValue !== session {
                oldValue?.authority.revoke()
                oldValue?.pathWatch?.stop()
                oldValue?.pathWatch = nil
            }
        }
    }

    /// Consecutive failures: the index into the retry ladder.
    private var failures = 0
    /// Dials in a row that connected and whose probe got no `200`, for one
    /// instance on one network, and the time before which it is not dialled
    /// again (`DirectIrohTiming.probeHoldAfter`). Kept across everything
    /// that restarts the ladder.
    private struct ProbeFailures {
        let host: String
        let store: UUID
        /// The network they were counted on (`DirectIrohNetworkMonitoring.identity`).
        let network: Data?
        var count: Int
        var holdUntil: TimeInterval?
    }
    private var probeFailures: ProbeFailures?
    private var pageRetries = 0
    private var isSpacingFailureProbes = false
    /// The highest path generation seen in a tag, and the lowest still
    /// accepted. Every report that ends or suspends a path makes the
    /// controller advance its generation, so a tag at or below the highest
    /// one seen by then is stale. This is a second line: the controller's
    /// own check at the commit point is the authority on path generations.
    private var pathHighWater = -1
    private var pathFloor = 0

    init(
        engine: any DirectIrohEngine,
        fetchRendezvous: @escaping DirectIrohRendezvousFetch,
        keptKey: DirectIrohKeptKey? = nil,
        memory: DirectIrohMemory? = nil,
        network: (any DirectIrohNetworkMonitoring)? = nil,
        scheduler: (any DirectIrohScheduling)? = nil,
        timing: DirectIrohTiming = .standard,
        notificationCenter: NotificationCenter = .default,
        isInBackground: Bool? = nil,
        uptime: @escaping @Sendable () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        continuous: @escaping @Sendable () -> Int64 = DirectReadAhead.continuousNow
    ) {
        self.engine = engine
        self.fetchRendezvous = fetchRendezvous
        self.keptKey = keptKey
        self.memory = memory
        self.network = network ?? DirectIrohPathMonitor()
        self.scheduler = scheduler ?? DirectIrohTaskScheduler()
        self.timing = timing
        self.notificationCenter = notificationCenter
        self.uptime = uptime
        self.continuous = continuous
        // The App can be launched into the background.
        self.isInBackground = isInBackground
            ?? (UIApplication.shared.applicationState == .background)

        lifecycleObservers = [
            notificationCenter.addObserver(
                forName: UIApplication.didEnterBackgroundNotification,
                object: nil,
                queue: nil
            ) { [weak self] _ in
                MainActor.assumeIsolated {
                    self?.applicationDidEnterBackground()
                }
            },
            notificationCenter.addObserver(
                forName: UIApplication.willEnterForegroundNotification,
                object: nil,
                queue: nil
            ) { [weak self] _ in
                MainActor.assumeIsolated {
                    self?.applicationWillEnterForeground()
                }
            },
        ]
    }

    deinit {
        for observer in lifecycleObservers {
            notificationCenter.removeObserver(observer)
        }
        fetchTask?.cancel()
        dialTask?.cancel()
        probeTask?.cancel()
        confirmTask?.cancel()
        // Cancelling those tasks closes the gate of every action they were
        // waiting on. An open is waited on by someone else: the path's
        // authority is what refuses it.
        session?.authority.revoke()
        session?.link.close()
        // A path that was held for the public name's word is a connection too.
        held?.link.close()
    }

    // MARK: The seam

    /// A runtime opened for `selection`. Work for the previous selection
    /// stops, and `report` hears whenever this selection's path becomes
    /// usable, is being verified, or is lost.
    func select(
        _ selection: DirectIrohSelection,
        report: @escaping @MainActor (DirectIrohReport) -> Void
    ) {
        stopWork()
        self.selection = selection
        self.report = report
        selectionKey = nil
        selectionKeyIsKept = false
        memoryTried = false
        aheadWaited = false
        if
            readAheadFor?.accountID != selection.accountID || readAheadFor?.instanceID != selection.instanceID
                || readAheadFor?.storeIdentifier != selection.storeIdentifier
        {
            // Another instance, another account, or the account's store
            // made anew by a sign-in: nothing of the one before opens a
            // window here.
            readAhead = DirectReadAhead()
            readAheadFor = (selection.accountID, selection.instanceID, selection.storeIdentifier)
        }
        // The history speaks for one selection (one instance, one account).
        attempts.removeAll()
        counts = DirectPathCounts()
        ignoredUpdatesAtSelection = network.ignoredUpdates
        failures = 0
        pageRetries = 0
        // Path generations are compared within one selection only: nothing
        // is assumed about how the controller numbers them across
        // selections. A tag of another selection is refused as such.
        pathHighWater = -1
        pathFloor = 0
        guard !isInBackground else {
            return
        }
        startNetworkWatch()
        startFetch()
    }

    /// No instance is selected: every stream, the connection, and the
    /// endpoint close, and nothing is asked or dialled any more.
    func deselect() {
        stopWork()
        selection = nil
        report = nil
        selectionKey = nil
        selectionKeyIsKept = false
        attempts.removeAll()
        counts = DirectPathCounts()
        ignoredUpdatesAtSelection = network.ignoredUpdates
        network.stop()
    }

    /// A direct candidate opened under `tag` failed before anything was
    /// forwarded. The path is probed: if it answers, the candidate was
    /// refused or slow and the path stays; if not, it is lost.
    func pathDidFail(for tag: DirectIrohStreamTag) {
        reconcileLease()
        guard
            let session,
            session.isUsable,
            tag.selection == selection,
            tag.rendezvousGeneration == session.offer.generation,
            tag.pathGeneration >= pathFloor,
            probeStamp == nil,
            !isSpacingFailureProbes
        else {
            return
        }
        pathHighWater = max(pathHighWater, tag.pathGeneration)
        startProbe(.candidateFailure)
    }

    /// The usable path is waiting on probation and carries nothing: one
    /// probe, the same single stream and CONNECT as any other, bounded by
    /// `probeSeconds` and closed at once. It keeps the instance from closing
    /// a connection that has had no stream, and shows the path still
    /// carries something, which keep-alives do not. Never two at a time. A
    /// pass reports nothing; a failure is a loss, with the connection's own
    /// close reason if it has one. The lease is neither read as renewed nor
    /// extended by it.
    func probeWaitingPath() {
        reconcileLease()
        guard let session, session.isUsable, probeStamp == nil else {
            return
        }
        startProbe(.probation)
    }

    /// Opens one stream over the path reported usable for `tag`. Throws
    /// when that path is gone or the tag is stale, and at once when the
    /// caller's task is cancelled. A stream that opens after either is
    /// abandoned, never returned.
    nonisolated func openStream(for tag: DirectIrohStreamTag) async throws -> DirectIrohByteStream {
        let admitted = try await admit(tag)
        let connection = admitted.connection
        let halves = try await directIrohCall(
            // Asked again where the open starts: the admission was on the
            // main actor, some awaits ago, and the path is not this
            // caller's to keep.
            allowed: {
                admitted.authority.allowsStart(admittedAt: admitted.suspensions)
            },
            discard: { (late: DirectIrohStreamHalves) -> Void in
                DirectIrohByteStream.abort(late)
            },
            { () async throws -> DirectIrohStreamHalves in
                try await connection.openStream()
            }
        )
        let stream = DirectIrohByteStream(halves)
        guard await adopt(stream, admitted) else {
            stream.cancel()
            throw DirectIrohError.stale
        }
        return stream
    }

    // MARK: Streams

    private struct Admission: Sendable {
        let connection: any DirectIrohConnection
        let sessionID: Int
        let authority: DirectIrohAuthority
        let suspensions: Int
    }

    private func admit(_ tag: DirectIrohStreamTag) throws -> Admission {
        reconcileLease()
        guard
            let session,
            session.isUsable,
            tag.selection == selection,
            tag.rendezvousGeneration == session.offer.generation,
            tag.pathGeneration >= pathFloor
        else {
            throw DirectIrohError.stale
        }
        pathHighWater = max(pathHighWater, tag.pathGeneration)
        return Admission(
            connection: session.link.connection,
            sessionID: session.id,
            authority: session.authority,
            suspensions: session.authority.suspensionCount
        )
    }

    /// `false` when, while the stream opened, the path it was opened on
    /// ended or stopped being usable, even if it is usable again by now:
    /// every such event made the controller advance its path generation,
    /// so the tag the stream was asked under is stale.
    private func adopt(_ stream: DirectIrohByteStream, _ admitted: Admission) -> Bool {
        reconcileLease()
        guard
            let session,
            session.id == admitted.sessionID,
            session.authority.allowsStart(admittedAt: admitted.suspensions),
            session.isUsable
        else {
            return false
        }
        session.adopt(stream)
        return true
    }

    private func raiseFloor() {
        pathFloor = max(pathFloor, pathHighWater + 1)
    }

    // MARK: Rendezvous

    private func startFetch() {
        fetchTimer?.cancel()
        fetchTimer = nil
        cancelFetch()
        guard
            let selection,
            !isInBackground,
            DirectIrohProbe.connectHead(for: selection.host) != nil
        else {
            return
        }
        if session == nil, let wait = probeHoldRemaining() {
            // The last links to this instance connected and carried
            // nothing: whatever asked now (a new selection, a return, an
            // update of the same network, the ladder), the rendezvous is
            // asked and the instance dialled when the wait is over.
            scheduleFetch(after: wait)
            return
        }
        let key: DirectIrohLaunchKey
        if let chosen = selectionKey {
            key = chosen
        } else if let kept = keptKey?(selection) {
            // The same key at every launch, so that the instance can know it.
            key = kept
            selectionKeyIsKept = true
        } else if let existing = launchKey {
            key = existing
        } else if let made = try? engine.makeLaunchKey() {
            launchKey = made
            key = made
        } else {
            fetchDidFail(DirectIrohError.noLaunchKey)
            return
        }
        selectionKey = key
        startFromMemory(selection, key: key)
        // Not asked while a path reads ahead of the yes, and a moment later
        // while one may be about to: the request is made inside the page,
        // and would carry what this App has counted over that path.
        guard !readAhead.isOwed, !waitsToReadAhead(selection) else {
            return
        }
        stamp += 1
        let token = stamp
        fetchStamp = token
        Self.logger.info("Direct transport: asking the rendezvous")
        let fetch = fetchRendezvous
        let seconds = timing.fetchSeconds
        let askedAt = uptime()
        let withoutPath = session == nil
        let installsBefore = installs
        fetchTask = Task { @MainActor [weak self] in
            let result: Result<Data, Error>
            do {
                let data: Data = try await directIrohDeadline(seconds) {
                    // No lease gives the right to ask: the request is sent
                    // only if it is still the current one in the step
                    // that sends it (`sendRequest`).
                    try await directIrohCall(allowed: { true }) { [weak self] () async throws -> Data in
                        guard let self else {
                            throw DirectIrohError.stale
                        }
                        return try await self.sendRequest(
                            token,
                            fetch: fetch,
                            selection: selection,
                            clientEndpointID: key.endpointID
                        )
                    }
                }
                result = .success(data)
            } catch {
                result = .failure(error)
            }
            guard let self, self.fetchStamp == token else {
                return
            }
            guard !self.readAhead.isOwed else {
                // No request is made while a path reads ahead of the yes;
                // should an answer come all the same, by which way cannot
                // be told, and it is not read.
                self.fetchStamp = nil
                self.fetchTask = nil
                return
            }
            // Before the answer is read, and while this request still
            // counts as under way: a lease the clock has passed is marked
            // so, and an answer of the same generation then renews it
            // through a probe.
            self.reconcileLease()
            self.fetchStamp = nil
            self.fetchTask = nil
            self.fetchDidFinish(
                result, selection: selection, key: key, askedAt: askedAt,
                byPublicName: withoutPath && self.installs == installsBefore
            )
        }
    }

    /// Sends the request, unless it stopped being the current one between
    /// the decision to send it and this step: the selection ended, the App
    /// went to the background, or a newer request replaced it.
    private func sendRequest(
        _ token: Int,
        fetch: DirectIrohRendezvousFetch,
        selection: DirectIrohSelection,
        clientEndpointID: DirectEndpointID
    ) async throws -> Data {
        guard fetchStamp == token else {
            throw DirectIrohError.stale
        }
        return try await fetch(selection, clientEndpointID)
    }

    private func fetchDidFinish(
        _ result: Result<Data, Error>,
        selection: DirectIrohSelection,
        key: DirectIrohLaunchKey,
        askedAt: TimeInterval,
        byPublicName: Bool
    ) {
        let answer: DirectRendezvousAnswer
        do {
            answer = try DirectRendezvous.answer(
                from: try result.get(),
                expecting: DirectRendezvousExpectation(
                    instanceID: selection.instanceID,
                    hostname: selection.host,
                    clientEndpointID: key.endpointID
                )
            )
        } catch {
            fetchDidFail(error, byPublicName: byPublicName)
            return
        }
        pageRetries = 0
        switch answer {
        case .unavailable(let retryAfterSeconds):
            Self.logger.info("Direct transport: the instance offers no direct path")
            settleMemoryFault(answered: nil)
            memory?.forget(selection)
            readAhead.forget()
            // The newest accepted answer speaks for the instance: whatever
            // an earlier one started, a dial under way included, ends, and
            // with it the question about an endpoint that is now forgotten.
            cancelDial()
            endPublicWord()
            dialSource = .answer
            guard endSessionReportingLoss(.lost(.notReady)) else {
                return
            }
            scheduleFetch(after: TimeInterval(retryAfterSeconds))
            emit(.answeredWithoutLink)
        case .ready(var offer):
            if byPublicName {
                memory?.publicSignIn(selection, offer.signIn)
            }
            // Only the App's kept key can have a lasting admission: said of
            // a key made for this launch, it is an ordinary one, and says
            // nothing of what is remembered.
            let ofTheKeptKey = selectionKeyIsKept && key.endpointID == selectionKey?.endpointID
            if !ofTheKeptKey {
                offer.isLasting = false
            }
            // The instance issued the answer after the request was sent, so
            // a deadline counted from then is never later than the
            // instance's own, whatever the phone's wall clock says and
            // however long the answer took to arrive.
            // A lasting admission is renewed by the instance itself: nothing
            // on this side runs out. The instance ends it, and then closes
            // the connection.
            let accepted = Lease(
                offer: offer,
                deadline: offer.isLasting ? .infinity : askedAt + TimeInterval(offer.lifetimeSeconds)
            )
            settleMemoryFault(answered: offer.endpointID)
            if let lost = lostLink, lost.accountID == selection.accountID, lost.instanceID == selection.instanceID {
                lostLink = nil
                if lost.endpointID != offer.endpointID {
                    emit(.peerBeganAgain)
                }
            }
            // What was dialled from memory and is not what this answer
            // names is over, its question to the public name with it,
            // before anything is asked about the endpoint this answer names.
            let dialledFromMemory = dialSource == .memory && (session != nil || dialStamp != nil || held != nil)
            if dialledFromMemory, lease?.offer.endpointID != offer.endpointID {
                if dialStamp != nil || held != nil {
                    memory?.fault(.keyChanged, .memory)
                }
                endPublicWord()
            }
            if ofTheKeptKey {
                if offer.isLasting {
                    if memory?.remember(selection, offer) == true {
                        askPublicName(offer.endpointID)
                    }
                } else {
                    // Not, or no longer, a lasting admission: nothing to dial without asking.
                    memory?.forget(selection)
                    readAhead.forget()
                }
            }
            if let waiting = held {
                if
                    offer.isLasting,
                    waiting.link.connection.closeReason == nil,
                    waiting.lease.offer.generation == offer.generation,
                    waiting.lease.offer.endpointID == offer.endpointID,
                    waiting.lease.offer.relay == offer.relay
                {
                    // While the path was held nothing of the page went over
                    // it, so this answer came by the public origin, from the
                    // instance itself, and names this endpoint: the path
                    // carries from now on, as the answer's own. The clock
                    // of the memory is not moved by it: only the public
                    // name's own yes does that.
                    dialSource = .answer
                    // The link passes to the live path: it is held no more.
                    held = nil
                    install(waiting.link, under: accepted, source: .answer)
                    scheduleFetch(after: max(
                        timing.refreshRetrySeconds,
                        TimeInterval(offer.lifetimeSeconds) * timing.refreshFraction
                    ))
                    return
                }
                // Another endpoint, no lasting admission, or a held
                // connection that has ended meanwhile: closed unused. The
                // return from memory ends here; what carries next is the
                // answer's own dial, and is not reported as its parts.
                dropHeld()
                dropLease()
                dialSource = .answer
                returnTimes = nil
            }
            let now = uptime()
            let remaining = accepted.deadline - now
            // An answer with too little left is not worth a dial, and an
            // instance that keeps sending such answers is asked no faster
            // than the retry ladder allows.
            guard remaining >= timing.minimumLifetimeSeconds else {
                fetchDidFail(DirectRendezvousRejection.invalidLifetime)
                return
            }
            let refresh = max(
                timing.refreshRetrySeconds,
                TimeInterval(offer.lifetimeSeconds) * timing.refreshFraction - max(0, now - askedAt)
            )
            if
                let session,
                session.offer.generation == offer.generation,
                session.offer.endpointID == offer.endpointID,
                session.offer.relay == offer.relay
            {
                // The same endpoint, addresses and relay: the path stays,
                // under the new answer's deadline. The instance advances
                // the generation when its relay or relay policy changes;
                // a changed relay under the same generation is retired too.
                lease = accepted
                dialSource = .answer
                session.authority.renew(deadline: accepted.deadline)
                armLeaseTimer()
                if offer.isLasting {
                    keepAskingPublicName(offer.endpointID)
                }
                scheduleFetch(after: refresh)
                if session.isExpired {
                    // Renewed after the old answer had run out, whether or
                    // not its timer had fired: usable again only once the
                    // path answers a probe.
                    session.isExpired = false
                    startProbe(.renewal)
                } else if let reason = probeReason, probeStamp != nil {
                    // A probe is under way on the lease this answer
                    // replaces. Its right to act ends with that lease and
                    // is not extended: the probe is retired, and the same
                    // question is asked again under the new lease.
                    startProbe(reason)
                }
                return
            }
            if
                session == nil, dialStamp != nil, offer.isLasting,
                let dialling = lease?.offer,
                dialling.generation == offer.generation,
                dialling.endpointID == offer.endpointID,
                dialling.relay == offer.relay
            {
                // The dial from memory is the dial this answer asks for: it
                // goes on, now as the answer's own. Nothing has gone over
                // it, so the answer came by the public origin.
                lease = accepted
                dialSource = .answer
                scheduleFetch(after: refresh)
                return
            }
            // A new endpoint key, address set or relay. The old path is retired
            // before the new one is dialled: new connections use the
            // public origin until the new path answers.
            guard endSessionReportingLoss(.lost(.superseded)) else {
                return
            }
            if let wait = probeHoldRemaining() {
                // This answer was asked for before the wait began (a dial
                // was still under way then): it is not dialled either. The
                // rendezvous is asked again when the wait is over.
                scheduleFetch(after: wait)
                return
            }
            dialSource = .answer
            startDial(under: accepted, key: key, host: selection.host)
            scheduleFetch(after: refresh)
        }
    }

    // MARK: Memory

    /// Dials the endpoint remembered for `selection`, if there is one, at
    /// once and beside the request that is about to be sent, and asks the
    /// public name about it. Once for a stay on a network.
    private func startFromMemory(_ selection: DirectIrohSelection, key: DirectIrohLaunchKey) {
        guard
            let memory, !memoryTried, session == nil, dialStamp == nil, held == nil,
            // Only the kept key is admitted without a request.
            selectionKeyIsKept, probeHoldRemaining() == nil
        else {
            return
        }
        memoryTried = true
        guard let offer = memory.remembered(selection), offer.endpointID != key.endpointID else {
            return
        }
        Self.logger.info("Direct transport: dialling the remembered endpoint")
        dialSource = .memory
        confirmedThisStay = false
        returnTimes = ReturnTimes(began: uptime())
        startDial(under: Lease(offer: offer, deadline: .infinity), key: key, host: selection.host)
        askPublicName(offer.endpointID)
    }

    /// A dial connected and its probe passed. A path from memory carries
    /// only once the instance has said yes for its endpoint in this stay;
    /// until then it is held, unreported and unused, and the public name is
    /// being asked about it.
    private func holdOrInstall(_ link: Link, under accepted: Lease, source: DirectDialSource) {
        returnTimes?.dialled = uptime()
        guard source == .memory, !confirmedThisStay else {
            install(link, under: accepted, source: source)
            return
        }
        Self.logger.info("Direct transport: the remembered path waits for the public name")
        lease = accepted
        held = (link, accepted)
        keepAskingPublicName(accepted.offer.endpointID)
        offerReadingAhead()
    }

    // MARK: Reading ahead of the yes

    /// Whether this return's rendezvous request waits for a path from
    /// memory that is being dialled and may read ahead of the yes: at most
    /// `DirectReadAhead.standMs`, once in a stay.
    private func waitsToReadAhead(_ selection: DirectIrohSelection) -> Bool {
        if aheadWait {
            return true
        }
        guard
            !aheadWaited, dialSource == .memory, dialStamp != nil, !confirmedThisStay,
            let endpointID = lease?.offer.endpointID
        else {
            return false
        }
        guard memory?.clean(selection) == true else {
            // Stores that are not clean open no window, now or at the next
            // return.
            readAhead.forget()
            return false
        }
        guard readAhead.mayBegin(endpointID, now: continuous(), sinceReturn: 0) else {
            return false
        }
        aheadWait = true
        aheadWaited = true
        aheadWaitTimer?.cancel()
        aheadWaitTimer = scheduler.schedule(after: TimeInterval(DirectReadAhead.standMs) / 1000) { [weak self] in
            self?.aheadWaitTimer = nil
            self?.endWaitToReadAhead()
        }
        return true
    }

    /// Whether a connection for this instance waits now for the remembered
    /// path of this return: at most `DirectReadAhead.standMs`, once in a stay.
    var waitsForRememberedPath: Bool {
        aheadWait
    }

    /// Returns when that wait is over, at once where none runs: so one
    /// that arrives as the wait ends never waits for another. False when
    /// the App is in the background by then: nothing is planned for a
    /// connection there.
    func rememberedPathDecided() async -> Bool {
        if aheadWait {
            await withCheckedContinuation { (waiter: CheckedContinuation<Void, Never>) in
                pathWaiters.append(waiter)
            }
        }
        return !isInBackground
    }

    /// The wait is over without a path that reads ahead: the rendezvous
    /// request is made now, as at every return.
    private func endWaitToReadAhead() {
        guard aheadWait else {
            return
        }
        aheadWait = false
        aheadWaitTimer?.cancel()
        aheadWaitTimer = nil
        if !readAhead.isOwed, fetchStamp == nil {
            startFetch()
        }
    }

    /// The held path stands. Where the rule allows it (`DirectReadAhead`)
    /// and the page's stores are clean, the controller is asked, by the
    /// report, whether the page holds its writes; it begins the reading
    /// ahead within the report or not at all.
    private func offerReadingAhead() {
        // Only while this return's rendezvous request still waits: once it
        // has been made, it may be on its way inside the page, and no path
        // begins to carry reads beside it.
        guard aheadWait, fetchStamp == nil, let waiting = held, let selection, let began = returnTimes?.began else {
            return
        }
        let endpointID = waiting.lease.offer.endpointID
        let sinceReturn = Int64(((uptime() - began) * 1000).rounded())
        guard memory?.clean(selection) == true else {
            // Stores that are not clean open no window, now or at the next
            // return.
            readAhead.forget()
            endWaitToReadAhead()
            return
        }
        guard readAhead.mayBegin(endpointID, now: continuous(), sinceReturn: sinceReturn) else {
            endWaitToReadAhead()
            return
        }
        emit(.standing)
        if held != nil {
            endWaitToReadAhead()
        }
    }

    /// The controller's yes to `.standing`: the held path carries from now
    /// on, reads only by the page's own hold, for `DirectReadAhead.owedMs`
    /// at most without the instance's yes.
    func beginReadingAhead() {
        guard
            aheadWait, fetchStamp == nil,
            let waiting = held, !confirmedThisStay, !readAhead.isOwed,
            waiting.link.connection.closeReason == nil
        else {
            return
        }
        held = nil
        aheadWait = false
        aheadWaitTimer?.cancel()
        aheadWaitTimer = nil
        readAhead.began(waiting.lease.offer.endpointID, now: continuous())
        aheadTimer?.cancel()
        aheadTimer = scheduler.schedule(after: TimeInterval(DirectReadAhead.owedMs) / 1000) { [weak self] in
            self?.aheadTimer = nil
            self?.endReadingAhead()
        }
        Self.logger.info("Direct transport: the remembered path carries reads ahead of the yes")
        install(waiting.link, under: waiting.lease, source: .memory)
    }

    /// The reading ahead ends without a yes: its time is over, or the page
    /// no longer holds its writes. The path is closed and the rendezvous
    /// asked by the public name, as after a loss; nothing is forgotten,
    /// for this was no word of the instance's.
    func endReadingAhead() {
        guard readAhead.isOwed else {
            return
        }
        Self.logger.info("Direct transport: no yes in time, the remembered path is closed")
        readAhead.ended()
        aheadTimer?.cancel()
        aheadTimer = nil
        fetchTimer?.cancel()
        fetchTimer = nil
        cancelFetch()
        endPublicWord()
        dialSource = .answer
        guard endSessionReportingLoss(.lost(.superseded)) else {
            return
        }
        dropLease()
        startFetch()
    }

    /// Reports, once, the return that read ahead: `answered_ms` is the
    /// public name's yes for that path, in milliseconds from the dial, or
    /// -1 when the path ended, or another took its place, without one. So
    /// the word `ahead` with a time says that the yes came and when.
    private func reportAheadReturn(yesAt: TimeInterval?) {
        guard let row = aheadReturn else {
            return
        }
        aheadReturn = nil
        var answered = -1
        if let yesAt {
            answered = Int(((yesAt - row.began) * 1000).rounded())
        }
        memory?.returned(DirectMemoryReturn(
            askedMs: row.askedMs, answeredMs: answered, dialledMs: row.dialledMs,
            carriedMs: row.carriedMs, word: .ahead
        ))
    }

    /// Whether the usable path carries reads with its yes still owed.
    var readsAhead: Bool {
        readAhead.isOwed
    }

    /// The yes came while the path read ahead: it carries everything, and
    /// the rendezvous request that waited is made.
    private func readingAheadWasConfirmed() {
        aheadTimer?.cancel()
        aheadTimer = nil
        guard let session else {
            return
        }
        session.authority.renew(deadline: lease?.deadline ?? .infinity)
        emit(.confirmed)
        if fetchStamp == nil, fetchTimer == nil {
            startFetch()
        }
    }

    /// Nothing reads ahead, waits to, or may at the next return.
    private func stopReadingAhead() {
        readAhead.ended()
        aheadTimer?.cancel()
        aheadTimer = nil
        aheadWait = false
        aheadWaitTimer?.cancel()
        aheadWaitTimer = nil
    }

    /// The held path carries from now on. One that ended while it was held
    /// (the instance closes a connection without a stream after five
    /// minutes, and nobody watches a held one) is not reported usable and
    /// lost in one breath: it is dropped as a dial that found no path, and
    /// the rendezvous answer's own dial follows.
    private func releaseHeld() {
        guard let waiting = held else {
            return
        }
        held = nil
        guard waiting.link.connection.closeReason == nil else {
            waiting.link.close()
            dropLease()
            dialSource = .answer
            returnTimes = nil
            // Asked now, also where the ladder had set a later time: the
            // yes has just shown that the instance can be reached.
            if fetchStamp == nil {
                startFetch()
            }
            return
        }
        install(waiting.link, under: waiting.lease, source: .memory)
    }

    /// The held path is closed without ever having carried anything.
    private func dropHeld() {
        guard let waiting = held else {
            return
        }
        held = nil
        waiting.link.close()
    }

    /// The public name said no: the path to that endpoint is closed, held
    /// or carrying, and the rendezvous is asked afresh. A request under way
    /// may have travelled over that path, so its answer is not waited for.
    /// If the path carried anything, the page, which may have been loaded
    /// over it, is cleaned and loaded again, after the path is closed, so
    /// that the load can only go by the public name.
    private func closePathAndAskAfresh(_ selection: DirectIrohSelection) {
        let carried = session != nil
        stopReadingAhead()
        fetchTimer?.cancel()
        fetchTimer = nil
        cancelFetch()
        cancelDial()
        endPublicWord()
        dialSource = .answer
        guard endSessionReportingLoss(.lost(.superseded)) else {
            return
        }
        dropLease()
        if carried {
            memory?.notHome(selection)
        }
        startFetch()
    }

    /// Whether what this App sends by itself should wait a moment rather
    /// than go by the public origin: a path that was dialled from memory is
    /// connected or on its way and carries nothing yet, because the instance
    /// has not said yes for it in this stay. Three seconds and a half at
    /// most from the dial.
    var awaitsPublicWord: Bool {
        // A path that reads ahead carries the page's reads and nothing of
        // this App's own: that waits for the yes too, three seconds at most.
        if readAhead.isOwed {
            return true
        }
        guard
            let began = returnTimes?.began, !confirmedThisStay,
            held != nil || (dialStamp != nil && dialSource == .memory)
        else {
            return false
        }
        return uptime() - began < DirectHomeConfirmer.seconds + 0.5
    }

    /// Asks the public name whether it still leads to `endpointID`, and
    /// again while a path to it stays open or held in front. A question
    /// about the same endpoint that is under way is left to answer: a newer
    /// one in its place would throw its answer away, and that may be a no.
    private func askPublicName(_ endpointID: DirectEndpointID) {
        guard let memory, let selection, !isInBackground else {
            return
        }
        if confirmStamp != nil, confirmEndpoint == endpointID {
            return
        }
        confirmTimer?.cancel()
        confirmTimer = nil
        confirmTask?.cancel()
        stamp += 1
        let token = stamp
        confirmStamp = token
        confirmEndpoint = endpointID
        let confirm = memory.confirm
        let reject = memory.reject
        let host = selection.host
        if returnTimes?.asked == nil {
            returnTimes?.asked = uptime()
        }
        confirmTask = Task { @MainActor [weak self] in
            let word = await confirm(host, endpointID)
            if word == .another {
                // Before anything else, and whatever has happened to this
                // selection meanwhile (another instance, the background, a
                // change of network): the public name's no is never lost.
                reject(selection, endpointID)
            }
            guard let self else {
                return
            }
            guard self.confirmStamp == token, self.selection == selection else {
                // A no that comes late, for an earlier selection of the
                // same instance on the same store (every return makes a new
                // one): it is still that instance's word on the endpoint,
                // and a path to it is closed as by any no.
                if
                    word == .another, let current = self.selection,
                    current.accountID == selection.accountID, current.instanceID == selection.instanceID,
                    current.storeIdentifier == selection.storeIdentifier
                {
                    self.publicNameDidAnswer(.another, for: endpointID, selection: current, question: token)
                }
                return
            }
            // Still the question under way while its answer is taken: a
            // path that begins to carry in there asks no second one beside it.
            self.publicNameDidAnswer(word, for: endpointID, selection: selection, question: token)
            if self.confirmStamp == token {
                self.confirmStamp = nil
                self.confirmEndpoint = nil
                self.confirmTask = nil
            }
        }
    }

    private func publicNameDidAnswer(
        _ word: DirectHomeConfirmation,
        for endpointID: DirectEndpointID,
        selection: DirectIrohSelection,
        question: Int
    ) {
        let aboutThePath = lease?.offer.endpointID == endpointID
        if returnTimes?.answered == nil {
            returnTimes?.answered = uptime()
        }
        switch word {
        case .current:
            memory?.confirmed(selection, endpointID)
            // The public name's own yes: the clock of the window, and the
            // end of a reading ahead.
            let endedReadingAhead = readAhead.yes(endpointID, now: continuous())
            if aboutThePath {
                confirmedThisStay = true
                releaseHeld()
            }
            if endedReadingAhead {
                reportAheadReturn(yesAt: uptime())
                readingAheadWasConfirmed()
            }
        case .another:
            readAhead.forget()
            // The public name leads to another endpoint: what was remembered
            // is forgotten (the question's own task has done that already),
            // and a path to it is closed before anything is sent on it, or
            // anything more.
            Self.logger.info("Direct transport: the public name no longer leads to the remembered endpoint")
            guard aboutThePath, session != nil || dialStamp != nil || held != nil else {
                return
            }
            if dialStamp != nil || held != nil, dialSource == .memory {
                memory?.fault(.keyChanged, .memory)
                memoryFault = nil
            }
            closePathAndAskAfresh(selection)
            return
        case .nothing:
            // Neither yes nor no: nothing is moved, forgotten, begun or
            // ended. A held path stays held.
            break
        }
        // While a path to this endpoint stays open or held, the public name
        // is asked again; not when what this answer led to ended the
        // question itself.
        guard aboutThePath, confirmStamp == question, session != nil || dialStamp != nil || held != nil else {
            return
        }
        // Sooner while a path from memory still waits for the yes, held or
        // reading ahead.
        let waits = held != nil || readAhead.isOwed
            || (dialStamp != nil && dialSource == .memory && !confirmedThisStay)
        confirmTimer = scheduler.schedule(after: waits ? timing.confirmWithoutYesSeconds : timing.confirmEverySeconds) {
            [weak self] in
            guard let self else {
                return
            }
            self.confirmTimer = nil
            // The lease in force says whether the path has a deadline of its
            // own: the session keeps the answer it was made under.
            if self.session != nil, let live = self.lease?.offer, live.isLasting {
                self.askPublicName(live.endpointID)
            } else if let waiting = self.held {
                self.askPublicName(waiting.lease.offer.endpointID)
            }
        }
    }

    /// Makes sure the public name is being asked about a path that stays
    /// open without a deadline of its own, or is held.
    private func keepAskingPublicName(_ endpointID: DirectEndpointID) {
        if confirmStamp == nil, confirmTimer == nil {
            askPublicName(endpointID)
        }
    }

    private func endPublicWord() {
        confirmTimer?.cancel()
        confirmTimer = nil
        confirmTask?.cancel()
        confirmTask = nil
        confirmStamp = nil
        confirmEndpoint = nil
        confirmedThisStay = false
        returnTimes = nil
    }

    /// A dial from memory that failed gets its word once the next answer
    /// has said whether the instance's endpoint key is still the one that
    /// was dialled (`answered`; nil when the answer names none).
    private func settleMemoryFault(answered endpointID: DirectEndpointID?) {
        guard let held = memoryFault else {
            return
        }
        memoryFault = nil
        let changed = endpointID.map { $0 != held.endpointID } ?? false
        memory?.fault(changed ? .keyChanged : held.fault, .memory)
    }

    /// Whether a dial got as far as sending packets: it connected, or its
    /// connect was started and failed. A dial that ended at the bind, or
    /// whose connect was never allowed to start, sent nothing, and so says
    /// nothing of the Local Network question.
    private static func reachedTheNetwork(_ outcome: Result<Link, Error>) -> Bool {
        guard case .failure(let error) = outcome else {
            return true
        }
        guard let failure = error as? DialFailure else {
            return false
        }
        if failure.underlying is CancellationError {
            return false
        }
        switch failure.underlying as? DirectIrohError {
        case .stale, .cancelled:
            return false
        default:
            return true
        }
    }

    /// The fixed word for how a dial ended without a link.
    private static func fault(for error: Error) -> DirectDialFault {
        let failure = error as? DialFailure
        let underlying = failure?.underlying ?? error
        if failure?.carriedNothing == true {
            return .no200
        }
        if underlying is CancellationError {
            return .givenUp
        }
        switch underlying as? DirectIrohError {
        case .timedOut:
            return failure == nil ? .bind : .noAnswer
        case .wrongPeer:
            return .wrongPeer
        case .stale, .cancelled:
            return .givenUp
        case .probeRefused:
            return .no200
        default:
            break
        }
        if failure == nil {
            // Nothing was bound: the endpoint itself could not be opened.
            return .bind
        }
        let text = String(describing: underlying).lowercased()
        if text.contains("admission") || text.contains("closed by peer") || text.contains("applicationclosed") {
            return .refused
        }
        if text.contains("timed out") || text.contains("timedout") {
            return .noAnswer
        }
        return .other
    }

    // MARK: The lease

    private func armLeaseTimer() {
        leaseTimer?.cancel()
        leaseTimer = nil
        guard let lease, lease.deadline.isFinite else {
            // A lasting admission has no deadline on this side.
            return
        }
        leaseTimer = scheduler.schedule(after: max(0, lease.deadline - uptime())) { [weak self] in
            guard let self else {
                return
            }
            self.leaseTimer = nil
            // The clock decides, not the timer: one that fires early only
            // sets itself again.
            self.reconcileLease()
            if let lease = self.lease, self.uptime() < lease.deadline {
                self.armLeaseTimer()
            }
        }
    }

    private func dropLease() {
        leaseTimer?.cancel()
        leaseTimer = nil
        lease = nil
    }

    /// Compares the lease with the clock and, if it has run out, makes the
    /// state say so. It runs first wherever the main actor commits or
    /// reports something under the lease: before a stream is admitted or
    /// adopted, before a probe is started, when a request, a dial, or a
    /// probe ends, on `pathDidFail`, on a network change, and when the
    /// lease's wake-up or the next-request timer fires. It does not guard
    /// the network actions themselves: those run in other tasks, and each
    /// asks its `DirectIrohAuthority` in the step that starts it.
    private func reconcileLease() {
        // The three seconds of a reading ahead are read from the clock
        // here too, whether or not their timer has run yet.
        if readAhead.isOver(now: continuous()) {
            endReadingAhead()
        }
        guard let lease, uptime() >= lease.deadline else {
            return
        }
        guard let session else {
            // Still dialling under it: the dial is given up.
            if dialStamp != nil {
                cancelDial()
                scheduleRetry()
            } else {
                dropLease()
            }
            return
        }
        guard !session.isExpired else {
            return
        }
        // No newer answer was accepted in time: every refresh failed, or
        // none came back. Nothing is opened or probed on the path any more.
        // It is kept but not usable, so what it already carries is not
        // closed on the phone's own timing; the instance closes the
        // connection when the admission ends, and that is reported as
        // `lost`.
        Self.logger.info("Direct transport: the rendezvous answer ran out")
        session.isExpired = true
        cancelProbe()
        debounceTimer?.cancel()
        debounceTimer = nil
        let wasUsable = session.suspend()
        raiseFloor()
        ensureAsking()
        if wasUsable {
            counts.verifications += 1
            emit(.verifying)
        }
    }

    /// Makes sure the rendezvous is asked again, unless a request is under
    /// way or already set.
    private func ensureAsking() {
        if fetchStamp == nil, fetchTimer == nil {
            startFetch()
        }
    }

    private func fetchDidFail(_ error: Error, byPublicName: Bool = false) {
        // A fixed word for every way a request ends without an accepted
        // answer, and whether a path or a dial stood: which wait follows
        // depends on both. Counted for the instance's log as well.
        let word = Self.requestFault(for: error)
        let standing = requestStanding
        if let rejection = error as? DirectRendezvousRejection {
            Self.logger.info(
                "Direct transport: rendezvous answer not accepted: \(String(describing: rejection), privacy: .public)"
            )
        } else {
            Self.logger.info(
                "Direct transport: rendezvous request failed: \(word.rawValue, privacy: .public) with \(standing.rawValue, privacy: .public)"
            )
        }
        memory?.requestFault(word, standing)
        if case .refused(let status)? = error as? DirectRendezvousFetchError, status == 401, let selection {
            // The instance asks for a sign-in: what was remembered belonged
            // to the one that is over, and so did a path dialled from it or
            // kept by it. An ordinary path runs out with its answer.
            memory?.forget(selection)
            readAhead.forget()
            if byPublicName {
                memory?.signInAsked(selection)
            }
            if lease?.deadline.isFinite == false {
                endPublicWord()
                cancelDial()
                dialSource = .answer
                guard endSessionReportingLoss(.lost(.revocation)) else {
                    return
                }
                dropLease()
            }
        }
        if
            let fetchError = error as? DirectRendezvousFetchError,
            fetchError == .pageNotReady,
            pageRetries < timing.pageRetryLimit
        {
            // The page was not there to ask through: nothing was asked of
            // the instance. That is over in a moment, at a return above
            // all, so it is tried again at once, also while a path stands
            // or a dial is under way; it extends and ends nothing there.
            pageRetries += 1
            scheduleFetch(after: timing.pageRetrySeconds)
            return
        }
        if session != nil || dialStamp != nil {
            // A refresh failed while an accepted answer is in force, for a
            // path or for a dial under way. It extends nothing and ends
            // nothing: the lease runs as it was going to, and the
            // rendezvous is asked again soon.
            scheduleFetch(after: timing.refreshRetrySeconds)
            return
        }
        scheduleRetry()
    }

    /// The fixed word for how a rendezvous request ended without an
    /// accepted answer.
    private static func requestFault(for error: Error) -> DirectRequestFault {
        if error is DirectRendezvousRejection {
            return .rejected
        }
        if error is CancellationError {
            return .cancelled
        }
        if case .refused(let status)? = error as? DirectRendezvousFetchError {
            return status == 401 ? .refused401 : status == 403 ? .refused403 : .refused
        }
        switch error as? DirectRendezvousFetchError {
        case .pageNotReady:
            return .pageNotReady
        case .controlled:
            return .controlled
        case .failed:
            return .failed
        default:
            break
        }
        switch error as? DirectIrohError {
        case .timedOut:
            return .timedOut
        case .cancelled:
            return .cancelled
        case .stale:
            return .stale
        default:
            return .other
        }
    }

    private func scheduleRetry() {
        let ladder = timing.retryLadder
        let delay = ladder.isEmpty ? 1 : ladder[min(failures, ladder.count - 1)]
        failures += 1
        scheduleFetch(after: max(delay, probeHoldRemaining() ?? 0))
    }

    // MARK: A link that connects and carries nothing

    /// A dial connected and its probe then ended without the instance's
    /// `200`. From the `probeHoldAfter`th in a row, for this instance on
    /// this network, the next dial waits.
    private func probeFailedAfterConnecting() {
        guard let selection else {
            return
        }
        let network = network.identity()
        var counted = ProbeFailures(
            host: selection.host, store: selection.storeIdentifier, network: network, count: 0, holdUntil: nil
        )
        if let known = probeFailures,
           known.host == counted.host, known.store == counted.store, known.network == network {
            counted = known
        }
        counted.count += 1
        let waits = timing.probeHoldSeconds
        if counted.count >= timing.probeHoldAfter, !waits.isEmpty {
            let wait = waits[min(counted.count - timing.probeHoldAfter, waits.count - 1)]
            counted.holdUntil = uptime() + wait
            Self.logger.info(
                "Direct transport: \(counted.count, privacy: .public) links connected and carried nothing; the next dial waits \(Int(wait), privacy: .public) s"
            )
        }
        probeFailures = counted
    }

    /// How long the selected instance is not to be dialled yet, if at all.
    /// The count is the instance's on the network it was made on: asked for
    /// another instance or on another network, it is dropped.
    private func probeHoldRemaining() -> TimeInterval? {
        guard let known = probeFailures else {
            return nil
        }
        guard
            let selection,
            known.host == selection.host,
            known.store == selection.storeIdentifier,
            known.network == network.identity()
        else {
            probeFailures = nil
            return nil
        }
        guard let until = known.holdUntil else {
            return nil
        }
        let remaining = until - uptime()
        return remaining > 0 ? remaining : nil
    }

    private func scheduleFetch(after seconds: TimeInterval) {
        fetchTimer?.cancel()
        fetchTimer = scheduler.schedule(after: seconds) { [weak self] in
            guard let self else {
                return
            }
            self.fetchTimer = nil
            self.reconcileLease()
            self.ensureAsking()
        }
    }

    private func cancelFetch() {
        if fetchStamp != nil {
            // A request under way is broken off here: the App left, the
            // network changed, its path ended, or another request takes
            // its place. Its task ends without a word of its own, so it is
            // counted now, with what stands at this moment.
            let standing = requestStanding
            Self.logger.info(
                "Direct transport: rendezvous request failed: cancelled with \(standing.rawValue, privacy: .public)"
            )
            memory?.requestFault(.cancelled, standing)
        }
        fetchTask?.cancel()
        fetchTask = nil
        fetchStamp = nil
    }

    /// What stands for a rendezvous request at this moment.
    private var requestStanding: DirectRequestStanding {
        session != nil ? .path : dialStamp != nil ? .dial : .nothing
    }

    // MARK: Dial

    private func startDial(under accepted: Lease, key: DirectIrohLaunchKey, host: String) {
        cancelDial()
        counts.dials += 1
        lease = accepted
        armLeaseTimer()
        let offer = accepted.offer
        stamp += 1
        let token = stamp
        dialStamp = token
        // Fixed at the lease the dial starts under. A newer answer replaces
        // the dial; it never lends this one its time.
        let deadline = DirectIrohLeaseDeadline(deadline: accepted.deadline, clock: uptime)
        let engine = engine
        let timing = timing
        dialTask = Task { @MainActor [weak self] in
            let outcome = await DirectIrohTransport.dial(
                offer,
                key: key,
                host: host,
                engine: engine,
                timing: timing,
                lease: deadline
            )
            // A dial that ends after its lease ran out is given up here,
            // before its result can be taken.
            self?.reconcileLease()
            guard let self, self.dialStamp == token else {
                // Deselected, replaced, run out, or in the background
                // meanwhile.
                if case .success(let link) = outcome {
                    link.close()
                }
                return
            }
            self.dialStamp = nil
            self.dialTask = nil
            self.dialDidFinish(outcome, lease: accepted)
        }
    }

    /// Binds an endpoint, dials the answer's endpoint at the admitted
    /// addresses, checks the peer's identity, and probes.
    ///
    /// Each stage starts through `directIrohCall` with the dial's lease: it
    /// starts only if the lease allows it at that moment and the dial is
    /// still waiting for it. A bind or a connect that ends after the lease
    /// ran out is followed by nothing, and so is one whose dial was timed
    /// out, withdrawn, or replaced in the meantime: the stage's task finds
    /// nobody waiting. A stage that does not start closes what the stage
    /// before produced. On any failure, and when its task is cancelled,
    /// everything the dial opened is closed; closing the endpoint is what
    /// ends a dial the binding still runs.
    private nonisolated static func dial(
        _ offer: DirectRendezvousOffer,
        key: DirectIrohLaunchKey,
        host: String,
        engine: any DirectIrohEngine,
        timing: DirectIrohTiming,
        lease: DirectIrohLeaseDeadline
    ) async -> Result<Link, Error> {
        let allowed: @Sendable () -> Bool = {
            lease.allowsStart
        }
        // An endpoint or a connection that arrives when nobody takes it any
        // more is closed, whichever step it was lost at: a call that was
        // left, or a deadline that was taken in the same instant.
        let closeEndpoint: @Sendable (any DirectIrohEndpoint) -> Void = { late in
            _ = Task {
                await late.close()
            }
        }
        let closeConnection: @Sendable (any DirectIrohConnection) -> Void = { late in
            late.close()
        }
        let endpoint: any DirectIrohEndpoint
        do {
            endpoint = try await directIrohDeadline(timing.bindSeconds, discard: closeEndpoint) {
                try await directIrohCall(
                    allowed: allowed,
                    discard: closeEndpoint,
                    { () async throws -> any DirectIrohEndpoint in
                        // Relays only for an answer under a known relay
                        // policy; otherwise none, as before.
                        try await engine.bind(secretKey: key.secret, relayURLs: offer.relay?.relayURLs ?? [])
                    }
                )
            }
        } catch {
            return .failure(error)
        }
        do {
            let addresses = offer.addresses.map(\.socketAddress)
            let alpn = Data(DirectRendezvous.alpn.utf8)
            let connection: any DirectIrohConnection = try await directIrohDeadline(
                offer.relay == nil ? timing.dialSeconds : timing.relayDialSeconds,
                discard: closeConnection
            ) {
                try await directIrohCall(
                    allowed: allowed,
                    discard: closeConnection,
                    { () async throws -> any DirectIrohConnection in
                        try await endpoint.connect(
                            to: offer.endpointID,
                            addresses: addresses,
                            relayURL: offer.relay?.url,
                            alpn: alpn
                        )
                    }
                )
            }
            // The handshake already proves the identity that was dialled;
            // this is the second line.
            guard connection.remoteEndpointID == offer.endpointID else {
                connection.close()
                throw DirectIrohError.wrongPeer
            }
            do {
                try await DirectIrohProbe.run(
                    on: connection,
                    host: host,
                    within: timing.probeBound(
                        relayOffered: offer.relay != nil, selected: connection.selectedPath
                    ),
                    lease: lease
                )
            } catch {
                connection.close()
                throw ProbeFailure(underlying: error)
            }
            return .success(Link(endpoint: endpoint, connection: connection))
        } catch {
            // Read before the endpoint closes: what this device could offer
            // is the diagnosis of a failed attempt.
            let local = endpoint.localFamilies
            Task {
                await endpoint.close()
            }
            let probe = error as? ProbeFailure
            return .failure(DialFailure(
                underlying: probe?.underlying ?? error, local: local, carriedNothing: probe?.isVerdict ?? false
            ))
        }
    }

    /// The probe of a connection that had just been made did not end with
    /// the instance's `200`.
    private struct ProbeFailure: Error {
        let underlying: Error

        /// Whether that says something of the link: it does unless the
        /// probe was not allowed to finish (the answer's lifetime ran out,
        /// or the dial was given up).
        var isVerdict: Bool {
            let own = underlying as? DirectIrohError
            return own != .stale && own != .cancelled && !(underlying is CancellationError)
        }
    }

    /// A dial that failed after its endpoint was bound, with what the
    /// endpoint could offer.
    private struct DialFailure: Error {
        let underlying: Error
        let local: DirectAddressFamilies?
        /// The dial connected, and its probe then got no `200`.
        let carriedNothing: Bool
    }

    /// Records how an attempt ended, for `pathDiagnostics` and the log.
    /// Families and counts only: no address, key, or identity.
    private func recordAttempt(_ offer: DirectRendezvousOffer, local: DirectAddressFamilies?, path: DirectPathKind?) {
        let attempt = DirectDialAttempt(
            offered: DirectAddressFamilies(socketAddresses: offer.addresses.map(\.socketAddress)),
            offeredRelay: offer.relay != nil,
            local: local,
            path: path
        )
        attempts.append(attempt)
        if attempts.count > DirectPathDiagnostics.attemptLimit {
            attempts.removeFirst(attempts.count - DirectPathDiagnostics.attemptLimit)
        }
        let localText = local.map { "ipv4=\($0.ipv4) ipv6=\($0.ipv6)" } ?? "unknown"
        Self.logger.info(
            """
            Direct transport attempt: offered ipv4=\(attempt.offered.ipv4, privacy: .public) \
            ipv6=\(attempt.offered.ipv6, privacy: .public) relay=\(attempt.offeredRelay, privacy: .public) \
            local \(localText, privacy: .public) result=\(path?.rawValue ?? "failed", privacy: .public)
            """
        )
    }

    private func dialDidFinish(_ outcome: Result<Link, Error>, lease dialled: Lease) {
        // The lease in force: an answer that adopted this dial replaced the
        // one it was started under (`fetchDidFinish`).
        let accepted = lease.map { $0.offer.endpointID == dialled.offer.endpointID ? $0 : dialled } ?? dialled
        let offer = accepted.offer
        let source = dialSource
        if source == .answer, offer.addresses.contains(where: { $0.kind == .lan }), Self.reachedTheNetwork(outcome) {
            // Packets went to local addresses under an answer: the Local
            // Network question has had its moment in this installation.
            memory?.dialledLocally()
        }
        guard case .success(let link) = outcome else {
            if case .failure(let failure) = outcome {
                recordAttempt(offer, local: (failure as? DialFailure)?.local, path: nil)
                // A dial that did not connect is not one of them, and
                // ends nothing: only a dial that passes does.
                if (failure as? DialFailure)?.carriedNothing == true {
                    probeFailedAfterConnecting()
                }
                let word = Self.fault(for: failure)
                if source == .memory {
                    // Its word waits for the next answer: the instance's
                    // endpoint key may have changed.
                    memoryFault = (word, offer.endpointID)
                } else {
                    memory?.fault(word, .answer)
                }
            }
            Self.logger.info("Direct transport: no path to the instance")
            dropLease()
            if source == .memory {
                // No answer was involved, so none is reported as having
                // ended without a link. The request sent beside this dial
                // goes on; if none is under way or set, one is sent. The
                // public name's answer is still awaited: its "no" forgets
                // what was remembered, whether or not the dial got through.
                returnTimes = nil
                dialSource = .answer
                if confirmStamp == nil {
                    // The yes came before the dial failed: nothing of it
                    // outlives the dial (a question still under way stays).
                    endPublicWord()
                }
                // No path will stand: what waited for it waits no longer.
                endWaitToReadAhead()
                ensureAsking()
                return
            }
            scheduleRetry()
            emit(.answeredWithoutLink)
            return
        }
        holdOrInstall(link, under: accepted, source: source)
    }

    /// The path carries from now on: it becomes the live path and is reported usable.
    private func install(_ link: Link, under accepted: Lease, source: DirectDialSource) {
        // A row that still waits belongs to a path that is over.
        reportAheadReturn(yesAt: nil)
        installs += 1
        let offer = accepted.offer
        lease = accepted
        if let times = returnTimes {
            // What this return from memory consisted of, in milliseconds
            // from its dial: when the public name was asked and answered,
            // when the dial was through, when the path began to carry, and
            // on whose word. Numbers only.
            returnTimes = nil
            func ms(_ at: TimeInterval?) -> Int {
                guard let at else {
                    return -1
                }
                return Int(((at - times.began) * 1000).rounded())
            }
            let carried = ms(uptime())
            let said: DirectMemoryReturn.Word = source == .answer ? .answer : readAhead.isOwed ? .ahead : .yes
            let word = said.rawValue
            if said == .ahead {
                // Its row waits for the yes (`reportAheadReturn`).
                aheadReturn = (
                    began: times.began, askedMs: ms(times.asked), dialledMs: ms(times.dialled), carriedMs: carried
                )
            } else {
                memory?.returned(DirectMemoryReturn(
                    askedMs: ms(times.asked), answeredMs: ms(times.answered), dialledMs: ms(times.dialled),
                    carriedMs: carried, word: said
                ))
            }
            Self.logger.info(
                """
                Direct transport return from memory: asked_ms=\(ms(times.asked), privacy: .public) \
                answered_ms=\(ms(times.answered), privacy: .public) dial_ms=\(ms(times.dialled), privacy: .public) \
                carried_ms=\(carried, privacy: .public) word=\(word, privacy: .public)
                """
            )
        }
        stamp += 1
        let session = Session(
            id: stamp,
            offer: offer,
            link: link,
            // A path that reads ahead may start streams for three seconds
            // and no longer, until the yes renews it.
            authority: DirectIrohAuthority(
                deadline: readAhead.isOwed
                    ? min(accepted.deadline, uptime() + TimeInterval(DirectReadAhead.owedMs) / 1000)
                    : accepted.deadline,
                clock: uptime
            )
        )
        self.session = session
        probeFailures = nil
        session.lastPath = link.connection.selectedPath
        recordAttempt(offer, local: link.endpoint.localFamilies, path: session.lastPath)
        watchPath(of: session)
        watchClose(of: session)
        stableTimer?.cancel()
        stableTimer = scheduler.schedule(after: timing.stableSeconds) { [weak self] in
            self?.stableTimer = nil
            self?.failures = 0
        }
        Self.logger.info("Direct transport: usable")
        if offer.isLasting || source == .memory {
            keepAskingPublicName(offer.endpointID)
        }
        emit(.usable(generation: offer.generation))
    }

    private func cancelDial() {
        // Cancelling the task closes the gate of whatever stage it was
        // waiting on, at once: a stage that has not started does not.
        dialTask?.cancel()
        dialTask = nil
        dialStamp = nil
        // A held path is a dial that has not been delivered yet.
        dropHeld()
        if session == nil {
            // The answer that was being dialled is given up with its dial.
            dropLease()
        }
    }

    // MARK: The live path

    private func watchClose(of session: Session) {
        let connection = session.link.connection
        let id = session.id
        Task { @MainActor [weak self] in
            let text = await connection.closed()
            self?.connectionDidClose(id, text)
        }
    }

    private func connectionDidClose(_ id: Int, _ text: String) {
        guard let session, session.id == id else {
            return
        }
        // Our own lease comes first: a connection this App had no more
        // right to use did not die of its path, however it ended. The
        // deadline is read here too, in case its timer has not run yet.
        let expired = session.isExpired || (lease.map { uptime() >= $0.deadline } ?? false)
        sessionDidEnd(retryNow: false, cause: expired ? .leaseExpired : DirectLossCause(closeText: text))
    }

    /// The path is gone: it is reported with its cause, closed, and the
    /// next attempt is arranged.
    private func sessionDidEnd(retryNow: Bool, cause: DirectLossCause) {
        Self.logger.info("Direct transport: lost (\(cause.rawValue, privacy: .public))")
        if let session, let selection {
            lostLink = (selection.accountID, selection.instanceID, session.offer.endpointID)
        }
        guard endSessionReportingLoss(.lost(cause)) else {
            return
        }
        // The path is gone: its question to the public name goes with it
        // (a no still on its way is not lost: `askPublicName`).
        endPublicWord()
        dialSource = .answer
        cancelFetch()
        if retryNow {
            failures = 0
            pageRetries = 0
            startFetch()
        } else {
            scheduleRetry()
        }
    }

    private func startProbe(_ reason: ProbeReason) {
        // Nothing is probed under an answer that has run out.
        reconcileLease()
        guard let session, !session.isExpired, let selection else {
            return
        }
        cancelProbe()
        stamp += 1
        let token = stamp
        probeStamp = token
        let connection = session.link.connection
        let host = selection.host
        // Longer while the path is the relay: every probe of a path in use
        // crosses the same two legs as the dial's.
        let seconds = timing.probeBound(
            relayOffered: session.offer.relay != nil, selected: connection.selectedPath
        )
        // Fixed at the deadline of the lease in force now. It is asked
        // where each of the probe's actions starts, which is after this
        // task was scheduled and after its own awaits. A newer answer does
        // not extend it: it retires this probe and starts another.
        let deadline = DirectIrohLeaseDeadline(
            deadline: lease?.deadline ?? uptime(),
            clock: uptime
        )
        probeReason = reason
        switch reason {
        case .networkChange:
            counts.probesAfterPathUpdate += 1
        case .candidateFailure:
            counts.probesAfterCandidateFailure += 1
        case .renewal:
            counts.probesAfterRenewal += 1
        case .probation:
            // Not a check of a path in use: it is in no count.
            break
        }
        probeTask = Task { @MainActor [weak self] in
            let verdict: ProbeVerdict
            do {
                try await DirectIrohProbe.run(
                    on: connection,
                    host: host,
                    within: seconds,
                    lease: deadline
                )
                verdict = .passed
            } catch DirectIrohError.stale {
                verdict = .refused
            } catch {
                verdict = .failed
            }
            // A probe that ends after the lease ran out reports nothing.
            self?.reconcileLease()
            guard let self, self.probeStamp == token else {
                return
            }
            self.probeStamp = nil
            self.probeTask = nil
            self.probeReason = nil
            self.probeDidFinish(verdict, reason: reason)
        }
    }

    private func probeDidFinish(_ verdict: ProbeVerdict, reason: ProbeReason) {
        guard let session, !session.isExpired else {
            return
        }
        switch verdict {
        case .passed:
            break
        case .failed:
            // A probe also fails on a connection that has just closed. A
            // close the instance sent (or this App's own), read now, says
            // more than the probe's failure and comes first: it is not a
            // dead path. After that, a
            // loss the network change's own probe found is the network
            // change's, whatever the connection says of itself; any other
            // probe's failure is the connection's own end if it has one.
            let closed = session.link.connection.closeReason.map(DirectLossCause.init(closeText:))
            let cause: DirectLossCause
            if let closed, closed.linkEnd == .instanceEnded {
                cause = closed
            } else if reason == .networkChange {
                cause = .networkChange
            } else {
                cause = closed ?? .probeTimeout
            }
            sessionDidEnd(retryNow: reason == .networkChange, cause: cause)
            return
        case .refused:
            // The probe was not allowed to finish, and the lease in force
            // has not run out: it is no verdict on the path. The question
            // is asked again under the lease in force now.
            startProbe(reason)
            return
        }
        switch reason {
        case .candidateFailure:
            // The path answers: the failed candidate was refused or slow.
            isSpacingFailureProbes = true
            spacingTimer?.cancel()
            spacingTimer = scheduler.schedule(after: timing.failureProbeSpacingSeconds) { [weak self] in
                self?.spacingTimer = nil
                self?.isSpacingFailureProbes = false
            }
        case .networkChange:
            session.isUsable = true
            // The contract asks again after a network change. An answer of
            // the same generation keeps this path.
            startFetch()
            emit(.usable(generation: session.offer.generation))
        case .renewal:
            session.isUsable = true
            emit(.usable(generation: session.offer.generation))
        case .probation:
            // It answers: nothing changes, and nothing is reported.
            break
        }
    }

    private func cancelProbe() {
        // As for a dial: cancelling the task closes the gate of the action
        // it was waiting on.
        probeTask?.cancel()
        probeTask = nil
        probeStamp = nil
        probeReason = nil
    }

    /// Closes the live path, if there is one: its streams, its connection,
    /// and its endpoint. Reports nothing.
    private func endSession() {
        if let ending = detachSession() {
            close(ending)
        }
    }

    /// Detaches the live path, if there is one, and returns it: from here
    /// nothing is opened, probed, or timed on it, and nothing of it is
    /// left in this transport's state. Its streams and connection stay
    /// open until `close(_:)`. Reports nothing.
    private func detachSession() -> Session? {
        cancelProbe()
        debounceTimer?.cancel()
        debounceTimer = nil
        stableTimer?.cancel()
        stableTimer = nil
        spacingTimer?.cancel()
        spacingTimer = nil
        isSpacingFailureProbes = false
        guard let session else {
            return nil
        }
        // However the path ends, nothing reads ahead on it any more, and
        // a row that waited for the yes is reported without one.
        reportAheadReturn(yesAt: nil)
        readAhead.ended()
        aheadTimer?.cancel()
        aheadTimer = nil
        dropLease()
        self.session = nil
        raiseFloor()
        return session
    }

    private func close(_ session: Session) {
        session.cancelStreams()
        session.link.close()
    }

    /// Ends the live path, if there is one, and reports its loss (`lost`, or
    /// `report`) between detaching it and closing it. Whoever hears the report closes
    /// and counts the relays the path carried in that same turn
    /// (`DirectPathController` takes their claims there); a stream closed
    /// before that would look to it as one that ended on its own, and its
    /// page would not be told to reconnect. The path is closed whatever the
    /// report led to. `false` when the report led to new work here (another
    /// selection, a return to the foreground, a new attempt): that work is
    /// its owner's, and the caller does nothing more.
    private func endSessionReportingLoss(_ report: DirectIrohReport) -> Bool {
        guard let ending = detachSession() else {
            return true
        }
        let current = (selection: selection, stamp: stamp, isInBackground: isInBackground)
        emit(report)
        close(ending)
        return selection == current.selection
            && stamp == current.stamp
            && isInBackground == current.isInBackground
    }

    private func stopWork() {
        fetchTimer?.cancel()
        fetchTimer = nil
        cancelFetch()
        cancelDial()
        aheadWait = false
        aheadWaitTimer?.cancel()
        aheadWaitTimer = nil
        endSession()
        endPublicWord()
        // A dial from memory that ended with the selection keeps its word.
        settleMemoryFault(answered: nil)
        dialSource = .answer
    }

    private func emit(_ report: DirectIrohReport) {
        self.report?(report)
    }

    /// Reports each change of the kind of path the session's connection
    /// runs on (relay, IPv4, IPv6) while the session is current and usable.
    private func watchPath(of session: Session) {
        let id = session.id
        let fence = session.pathFence
        let connection = session.link.connection
        session.pathWatch = connection.watchSelectedPath { [weak self, weak connection] kind in
            // A report says that the paths changed: the selected one is
            // read now, here, not a turn of the main actor later. Found to
            // be the one it was, nothing changes (`PathFence`).
            _ = fence.observe { connection?.selectedPathRead }
            Task { @MainActor [weak self] in
                self?.pathDidChange(to: kind, session: id)
            }
        }
    }

    private func pathDidChange(to kind: DirectPathKind?, session id: Int) {
        guard let session, session.id == id, session.lastPath != kind else {
            return
        }
        session.lastPath = kind
        // While the path is verified again, or after its answer ran out, the
        // next `usable` report carries the path it then has.
        guard session.isUsable else {
            return
        }
        Self.logger.info("Direct transport: path now \(kind?.rawValue ?? "unknown", privacy: .public)")
        emit(.pathChanged(kind))
    }

    // MARK: The network and the App's lifecycle

    private func startNetworkWatch() {
        network.start { [weak self] in
            self?.networkDidChange()
        }
    }

    /// A network callback alone is not proof of loss: a live path is
    /// reported as `verifying` and probed once the network is quiet.
    private func networkDidChange() {
        guard selection != nil, !isInBackground else {
            return
        }
        counts.pathUpdates += 1
        let acted = counts.pathUpdates
        let ignored = network.ignoredUpdates - ignoredUpdatesAtSelection
        Self.logger.info(
            "Direct transport: network path changed (\(acted, privacy: .public) so far, \(ignored, privacy: .public) updates ignored as no change)"
        )
        reconcileLease()
        if readAhead.isOwed {
            // A path that reads ahead is not verified again and taken up
            // where it was: the page would be told that it is gone, let its
            // writes go, and find it carrying again. It is closed, and the
            // rendezvous asked by the public name.
            endReadingAhead()
            return
        }
        debounceTimer?.cancel()
        if let session {
            guard !session.isExpired else {
                // Nothing is probed under an answer that has run out: the
                // rendezvous is asked again instead.
                debounceTimer = scheduler.schedule(after: timing.networkDebounceSeconds) { [weak self] in
                    self?.debounceTimer = nil
                    self?.startFetch()
                }
                return
            }
            cancelProbe()
            let wasUsable = session.suspend()
            raiseFloor()
            debounceTimer = scheduler.schedule(after: timing.networkDebounceSeconds) { [weak self] in
                self?.debounceTimer = nil
                self?.startProbe(.networkChange)
            }
            if wasUsable {
                counts.verifications += 1
                emit(.verifying)
            }
            return
        }
        // Nothing is usable yet. Whatever was under way belongs to the old
        // network: start over on the new one.
        aheadWait = false
        aheadWaitTimer?.cancel()
        aheadWaitTimer = nil
        fetchTimer?.cancel()
        fetchTimer = nil
        cancelFetch()
        cancelDial()
        endPublicWord()
        dialSource = .answer
        selectionKey = nil
        selectionKeyIsKept = false
        failures = 0
        pageRetries = 0
        // Another network: what is remembered may be reachable here.
        memoryTried = false
        debounceTimer = scheduler.schedule(after: timing.networkDebounceSeconds) { [weak self] in
            self?.debounceTimer = nil
            self?.startFetch()
        }
    }

    private func applicationDidEnterBackground() {
        guard !isInBackground else {
            return
        }
        isInBackground = true
        // The stay ends: a path that carries on a yes of this stay opens
        // the window of the next return; one that still read ahead, or
        // none, does not.
        // "On a yes of this stay" is the public name's own yes: a path that
        // carried on a rendezvous answer alone does not open the next window.
        readAhead.stayEnded(
            carrying: confirmedThisStay ? session.flatMap { $0.isUsable ? $0.offer.endpointID : nil } : nil
        )
        aheadWait = false
        aheadWaitTimer?.cancel()
        aheadWaitTimer = nil
        // Everything that needs no report stops first, the path included,
        // which is detached. Then the loss is reported, and after it only
        // that path is closed: whatever the report led to (a return to the
        // foreground, another selection) owns what it started.
        fetchTimer?.cancel()
        fetchTimer = nil
        cancelFetch()
        cancelDial()
        endPublicWord()
        settleMemoryFault(answered: nil)
        dialSource = .answer
        // Nothing is live any more: the return chooses its key anew, so a
        // stay that began with the iPhone locked takes the kept key then.
        selectionKey = nil
        selectionKeyIsKept = false
        network.stop()
        _ = endSessionReportingLoss(.lostToBackground)
    }

    private func applicationWillEnterForeground() {
        guard isInBackground else {
            return
        }
        isInBackground = false
        guard selection != nil else {
            return
        }
        failures = 0
        pageRetries = 0
        // A return: what is remembered is dialled again, once.
        memoryTried = false
        aheadWaited = false
        startNetworkWatch()
        startFetch()
    }
}

// MARK: - The App's seam

// What joins this transport to the local proxy's seam
// (`DirectTransport.swift`). The transport keeps its own value types; this
// is the whole mapping. `AvibeApp` supplies the real binding and rendezvous
// source; tests may still inject a stand-in transport.

extension DirectIrohSelection {
    /// The selection for a target the path controller issued. The
    /// controller issues a new `selection` number for every target, so two
    /// equal selections come from the same target.
    init(_ target: DirectTarget) {
        self.init(
            number: target.selection,
            instanceID: target.runtime.instance.id,
            host: target.authority.host,
            storeIdentifier: target.storeIdentifier,
            accountID: target.runtime.account.id
        )
    }
}

extension DirectIrohStreamTag {
    init(_ tag: DirectStreamTag) {
        self.init(
            selection: DirectIrohSelection(tag.target),
            rendezvousGeneration: tag.rendezvousGeneration,
            pathGeneration: tag.pathGeneration
        )
    }
}

extension DirectPathReport {
    init(_ report: DirectIrohReport) {
        switch report {
        case .answeredWithoutLink:
            self = .answeredWithoutLink
        case .usable(let generation):
            self = .usable(generation: generation)
        case .verifying:
            self = .verifying
        case .lost(let cause):
            self = .lost(cause)
        case .lostToBackground:
            self = .lostToBackground
        case .pathChanged(let kind):
            self = .pathChanged(kind)
        case .peerBeganAgain:
            self = .peerBeganAgain
        case .standing:
            self = .standing
        case .confirmed:
            self = .confirmed
        }
    }
}

extension DirectIrohByteStream: DirectByteStream {}

extension DirectIrohTransport: DirectTransporting {
    // `awaitsPublicWord` is declared with the memory above.

    /// How often this selection's path was checked again, and why, with the
    /// network path updates the monitor ignored meanwhile.
    var pathCounts: DirectPathCounts {
        var current = counts
        current.pathUpdatesIgnored = network.ignoredUpdates - ignoredUpdatesAtSelection
        return current
    }

    /// The path the usable session's connection runs on now, read from the
    /// binding, and the last attempts.
    var pathDiagnostics: DirectPathDiagnostics {
        let connection = session.flatMap { $0.isUsable ? $0.link.connection : nil }
        let current = connection?.selectedPath
        // Read apart from `current`: kept only while the two agree.
        let selected = connection?.selectedPathDetail.flatMap { $0.kind == current ? $0 : nil }
        return DirectPathDiagnostics(current: current, attempts: attempts, selected: selected)
    }

    /// The path the usable session's connection runs on now, read now, with
    /// its mark (`DirectMarkedPath`). The read is an observation like the
    /// one a report of the watch causes: it finds a change of the selected
    /// path that has not been reported yet, and the change stays counted if
    /// the path changes back. Nil from the moment the answer the path was
    /// admitted under has run out, by the clock.
    var markedPath: DirectMarkedPath? {
        // Without a watch nothing is told of a path that changed and
        // changed back between two reads. The watch ends only with its
        // connection, whose end ends the session.
        guard let session, session.isUsable, session.pathWatch != nil else {
            return nil
        }
        let connection = session.link.connection
        let observed = session.pathFence.observe { connection.selectedPathRead }
        // `isUsable` turns false at the answer's deadline only once the
        // timer for it has run on this actor. Streams opened before go on
        // carrying, so a request could be answered and counted in between.
        // The deadline is read from the clock here, at the observation
        // itself. Only read: ending the path stays the timer's work
        // (`reconcileLease`).
        guard session.authority.isWithinDeadline, let labels = observed.path?.labels else {
            return nil
        }
        return DirectMarkedPath(
            mark: DirectPathMark(connection: session.id, moves: observed.moves),
            path: labels
        )
    }

    func select(
        _ target: DirectTarget,
        report: @escaping @MainActor (DirectPathReport) -> Void
    ) {
        select(DirectIrohSelection(target)) { (irohReport: DirectIrohReport) in
            report(DirectPathReport(irohReport))
        }
    }

    func pathDidFail(for tag: DirectStreamTag) {
        pathDidFail(for: DirectIrohStreamTag(tag))
    }

    nonisolated func openStream(for tag: DirectStreamTag) async throws -> any DirectByteStream {
        let stream: DirectIrohByteStream = try await openStream(for: DirectIrohStreamTag(tag))
        return stream
    }
}

/// Where the transport's rendezvous request runs: the selected runtime's
/// primary WebView, as `AppModel.directRendezvousWebView(for:)` hands it
/// out, and nothing else.
///
/// The transport is made before the `AppModel`, which takes it at init, so
/// this link is bound once both exist. While it is unbound, and once the
/// model is gone, every request is `pageNotReady`: nothing is asked of the
/// network.
@MainActor
final class DirectRendezvousWebViewSource {
    weak var appModel: AppModel?
    /// The App's kept keys, when this build keeps them: a request made with
    /// one asks for a lasting admission.
    private let keptKeys: DirectHomeKeys?

    init(keptKeys: DirectHomeKeys? = nil) {
        self.keptKeys = keptKeys
    }

    func webView(for selection: DirectIrohSelection) -> WKWebView? {
        appModel?.directRendezvousWebView(for: selection)
    }

    /// Which of the listener's failures an answered request has carried.
    private var faultReport = DirectListenerFaultReport()

    /// The transport's `fetchRendezvous`. Each request also reports the
    /// failures of the App's own listener that no answered request has
    /// carried yet, so that the instance's log has them without anyone
    /// asking. A request that fails reports them again with the next.
    var fetch: DirectIrohRendezvousFetch {
        { [weak self] selection, clientEndpointID in
            guard
                let webView = self?.webView(for: selection),
                let origin = WebOrigin(scheme: "https", host: selection.host, port: nil)
            else {
                throw DirectRendezvousFetchError.pageNotReady
            }
            let faults = self?.faultReport.pending(
                from: self?.appModel?.directListenerFailures ?? []
            ) ?? []
            // And the App's slow store removals, the same way.
            let removals = SlowStoreRemovals.shared.pending
            // And the account of which leg carried the pages' connections:
            // the minutes that are over, until a request is answered.
            // Only this instance's, under this account's store.
            let scope = DirectPathUse.Scope(store: selection.storeIdentifier, host: selection.host)
            let use = DirectPathUse.shared.pending(for: scope)
            // And the hand-overs its page asked for, one record each.
            let handovers = DirectPathUse.shared.pendingHandovers(for: scope)
            // And the probation level of its link, minute by minute.
            let pathGuard = DirectPathUse.shared.pendingGuard(for: scope)
            // And this App's measured cold starts, the same way.
            let starts = ColdStartTimings.shared.pending
            // And why the public leg failed, and how often the App went
            // around its listener, by cause.
            let publicFaults = DirectPublicFaults.shared.pending
            let fallbacks = DirectRouteFallbacks.shared.pending
            // Completed foreground-return visits wait for the answer like
            // the rest: a request that fails or is broken off by the next
            // background reports them again with the next.
            let returns = DirectPathUse.shared.pendingReturns(for: scope)
            let turnCard = DirectPathUse.shared.takePendingTurnCards(for: scope)
            // And why dials ended without a link, by one fixed word each.
            let dialFaults = DirectDialFaults.shared.pending
            // And why requests like this one ended without an accepted answer.
            let requestFaults = DirectRequestFaults.shared.pending
            // And what the returns on a path from memory consisted of.
            let memoryReturns = DirectMemoryReturns.shared.pending
            // A lasting admission is asked for with the App's kept key only.
            let lasting = self?.keptKeys?.isKept(
                clientEndpointID,
                for: DirectHomeBinding(accountID: selection.accountID, instanceID: selection.instanceID)
            ) ?? false
            let answer = try await DirectRendezvousFetcher.fetch(
                in: webView,
                origin: origin,
                clientEndpointID: clientEndpointID,
                lasting: lasting,
                dialFaults: dialFaults.map(\.json),
                requestFaults: requestFaults.map(\.json),
                memoryReturns: memoryReturns.map(\.json),
                listenerFaults: faults,
                slowStoreRemovalsMs: removals.map(\.milliseconds),
                pathUse: use,
                startup: starts.map(\.json),
                handovers: handovers.json,
                publicFaults: publicFaults.map(\.json),
                routeFallbacks: fallbacks.map(\.json),
                pathGuard: pathGuard.json,
                returns: returns.map(\.json),
                turnCard: turnCard
            )
            self?.faultReport.answered(faults)
            SlowStoreRemovals.shared.answered(removals)
            ColdStartTimings.shared.answered(starts)
            DirectPublicFaults.shared.answered(publicFaults)
            DirectRouteFallbacks.shared.answered(fallbacks)
            DirectPathUse.shared.answered(use)
            DirectPathUse.shared.answered(handovers)
            DirectPathUse.shared.answered(pathGuard)
            DirectPathUse.shared.answered(returns: returns)
            DirectDialFaults.shared.answered(dialFaults)
            DirectRequestFaults.shared.answered(requestFaults)
            DirectMemoryReturns.shared.answered(memoryReturns)
            return answer
        }
    }
}
