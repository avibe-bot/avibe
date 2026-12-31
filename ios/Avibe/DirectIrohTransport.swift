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
struct DirectIrohRemembered: Equatable, Sendable {
    let offer: DirectRendezvousOffer
    /// The public name said yes for this endpoint within the last quarter of
    /// an hour: only then does a path to it carry anything before the public
    /// name has been heard again.
    let confirmedRecently: Bool
}

/// What is kept of a path from memory that carried without the public
/// name's yes (`DirectIrohMemory.carried`).
enum DirectIrohMark: Equatable, Sendable {
    /// The Keychain cannot be read now: not known.
    case unreadable
    case nothing
    case endpoint(DirectEndpointID)
}

struct DirectIrohMemory {
    /// The endpoint to dial again for this selection, or nil.
    var remembered: @MainActor (DirectIrohSelection) -> DirectIrohRemembered?
    /// An accepted answer said this key's admission is a lasting one.
    /// Returns whether the public name has still to confirm the endpoint.
    var remember: @MainActor (DirectIrohSelection, DirectRendezvousOffer) -> Bool
    /// Nothing is remembered for this selection any more.
    var forget: @MainActor (DirectIrohSelection) -> Void
    /// The public name said no to this endpoint ID: it is forgotten, if it
    /// is still the one remembered. Called for every such no, also one that
    /// arrives after the selection it was asked for has ended.
    var reject: @MainActor (DirectIrohSelection, DirectEndpointID) -> Void
    /// The endpoint a path from memory has carried to since the public name
    /// last said yes for it. Kept with the App's keys, so it is there after
    /// the path, the stay and the App's process have ended.
    var carried: @MainActor (DirectIrohSelection) -> DirectIrohMark
    /// A path from memory is about to carry to this endpoint without the
    /// public name's yes of this stay: marked, before its first stream.
    /// Returns whether the mark stands; where it does not (the Keychain is
    /// shut, or another endpoint's mark is still unsettled), the path waits.
    var carrying: @MainActor (DirectIrohSelection, DirectEndpointID) -> Bool
    /// The mark of this endpoint is taken away: the page was cleaned and
    /// loaded again, or an answer that came by the public origin named it.
    /// (The public name's yes takes it away by itself.)
    var unmark: @MainActor (DirectIrohSelection, DirectEndpointID) -> Void
    /// Asks the public name whether it still leads to this endpoint ID.
    var confirm: @Sendable (_ host: String, DirectEndpointID) async -> DirectHomeConfirmation
    /// The public name said yes.
    var confirmed: @MainActor (DirectIrohSelection, DirectEndpointID) -> Void
    /// A dial under a fresh answer sent packets to local addresses.
    var dialledLocally: @MainActor () -> Void
    /// A dial ended without a link.
    var fault: @MainActor (DirectDialFault, DirectDialSource) -> Void
    /// What a path brought into the page did not come from the instance, or
    /// cannot be told to have: the path is closed already, and everything in
    /// the page's store that can hold code is to be removed and the page
    /// loaded again, from where the public name leads. Returns whether
    /// that has begun (not while the selection's store is not the one in
    /// use); `cleaned` is called once the removal is done.
    var notHome: @MainActor (DirectIrohSelection, _ cleaned: @escaping @MainActor () -> Void) -> Bool = { _, cleaned in
        cleaned()
        return true
    }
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
///   from memory carries nothing before the public name has confirmed its
///   endpoint, unless the public name is silent.** Until then it is held:
///   connected, unreported, and no stream is opened on it. It carries at
///   once when the public name said yes for this very endpoint within the
///   last quarter of an hour; when an answer that came by the public
///   origin names it; when the public origin certainly cannot be reached;
///   and after three seconds without any answer, counted from when the
///   question went out. Something that answers there and says neither yes
///   nor no leaves the held path unused. A path that carries without the
///   public name's word is asked about every half minute.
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
    /// the public name has not said yes for its endpoint (`holdOrInstall`).
    private var held: (link: Link, lease: Lease)?
    /// The net under a question to the public name that never comes back:
    /// armed when the question about a dial from memory goes out.
    private var wordTimer: (any DirectIrohTimer)?
    /// What the public name has said, in this stay, of the endpoint that was
    /// dialled from memory; nil while it has not answered.
    private var publicWord: DirectHomeConfirmation?
    /// The live path was dialled from memory and carries although the
    /// public name has given no word for its endpoint: it is asked more
    /// often, and an answer of the rendezvous cannot vouch for it.
    private var pathLacksYes = false
    /// The public name has said yes, in this stay, for the endpoint that
    /// was dialled from memory.
    private var confirmedThisStay = false
    /// The live path was dialled from memory and the public name has not
    /// said yes for it since (it may carry on a yes of the last quarter of
    /// an hour, or on silence). Until that yes, an answer of the rendezvous
    /// may have travelled over this very path: it cannot vouch for the
    /// path, replace it, or end the questions about it.
    private var pathAwaitsYes = false
    /// The endpoint a path from memory has carried to since the public
    /// name's last yes for it (`DirectIrohMemory.carried`), in this stay or
    /// before it. While it stands the public name is asked about it also
    /// when no path is open, and its no, or an answer that is neither, has
    /// the page cleaned and loaded again.
    private var marked: DirectEndpointID?
    private var markIsRead = false
    /// Where the dial under way, or the live path, got its endpoint: from
    /// memory until an accepted answer has named the same endpoint.
    private var dialSource = DirectDialSource.answer
    /// Memory was tried for this selection on this stay and this network: a
    /// dial from memory that fails is not repeated before a fresh answer.
    private var memoryTried = false
    /// A dial from memory that failed, kept until the next answer says
    /// whether the instance's endpoint key has changed since.
    private var memoryFault: (fault: DirectDialFault, endpointID: DirectEndpointID)?
    /// When the dial from memory of this stay began, until the public name
    /// has answered for it (`awaitsPublicWord`).
    private var memoryBeganAt: TimeInterval?
    private var confirmStamp: Int?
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
        uptime: @escaping @Sendable () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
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
        // Cancelling those tasks closes the gate of every action they were
        // waiting on. An open is waited on by someone else: the path's
        // authority is what refuses it.
        session?.authority.revoke()
        session?.link.close()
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
        marked = nil
        markIsRead = false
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
        if !markIsRead, let memory {
            // Until it could be read: the Keychain may be shut when a stay
            // begins, and a mark that was not read is not "no mark".
            switch memory.carried(selection) {
            case .unreadable:
                break
            case .nothing:
                markIsRead = true
                marked = nil
            case .endpoint(let endpointID):
                markIsRead = true
                marked = endpointID
            }
        }
        if session == nil, let wait = probeHoldRemaining() {
            // The word for what a path carried is owed whatever is dialled.
            askAboutMark()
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
        askAboutMark()
        stamp += 1
        let token = stamp
        fetchStamp = token
        let fetch = fetchRendezvous
        let seconds = timing.fetchSeconds
        let askedAt = uptime()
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
            // Before the answer is read, and while this request still
            // counts as under way: a lease the clock has passed is marked
            // so, and an answer of the same generation then renews it
            // through a probe.
            self.reconcileLease()
            self.fetchStamp = nil
            self.fetchTask = nil
            self.fetchDidFinish(result, selection: selection, key: key, askedAt: askedAt)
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
        askedAt: TimeInterval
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
            fetchDidFail(error)
            return
        }
        pageRetries = 0
        switch answer {
        case .unavailable(let retryAfterSeconds):
            Self.logger.info("Direct transport: the instance offers no direct path")
            settleMemoryFault(answered: nil)
            memory?.forget(selection)
            // The newest accepted answer speaks for the instance: whatever
            // an earlier one started, a dial under way included, ends.
            cancelDial()
            guard endSessionReportingLoss(.lost(.notReady)) else {
                return
            }
            scheduleFetch(after: TimeInterval(retryAfterSeconds))
            emit(.answeredWithoutLink)
        case .ready(var offer):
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
            // What was dialled from memory and is not what this answer
            // names is over, its question to the public name with it,
            // before anything is asked about the endpoint this answer names.
            let dialledFromMemory = dialSource == .memory && (session != nil || dialStamp != nil || held != nil)
            if pathAwaitsYes, let session,
               session.offer.endpointID != offer.endpointID || session.offer.generation != offer.generation
               || session.offer.relay != offer.relay
            {
                // A path from memory carries without the public name's yes
                // of this stay, and this answer asks for another path
                // (another endpoint, generation or relay). The answer may
                // itself have travelled over that path, so it is not
                // believed: the path is closed, the page loaded again, and
                // the instance asked afresh, which can now only go by the
                // public origin.
                Self.logger.info("Direct transport: the answer does not name the endpoint that was dialled from memory")
                closePathAndAskAfresh(selection)
                return
            }
            if let stood = marked, !pathAwaitsYes {
                // This answer did not travel over a path that awaits the
                // public name's yes: it came by the public origin, or over
                // a path the public name has confirmed. It settles what a
                // path from memory carried before: from the instance, if it
                // names that endpoint; otherwise the page is cleaned and
                // loaded again.
                if offer.endpointID == stood {
                    marked = nil
                    memory?.unmark(selection, stood)
                } else {
                    cleanThePage(selection)
                }
            }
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
                }
            }
            if let waiting = held {
                if
                    offer.isLasting,
                    waiting.lease.offer.generation == offer.generation,
                    waiting.lease.offer.endpointID == offer.endpointID,
                    waiting.lease.offer.relay == offer.relay
                {
                    // While the path was held nothing of the page went over
                    // it, so this answer came by the public origin, from the
                    // instance itself, and names this endpoint: the path
                    // carries from now on, as the answer's own. The clocks
                    // of the memory are not moved by it: only the public
                    // name's own yes does that.
                    publicWord = .current
                    memoryBeganAt = nil
                    wordTimer?.cancel()
                    wordTimer = nil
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
                // Another endpoint, or no lasting admission: the held path is closed unused.
                dropHeld()
                dropLease()
                dialSource = .answer
                memoryBeganAt = nil
                wordTimer?.cancel()
                wordTimer = nil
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
                if offer.isLasting || pathAwaitsYes {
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
                memoryBeganAt = nil
                wordTimer?.cancel()
                wordTimer = nil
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
            selectionKeyIsKept, probeHoldRemaining() == nil,
            // Not before it is known what a path carried earlier.
            markIsRead
        else {
            return
        }
        memoryTried = true
        guard let known = memory.remembered(selection), known.offer.endpointID != key.endpointID else {
            return
        }
        guard marked == nil || marked == known.offer.endpointID else {
            // A path to another endpoint carried without a yes and that is
            // still unsettled: the public name is asked about that one
            // first (`askAboutMark`), and nothing is dialled from memory.
            Self.logger.info("Direct transport: an earlier path is unsettled; nothing is dialled from memory")
            return
        }
        let offer = known.offer
        Self.logger.info("Direct transport: dialling the remembered endpoint")
        dialSource = .memory
        memoryBeganAt = uptime()
        // A yes of the last quarter of an hour lets the path carry at once;
        // it is not the yes of this stay.
        publicWord = known.confirmedRecently ? .current : nil
        confirmedThisStay = false
        startDial(under: Lease(offer: offer, deadline: .infinity), key: key, host: selection.host)
        askPublicName(offer.endpointID)
    }

    /// A dial connected and its probe passed. A path from memory is held,
    /// unreported and unused, until the public name has said yes for its
    /// endpoint; it carries at once after a yes of this stay or of the last
    /// quarter of an hour, and once the public name has given no word.
    private func holdOrInstall(_ link: Link, under accepted: Lease, source: DirectDialSource) {
        guard source == .memory else {
            install(link, under: accepted, source: source)
            return
        }
        switch publicWord {
        case .current?, .unreachable?, .silence?:
            carryFromMemory(link, under: accepted)
            return
        case .alive?, .another?:
            // The public origin answered and did not say yes: this path is
            // not used, and nothing more is asked about it.
            link.close()
            dropLease()
            endPublicWord()
            dialSource = .answer
            ensureAsking()
            return
        case nil:
            break
        }
        // The question's own three seconds, and the net under them
        // (`questionWentOut`), end the wait.
        Self.logger.info("Direct transport: the remembered path waits for the public name")
        lease = accepted
        held = (link, accepted)
    }

    /// The question about the endpoint that was dialled from memory is
    /// about to be sent. Its three seconds count from here, not from the
    /// dial or from when the App came to the front: the question gives up
    /// by itself, and this is the net under an answer that never comes back.
    private func questionWentOut(_ token: Int) {
        guard confirmStamp == token, memoryBeganAt != nil, publicWord == nil else {
            return
        }
        memoryBeganAt = uptime()
        wordTimer?.cancel()
        wordTimer = scheduler.schedule(after: DirectHomeConfirmer.seconds + 0.5) { [weak self] in
            guard let self else {
                return
            }
            self.wordTimer = nil
            if self.publicWord == nil {
                self.publicWord = .silence
            }
            self.releaseHeld()
        }
    }

    /// The held path carries from now on.
    private func releaseHeld() {
        guard let waiting = held else {
            return
        }
        held = nil
        carryFromMemory(waiting.link, under: waiting.lease)
    }

    /// A path from memory begins to carry. Without the public name's yes of
    /// this stay that is marked first, where it outlives the path, the stay
    /// and the App's process: whoever answers on the path could end it
    /// before the public name's word comes, and what the path brought into
    /// the page would stay. Where the mark cannot be written, the path waits
    /// for the yes.
    private func carryFromMemory(_ link: Link, under accepted: Lease) {
        if !confirmedThisStay {
            guard let selection, memory?.carrying(selection, accepted.offer.endpointID) == true else {
                Self.logger.info("Direct transport: the remembered path cannot be marked and waits for the public name")
                lease = accepted
                held = (link, accepted)
                return
            }
            marked = accepted.offer.endpointID
        }
        install(link, under: accepted, source: .memory)
    }

    /// Asks the public name about the marked endpoint when nothing else is
    /// asking: the word is owed also when no path is open.
    private func askAboutMark() {
        if let marked, confirmStamp == nil, confirmTimer == nil {
            askPublicName(marked)
        }
    }

    /// What a path brought into the page is not the instance's, or cannot
    /// be told to be: cleaned and loaded again, once. The mark of that
    /// endpoint, and only of that one, goes when the removal is done.
    private func cleanThePage(_ selection: DirectIrohSelection) {
        guard let memory else {
            return
        }
        let stood = marked
        let began = memory.notHome(selection) {
            if let stood {
                memory.unmark(selection, stood)
            }
        }
        if began {
            // Where it could not begin, the mark stands and is asked about again.
            marked = nil
        }
    }

    /// The held path is closed without ever having carried anything.
    private func dropHeld() {
        guard let waiting = held else {
            return
        }
        held = nil
        waiting.link.close()
    }

    /// A path that was dialled from memory turned out not to be the
    /// instance's, or carried without the public name's word and still has
    /// none although the public origin answers: it is closed, held or
    /// carrying, and the rendezvous is asked afresh. A request under way may have travelled over that path,
    /// so its answer is not waited for. If the path carried anything, the
    /// page, which may have been loaded over it, is loaded again, after the
    /// path is closed, so that the load can only go by the public name.
    private func closePathAndAskAfresh(_ selection: DirectIrohSelection) {
        let carried = session != nil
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
        if carried || marked != nil {
            cleanThePage(selection)
        }
        startFetch()
    }

    /// Whether what this App sends by itself should wait a moment rather
    /// than go by the public origin: a path that was dialled from memory is
    /// connected or on its way and carries nothing yet, because the public
    /// name has not said whether it still leads there. Three seconds and a
    /// half at most from when it was asked.
    var awaitsPublicWord: Bool {
        guard let began = memoryBeganAt, publicWord == nil, held != nil || (dialStamp != nil && dialSource == .memory) else {
            return false
        }
        return uptime() - began < DirectHomeConfirmer.seconds + 0.5
    }

    /// Asks the public name whether it still leads to `endpointID`, and
    /// again every five minutes while a path to it stays open in front.
    private func askPublicName(_ endpointID: DirectEndpointID) {
        guard let memory, let selection, !isInBackground else {
            return
        }
        confirmTimer?.cancel()
        confirmTimer = nil
        wordTimer?.cancel()
        wordTimer = nil
        confirmTask?.cancel()
        stamp += 1
        let token = stamp
        confirmStamp = token
        let confirm = memory.confirm
        let reject = memory.reject
        let host = selection.host
        confirmTask = Task { @MainActor [weak self] in
            self?.questionWentOut(token)
            let word = await confirm(host, endpointID)
            if word == .another {
                // Before anything else, and whatever has happened to this
                // selection meanwhile (another instance, the background, a
                // change of network): the public name's no is never lost.
                reject(selection, endpointID)
            }
            guard let self, self.confirmStamp == token, self.selection == selection else {
                return
            }
            self.wordTimer?.cancel()
            self.wordTimer = nil
            // Still the question under way while its answer is taken: a
            // path that begins to carry in there asks no second one beside it.
            self.publicNameDidAnswer(word, for: endpointID, selection: selection)
            if self.confirmStamp == token {
                self.confirmStamp = nil
                self.confirmTask = nil
            }
        }
    }

    private func publicNameDidAnswer(
        _ word: DirectHomeConfirmation,
        for endpointID: DirectEndpointID,
        selection: DirectIrohSelection
    ) {
        let aboutThePath = lease?.offer.endpointID == endpointID
        switch word {
        case .current:
            memory?.confirmed(selection, endpointID)
            if aboutThePath {
                publicWord = .current
                confirmedThisStay = true
                pathLacksYes = false
                pathAwaitsYes = false
                memoryBeganAt = nil
            }
            if marked == endpointID {
                // The yes stands for what a path to it has carried, too.
                marked = nil
            }
            if aboutThePath {
                releaseHeld()
            }
        case .another:
            // The public name leads to another endpoint: what was remembered
            // is forgotten (the question's own task has done that already),
            // and a path to it is closed before anything is sent on it, or
            // anything more. The rendezvous is asked afresh: a request under
            // way may have travelled over the path that is being closed, and
            // its answer is not to be believed.
            Self.logger.info("Direct transport: the public name no longer leads to the remembered endpoint")
            guard aboutThePath, session != nil || dialStamp != nil || held != nil else {
                // No path is open. If one carried to this endpoint before,
                // in this stay or an earlier one, and had no yes since, the
                // page is cleaned and loaded again now.
                if marked == endpointID {
                    cleanThePage(selection)
                }
                return
            }
            if dialStamp != nil || held != nil, dialSource == .memory {
                memory?.fault(.keyChanged, .memory)
                memoryFault = nil
            }
            closePathAndAskAfresh(selection)
            return
        case .unreachable, .silence:
            // No word moves nothing and forgets nothing. A path that was
            // held for the public name's word carries now: the public origin
            // cannot be reached, which is the case the memory is for.
            if aboutThePath, publicWord == nil {
                publicWord = word
                releaseHeld()
            }
        case .alive:
            // The public origin answered, and neither yes nor no (the
            // instance publishes nothing just now, it is busy, or something
            // else stands there). Nothing is moved or forgotten, and a path
            // that was waiting for a yes is not used: the public origin is
            // there to carry.
            if marked == endpointID {
                // A path has carried to this endpoint without the public
                // name's yes, and the public origin now answers and still
                // does not say yes: as after a no, a path to it is closed
                // and the page cleaned and loaded again. Nothing is
                // forgotten.
                Self.logger.info("Direct transport: the public name answers and does not confirm what carried without its word")
                if aboutThePath, session != nil || dialStamp != nil || held != nil {
                    closePathAndAskAfresh(selection)
                } else {
                    cleanThePage(selection)
                }
                return
            }
            if aboutThePath, !confirmedThisStay, session == nil {
                // Also over a yes of the last quarter of an hour: the word
                // of this stay counts, and it is not a yes. A dial from
                // memory that is still under way is closed unused when it
                // connects (`holdOrInstall`).
                publicWord = .alive
                if held != nil {
                    dropHeld()
                    dropLease()
                    dialSource = .answer
                    memoryBeganAt = nil
                    ensureAsking()
                }
            }
        }
        // While a path to this endpoint stays open, the public name is asked
        // again; not when what this answer led to ended the question itself.
        // The same while a mark stands for it, path or no path.
        let pathIsOpen = aboutThePath && (session != nil || dialStamp != nil || held != nil)
        guard confirmStamp != nil, pathIsOpen || marked == endpointID else {
            return
        }
        // Sooner while a path carries, or is about to, without the public
        // name's yes, and while a mark waits for its word.
        let withoutWord = pathLacksYes || marked != nil || held != nil
            || (dialStamp != nil && dialSource == .memory && publicWord != .current)
        let again = withoutWord ? timing.confirmWithoutWordSeconds : timing.confirmEverySeconds
        confirmTimer = scheduler.schedule(after: again) { [weak self] in
            guard let self else {
                return
            }
            self.confirmTimer = nil
            // The lease in force says whether the path has a deadline of its
            // own: the session keeps the answer it was made under.
            if self.session != nil, let live = self.lease?.offer, live.isLasting || self.pathAwaitsYes {
                self.askPublicName(live.endpointID)
            } else if let waiting = self.held {
                // A path that could not be marked still waits for its yes.
                self.askPublicName(waiting.lease.offer.endpointID)
            } else if let marked = self.marked {
                self.askPublicName(marked)
            }
        }
    }

    /// Makes sure the public name is being asked about a path that stays
    /// open without a deadline of its own.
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
        wordTimer?.cancel()
        wordTimer = nil
        memoryBeganAt = nil
        publicWord = nil
        confirmedThisStay = false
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

    private func fetchDidFail(_ error: Error) {
        if let rejection = error as? DirectRendezvousRejection {
            Self.logger.info(
                "Direct transport: rendezvous answer not accepted: \(String(describing: rejection), privacy: .public)"
            )
        }
        if case .refused(let status)? = error as? DirectRendezvousFetchError, status == 401, let selection {
            // The instance asks for a sign-in: what was remembered belonged
            // to the one that is over, and so did a path dialled from it or
            // kept by it. An ordinary path runs out with its answer.
            memory?.forget(selection)
            if lease?.deadline.isFinite == false {
                endPublicWord()
                cancelDial()
                guard endSessionReportingLoss(.lost(.revocation)) else {
                    return
                }
                dropLease()
            }
        }
        if session != nil || dialStamp != nil {
            // A refresh failed while an accepted answer is in force, for a
            // path or for a dial under way. It extends nothing and ends
            // nothing: the lease runs as it was going to, and the
            // rendezvous is asked again soon.
            scheduleFetch(after: timing.refreshRetrySeconds)
            return
        }
        if
            let fetchError = error as? DirectRendezvousFetchError,
            fetchError == .pageNotReady,
            pageRetries < timing.pageRetryLimit
        {
            pageRetries += 1
            scheduleFetch(after: timing.pageRetrySeconds)
            return
        }
        scheduleRetry()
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
        fetchTask?.cancel()
        fetchTask = nil
        fetchStamp = nil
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
                    within: timing.probeSeconds,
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
                memoryBeganAt = nil
                wordTimer?.cancel()
                wordTimer = nil
                dialSource = .answer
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
        let offer = accepted.offer
        lease = accepted
        pathLacksYes = source == .memory && publicWord != .current
        pathAwaitsYes = source == .memory && !confirmedThisStay
        stamp += 1
        let session = Session(
            id: stamp,
            offer: offer,
            link: link,
            authority: DirectIrohAuthority(deadline: accepted.deadline, clock: uptime)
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
        guard endSessionReportingLoss(.lost(cause)) else {
            return
        }
        // The path is gone: its question to the public name goes with it
        // (a no still on its way is not lost: `askPublicName`). If it
        // carried without a yes, the word is still owed, and asked for.
        endPublicWord()
        dialSource = .answer
        askAboutMark()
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
        let seconds = timing.probeSeconds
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
        dropLease()
        self.session = nil
        pathLacksYes = false
        pathAwaitsYes = false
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
        fetchTimer?.cancel()
        fetchTimer = nil
        cancelFetch()
        cancelDial()
        endPublicWord()
        dialSource = .answer
        selectionKey = nil
        selectionKeyIsKept = false
        markIsRead = false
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
        // stay that began with the iPhone locked takes the kept key then,
        // and reads the mark again.
        selectionKey = nil
        selectionKeyIsKept = false
        markIsRead = false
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
            // Completed foreground-return visits are best effort and attempted
            // at most once: atomically claimed before suspension so an
            // overlapping replacement fetch cannot duplicate them and a failed
            // or cancelled fetch never reattaches them.
            let returns = DirectPathUse.shared.takePendingReturns(for: scope)
            let turnCard = DirectPathUse.shared.takePendingTurnCards(for: scope)
            // And why dials ended without a link, by one fixed word each.
            let dialFaults = DirectDialFaults.shared.pending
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
                listenerFaults: faults,
                slowStoreRemovalsMs: removals.map(\.milliseconds),
                pathUse: use,
                startup: starts.map(\.json),
                handovers: handovers.json,
                publicFaults: publicFaults.map(\.json),
                routeFallbacks: fallbacks.map(\.json),
                pathGuard: pathGuard.json,
                returns: returns,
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
            DirectDialFaults.shared.answered(dialFaults)
            return answer
        }
    }
}
