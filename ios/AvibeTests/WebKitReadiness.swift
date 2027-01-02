import WebKit
import XCTest
@testable import Avibe

/// What these tests wait for when they wait on WebKit or on the App's launch,
/// rather than on their own logic.
///
/// A WebView draws nothing, runs no script and finishes no navigation until
/// WebKit has launched a web content process for it. On the CI simulator
/// (`macos-26`, Xcode 26.6) that launch usually takes about a second, but over
/// 5 s in 22 of 35 suite runs measured for #3418, up to 41 s, and once 66 s.
/// A wait that also covers that launch is keyed on the document being loaded
/// and bounded by `webContentLaunch`; whatever the test checks after it keeps
/// its own short budget, so a page that loads but never reaches the state a
/// test expects still fails within seconds.
enum WebKitReadiness {
    /// Twice the slowest web content launch measured on CI (66 s).
    static let webContentLaunch: Duration = .seconds(120)

    /// The longest one account operation of `MobileAuthTransport` with its
    /// standard deadlines can take before it ends either way: the control
    /// plane page loads within the readiness deadline, then the request runs
    /// within the request deadline. A few seconds more cover the work around
    /// it (the App's launch is one such operation). A test that waits less
    /// gives up before the App itself would.
    static let standardTransportOperation: Duration = .milliseconds(
        MobileAuthTransportDeadlines.standard.readinessMilliseconds
            + MobileAuthTransportDeadlines.standard.requestMilliseconds
    ) + .seconds(5)

    /// `standardTransportOperation` for `XCTestCase.fulfillment(of:timeout:)`:
    /// the budget for a request that has to reach the control plane through
    /// an account transport the App launches for it.
    static var standardTransportOperationSeconds: TimeInterval {
        let components = standardTransportOperation.components
        return TimeInterval(components.seconds)
            + TimeInterval(components.attoseconds) / 1e18
    }

    /// The account transport's deadlines for an App whose tests are not
    /// about the control-plane page's readiness: that page may take as long
    /// as a web content launch on CI, so a slow launch is not mistaken for
    /// the App's own readiness timeout. Requests keep the App's deadlines.
    static let afterWebContentLaunch = MobileAuthTransportDeadlines(
        readinessMilliseconds: Int(webContentLaunch.components.seconds) * 1_000,
        requestMilliseconds: MobileAuthTransportDeadlines.standard.requestMilliseconds,
        logoutMilliseconds: MobileAuthTransportDeadlines.standard.logoutMilliseconds
    )

    /// `standardTransportOperation` for an App whose account transports have
    /// `afterWebContentLaunch`: what one account operation, the App's launch
    /// among them, may take before it ends either way.
    static let launchedTransportOperation: Duration = .milliseconds(
        afterWebContentLaunch.readinessMilliseconds
            + afterWebContentLaunch.requestMilliseconds
    ) + .seconds(5)

    /// The App's own clock, with account transports whose control-plane page
    /// may take a web content launch's time on the CI simulator
    /// (`afterWebContentLaunch`): the timing an App fixture passes so that a
    /// slow launch is not the App's readiness timeout. A fixture that passes
    /// it bounds its waits on that App with `launchedTransportOperation`.
    /// It rides on the App's existing timing injection (#3973).
    @MainActor
    final class LaunchTolerantTiming: RuntimeOpenTiming {
        private let clock = ContinuousRuntimeOpenTiming()

        init() {
            MainThreadWatchdog.start()
        }

        var now: Duration { clock.now }

        var accountTransportDeadlines: MobileAuthTransportDeadlines {
            WebKitReadiness.afterWebContentLaunch
        }

        func schedule(
            after delay: Duration,
            _ action: @escaping @MainActor () -> Void
        ) -> any RuntimeOpenTimer {
            clock.schedule(after: delay, action)
        }
    }

    /// `launchedTransportOperation` for `XCTestCase.fulfillment(of:timeout:)`.
    static var launchedTransportOperationSeconds: TimeInterval {
        let components = launchedTransportOperation.components
        return TimeInterval(components.seconds)
            + TimeInterval(components.attoseconds) / 1e18
    }

    /// `webContentLaunch` for `XCTestCase.fulfillment(of:timeout:)`.
    static var webContentLaunchSeconds: TimeInterval {
        TimeInterval(webContentLaunch.components.seconds)
    }

    /// Waits until `webView` shows a loaded document of its own: a web content
    /// process is running, and its document is complete and not the initial
    /// `about:blank`. Script evaluated before then waits for the process, so
    /// each check returns once there is one.
    ///
    /// One wall-clock bound covers the whole wait, the
    /// evaluations and the pauses between them, and when it fires the wait
    /// fails at once. WebKit has left one evaluation unanswered for over
    /// 270 s on CI (47089214093), and the `Task.sleep` bound this replaced
    /// fired 392 s late (47116950334). `budget` is `webContentLaunch` for
    /// every caller but one, which says why it waits longer.
    @MainActor
    static func waitForDocument(
        in webView: WKWebView,
        budget: Duration = webContentLaunch,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async throws {
        MainThreadWatchdog.start()
        do {
            let _: Bool = try await withFirstAnswer(
                budget: budget,
                onTimeout: WebKitSilent(message: "WebKit did not load the document within \(budget)."),
                page: webView, file: file, line: line
            ) { [weak webView] first in
                // This page belongs to the App; do not replace its navigation delegate.
                // Settle on WebKit's callback turn, not when a suspended Task next runs.
                @MainActor func checkDocument() {
                    guard first.continuation != nil, let webView else { return }
                    webView.evaluateJavaScript(
                        """
                        document.readyState === "complete"
                          && location.href !== "about:blank"
                        """
                    ) { value, _ in
                        guard first.continuation != nil else { return }
                        if value as? Bool == true {
                            first.settle(true)
                        } else {
                            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(50)) {
                                checkDocument()
                            }
                        }
                    }
                }
                checkDocument()
            }
        } catch {
            throw WebKitReadinessError.documentNotLoaded
        }
    }
    /// A picker route is also the App's bootstrap error fallback. Require
    /// the account and instance snapshot before exercising a signed-in flow.
    /// This observes one bootstrap; it never retries or extends its deadlines.
    ///
    /// When the bootstrap settled on another state, the error carries what
    /// it left (`FixtureReadinessError.bootstrap`). A caller may build its
    /// App once more for exactly one such state, a bootstrap that stalled
    /// after its web content launch (`FixtureBootstrap.stalledAfterWebContentLaunch`),
    /// and for no other: `DirectPathAppTests.makeApp` does. `requestsSince`
    /// is the log's count when this App was made, for a log that an earlier
    /// App wrote to: what the bootstrap left is then this App's requests
    /// only.
    @MainActor
    static func waitForSignedInFixture(
        _ app: AppModel,
        accountID: String,
        instanceIDs: Set<String>,
        requests: FixtureRequestLog,
        requestsSince: Int = 0,
        budget: Duration = standardTransportOperation,
        recordsFailure: Bool = true,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async throws {
        // `recordsFailure: false` is for the one test that expects this to
        // throw and reads the error itself.
        func thrown(_ what: String, _ error: FixtureReadinessError) -> Error {
            recordsFailure ? recordThrown(what, error, file: file, line: line) : error
        }
        MainThreadWatchdog.start()
        let clock = ContinuousClock()
        let started = clock.now
        let began = requests.elapsed
        let deadline = started.advanced(by: budget)
        while case .loading = app.route {
            guard clock.now < deadline else {
                throw thrown(
                    "The signed-in fixture did not settle",
                    FixtureReadinessError(description: fixtureEvidence(
                        app, stage: "bootstrap did not settle", started: started,
                        requests: requests
                    ))
                )
            }
            try await Task.sleep(for: .milliseconds(50))
        }
        let settled = started.duration(to: clock.now)
        let evidence = fixtureEvidence(
            app, stage: "bootstrap settled", started: started, requests: requests
        )
        print("[iOS fixture] \(evidence)")
        guard case .onboarding(.instances) = app.route,
              app.mobileSessionCoordinator.currentAccount?.id == accountID,
              Set(app.mobileSessionCoordinator.currentInstances.map(\.id)) == instanceIDs
        else {
            throw thrown(
                "The signed-in fixture settled on another state",
                FixtureReadinessError(
                    description:
                        "\(evidence); expected account=\(accountID), instances=\(instanceIDs.sorted())",
                    bootstrap: FixtureBootstrap(
                        elapsed: settled,
                        signedIn: app.mobileSessionCoordinator.currentAccount != nil,
                        began: began,
                        served: requests.served(since: requestsSince)
                    )
                )
            )
        }
    }

    @MainActor
    private static func fixtureEvidence(
        _ app: AppModel,
        stage: String,
        started: ContinuousClock.Instant,
        requests: FixtureRequestLog
    ) -> String {
        let account = app.mobileSessionCoordinator.currentAccount?.id ?? "nil"
        let instances = app.mobileSessionCoordinator.currentInstances.map(\.id).sorted()
        return "stage=\(stage), elapsed=\(started.duration(to: .now)), "
            + "route=\(app.route), account=\(account), instances=\(instances); "
            + requests.summary()
    }

    // One answer of WebKit, within a web content launch's time, and the page
    // load that brings up a store before it is asked anything. Shared by the
    // tests that ask a `WKWebsiteDataStore`'s cookie store directly: such a
    // store, fresh and with no WebView loaded in it, has gone minutes without
    // answering on the CI simulator (runs 46658921567, 47012910016,
    // 47028535877; #4799). Inside the enum, not an extension of it: the PR
    // test router treats an extension in a shared helper as a possible suite.

    /// What a test is waiting for when WebKit's cookie store has not
    /// answered it within a web content launch's time.
    struct CookieStoreSilent: Error, CustomStringConvertible {
        let asked: String
        var description: String {
            "WebKit's cookie store did not answer \(asked) within \(WebKitReadiness.webContentLaunch)"
        }
    }

    /// What a test is waiting for when WebKit has not finished an operation
    /// within a web content launch's time.
    struct WebKitSilent: Error, CustomStringConvertible {
        let message: String
        var description: String { message }
    }

    /// A one-shot bound on the main queue and the wall clock: a Dispatch
    /// timer, not Swift concurrency. The `Task.sleep` bounds it replaced
    /// wake through Swift's executors; on CI one recorded its 120 s failure
    /// 512 s into the test (47116950334) and another had not fired 492.9 s
    /// in (47145567707). `expire` runs once on the main actor, unless
    /// `cancel` came first.
    @MainActor
    final class WallClockBound {
        private var source: DispatchSourceTimer?

        init(after budget: Duration, _ expire: @escaping @MainActor () -> Void) {
            let source = DispatchSource.makeTimerSource(queue: .main)
            source.schedule(wallDeadline: .now() + WebKitReadiness.seconds(budget))
            // The handler keeps this bound until it fires or is cancelled.
            source.setEventHandler { [self] in
                MainActor.assumeIsolated {
                    guard self.source != nil else {
                        return
                    }
                    self.cancel()
                    expire()
                }
            }
            self.source = source
            source.resume()
        }

        /// Idempotent.
        func cancel() {
            source?.cancel()
            source = nil
        }
    }

    static func seconds(_ duration: Duration) -> Double {
        let components = duration.components
        return Double(components.seconds) + Double(components.attoseconds) / 1e18
    }

    @MainActor
    private final class FirstAnswer<Value: Sendable> {
        var continuation: CheckedContinuation<Value?, Never>?
        var bound: WallClockBound?

        func settle(_ value: Value?) {
            bound?.cancel()
            bound = nil
            continuation?.resume(returning: value)
            continuation = nil
        }
    }

    /// One answer to `ask` within `budget` of wall-clock time
    /// (`WallClockBound`). When the bound fires, the test records `error`
    /// at once, with what each clock last did (`ClockBeats`) and WebKit's
    /// view of `page`, and this throws `error`.
    @MainActor
    static func withinLaunch<Value: Sendable>(
        budget: Duration = webContentLaunch,
        onTimeout error: Error,
        page: WKWebView? = nil,
        file: StaticString = #filePath,
        line: UInt = #line,
        _ ask: (@escaping @MainActor @Sendable (Value) -> Void) -> Void
    ) async throws -> Value {
        try await withFirstAnswer(budget: budget, onTimeout: error, page: page, file: file, line: line) { first in
            ask { first.settle($0) }
        }
    }

    @MainActor
    private static func withFirstAnswer<Value: Sendable>(
        budget: Duration, onTimeout error: Error, page: WKWebView?, file: StaticString, line: UInt,
        _ ask: (FirstAnswer<Value>) -> Void
    ) async throws -> Value {
        ClockBeats.start()
        let started = ContinuousClock.now
        let first = FirstAnswer<Value>()
        let value: Value? = await withCheckedContinuation { continuation in
            first.continuation = continuation
            first.bound = WallClockBound(after: budget) { [weak page] in
                XCTFail(
                    "\(error) [\(ClockBeats.summary(since: started, page: page))]",
                    file: file,
                    line: line
                )
                first.settle(nil)
            }
            ask(first)
        }
        guard let value else {
            throw error
        }
        return value
    }

    /// One answer of a WebKit cookie store, or `CookieStoreSilent` naming
    /// what was asked: a store that stops answering ends the test with its
    /// name instead of holding it to the execution allowance.
    @MainActor
    static func answer<Value: Sendable>(
        _ asked: String,
        file: StaticString = #filePath,
        line: UInt = #line,
        _ ask: (@escaping @MainActor @Sendable (Value) -> Void) -> Void
    ) async throws -> Value {
        try await withinLaunch(
            onTimeout: CookieStoreSilent(asked: asked),
            file: file,
            line: line,
            ask
        )
    }

    /// Loads a trivial page in a `WKWebsiteDataStore` so WebKit brings up the
    /// store's networking session before any cookie IPC, matching production
    /// order (`InstanceSessionCopy`: the client copies after its document has
    /// loaded, and the account store already has a live page). The page is
    /// HTML given with a base URL: nothing is fetched. The caller holds the
    /// returned WebView for as long as it asks the store anything.
    @MainActor
    final class StoreActivation: NSObject, WKNavigationDelegate {
        private var finish: (@MainActor @Sendable (Result<Void, Error>) -> Void)?

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation?) {
            finish?(.success(()))
            finish = nil
        }

        func webView(_ webView: WKWebView, didFail navigation: WKNavigation?, withError error: Error) {
            finish?(.failure(error))
            finish = nil
        }

        func webView(
            _ webView: WKWebView,
            didFailProvisionalNavigation navigation: WKNavigation?,
            withError error: Error
        ) {
            finish?(.failure(error))
            finish = nil
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            finish?(.failure(WebKitSilent(message: "WebKit's web content process terminated during store activation")))
            finish = nil
        }

        static func activate(
            _ store: WKWebsiteDataStore,
            named label: String,
            baseURL: URL
        ) async throws -> WKWebView {
            let configuration = WKWebViewConfiguration()
            configuration.websiteDataStore = store
            let webView = WKWebView(frame: .zero, configuration: configuration)
            let delegate = StoreActivation()
            webView.navigationDelegate = delegate
            defer {
                webView.navigationDelegate = nil
                _ = delegate
            }
            let result: Result<Void, Error> = try await WebKitReadiness.withinLaunch(
                onTimeout: WebKitSilent(
                    message: "WebKit did not load the activation page for the \(label) store within \(WebKitReadiness.webContentLaunch)"
                ),
                page: webView
            ) { done in
                delegate.finish = done
                webView.loadHTMLString("<!doctype html><title>ready</title>", baseURL: baseURL)
            }
            try result.get()
            return webView
        }
    }

    /// What a test is waiting for when WebKit has not finished loading its
    /// fixture page within a web content launch's time.
    struct PageLoadSilent: Error, CustomStringConvertible {
        var description: String {
            "WebKit did not finish loading the test page within \(WebKitReadiness.webContentLaunch)"
        }
    }

    /// The one bound on a fixture page load: after `webContentLaunch` of
    /// wall-clock time (`WallClockBound`), the test records `PageLoadSilent`
    /// with what each clock last did and WebKit's view of `page`, and
    /// `expire` runs once with it, unless the returned bound was cancelled
    /// first. A loader cancels it on the matching callback before resuming the
    /// continuation, not when the waiting task next runs. `expire` resumes the
    /// loader's continuation through the loader's own once-only path.
    @MainActor
    static func pageLoadDeadline(
        page: WKWebView? = nil,
        file: StaticString = #filePath,
        line: UInt = #line,
        _ expire: @escaping @MainActor (Error) -> Void
    ) -> WallClockBound {
        ClockBeats.start()
        let started = ContinuousClock.now
        return WallClockBound(after: webContentLaunch) { [weak page] in
            let error = PageLoadSilent()
            XCTFail(
                "\(error) [\(ClockBeats.summary(since: started, page: page))]",
                file: file,
                line: line
            )
            expire(error)
        }
    }
}

@MainActor
/// Loads a fixture document and waits for that load. It answers only for the
/// navigation it started: a WebView the App is still loading reports the
/// App's own navigation too (cancelled by this load), which is not this
/// load's result. A cancellation of this load's own navigation still fails.
final class FixtureDocumentLoadProbe: NSObject, WKNavigationDelegate {
    private enum LoadError: Error { case navigationNotCreated }

    private var continuation: CheckedContinuation<Void, Error>?
    private var navigation: WKNavigation?
    private var deadline: WebKitReadiness.WallClockBound?

    func loadHTML(
        _ html: String,
        baseURL: URL,
        in webView: WKWebView,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async throws {
        do {
            try await withCheckedThrowingContinuation { continuation in
                self.continuation = continuation
                deadline = WebKitReadiness.pageLoadDeadline(page: webView) { [weak self] in
                    self?.finish(with: .failure($0))
                }
                navigation = webView.loadHTMLString(html, baseURL: baseURL)
                if navigation == nil {
                    finish(with: .failure(LoadError.navigationNotCreated))
                }
            }
        } catch {
            throw recordThrown(
                "The fixture document did not load", error, file: file, line: line
            )
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation?) {
        finish(navigation, with: .success(()))
    }

    func webView(
        _ webView: WKWebView,
        didFail navigation: WKNavigation?,
        withError error: Error
    ) {
        finish(navigation, with: .failure(error))
    }

    func webView(
        _ webView: WKWebView,
        didFailProvisionalNavigation navigation: WKNavigation?,
        withError error: Error
    ) {
        finish(navigation, with: .failure(error))
    }

    private func finish(_ navigation: WKNavigation?, with result: Result<Void, Error>) {
        guard let navigation, navigation === self.navigation else { return }
        finish(with: result)
    }

    private func finish(with result: Result<Void, Error>) {
        guard let pending = continuation else { return }
        // Settle on the delegate's turn, not when the resumed task next runs.
        deadline?.cancel()
        deadline = nil
        continuation = nil
        navigation = nil
        pending.resume(with: result)
    }
}

/// Only fixture metadata, never request bodies, headers, query strings or
/// provider error text (the password test deliberately puts secrets in those).
final class FixtureRequestLog: @unchecked Sendable {
    /// One request the fixture answered: when, from the log's start, and
    /// with what.
    struct Entry: Equatable, CustomStringConvertible {
        let at: Duration
        let method: String
        let path: String
        let status: Int

        var description: String {
            "\(at) \(method) \(path) -> \(status)"
        }
    }

    private let lock = NSLock()
    private let started = ContinuousClock.now
    private var entries: [Entry] = []

    var count: Int { lock.withLock { entries.count } }

    /// The log's own time now: what an entry recorded now would have as
    /// its `at`.
    var elapsed: Duration { started.duration(to: .now) }

    /// The requests answered so far, in order, from the `index`-th on: an
    /// App made when the log's `count` was `index` has these and no
    /// earlier App's.
    func served(since index: Int = 0) -> [Entry] {
        lock.withLock { Array(entries.dropFirst(index)) }
    }

    func record(_ request: LocalHTTPRequest, status: Int) {
        lock.withLock {
            entries.append(
                Entry(at: started.duration(to: .now), method: request.method, path: request.path, status: status)
            )
        }
    }

    func summary(since index: Int = 0) -> String {
        lock.withLock {
            "requests=[" + entries.dropFirst(index).map(\.description).joined(separator: "; ") + "]"
        }
    }

    @MainActor
    func attach(to test: XCTestCase, name: String) {
        let attachment = XCTAttachment(string: summary())
        attachment.name = name
        attachment.lifetime = .keepAlways
        test.add(attachment)
    }
}

/// Records the error a shared test helper is about to throw, and returns it.
///
/// On the CI simulator XCTest has reported errors thrown by these tests as
/// `caught error: "InvalidTransition { phase: idle targetPhase: failed(deinit) }"`
/// (a wait that timed out and a page load that failed, so far). The text
/// matches a private type of Apple's Gestures framework; why it is printed in
/// place of the test's own error is not known. The failure recorded here is
/// what names the real one in the log. Only for a throw no caller expects.
func recordThrown(
    _ what: String,
    _ error: Error,
    file: StaticString = #filePath,
    line: UInt = #line
) -> Error {
    XCTFail("\(what): \(String(reflecting: error))", file: file, line: line)
    return error
}

struct FixtureReadinessError: Error, CustomStringConvertible {
    let description: String
    /// What the bootstrap left, when it settled on another state than the
    /// signed-in one.
    var bootstrap: FixtureBootstrap? = nil
}

/// A fixture App's bootstrap that settled without the signed-in state, as
/// far as the one rebuild rule needs it.
struct FixtureBootstrap: Equatable {
    /// How long the App took to settle, from when the wait for it began.
    let elapsed: Duration
    /// The App has an account.
    let signedIn: Bool
    /// The request log's time when the wait began, which `elapsed` counts
    /// from; the entries' times are the log's.
    let began: Duration
    /// What the fixture's control plane answered this App, in order: not
    /// what it answered an App made before it on the same log.
    let served: [FixtureRequestLog.Entry]

    /// Whether this is the one stall a caller may rebuild its App for, once.
    ///
    /// Seen on the CI simulator (runs 45318053323 and 45005744290): the
    /// account transport's web content process took 35 to 37 s to launch
    /// and then never finished its first document. The fixture answered
    /// that document's request, `GET /api/config/auth`, the moment the
    /// process came up; nothing followed; and the App gave up at its own
    /// readiness deadline, signed out. Why such a process stays silent is
    /// not known. A longer wait does not help: it had been silent for more
    /// than 80 s. A new App makes a new WebView; that this is enough has
    /// not been seen yet, and the rebuild's two printed lines are how it
    /// will be.
    ///
    /// Exactly that, and nothing near it:
    /// - the App is signed out;
    /// - it settled at its readiness deadline (`readiness`, to within a
    ///   second: the wait begins a moment after the App does), not sooner.
    ///   An App that settled sooner was told something;
    /// - `/api/config/auth` was answered with `200`;
    /// - the session was never asked for. A session request that was
    ///   answered, refused or failed is the bootstrap's own result.
    func stalledAfterWebContentLaunch(readiness: Duration) -> Bool {
        !signedIn
            && elapsed + .seconds(1) >= readiness
            && served.contains { $0.method == "GET" && $0.path == Self.documentPath && $0.status == 200 }
            && !served.contains { $0.path == Self.sessionPath }
    }

    /// The stall in one line, for the log: when the document's request was
    /// answered (the launch, counted like `settled` from when the wait
    /// began), what was served, and what never was.
    func stallEvidence(readiness: Duration) -> String {
        let launched = served.first { $0.path == Self.documentPath }.map { "\($0.at - began)" } ?? "never"
        let answered = served.map { "\($0.method) \($0.path) -> \($0.status)" }.joined(separator: "; ")
        return "launch=\(launched), settled=\(elapsed), readiness=\(readiness), "
            + "served=[\(answered)], missing=[GET \(Self.sessionPath)], account=nil"
    }

    static let documentPath = "/api/config/auth"
    static let sessionPath = "/api/mobile/session"
}

enum WebKitReadinessError: Error {
    case documentNotLoaded
}

/// Prints every time the main thread does not answer for over a second, with
/// the test running when it stopped answering: `[main-thread watchdog] held
/// over 1 s in <test>` at once, again every 10 s while it lasts, and
/// `[main-thread watchdog] blocked 2.4 s, from <test> to <test>` when it
/// ends. A hold that never ends is still in the log.
///
/// Every App fixture's WebView callbacks, timers and deadlines run on the
/// main thread, so a hold there looks like a page that never loads (the
/// 120 s bootstrap stall of run 45564932372). This shows any hold in the run
/// log. It starts with the first App fixture (`LaunchTolerantTiming`,
/// `waitForSignedInFixture`, `waitForDocument`) and runs for the rest of the
/// bundle. It only reports; it fails nothing.
final class MainThreadWatchdog: NSObject, XCTestObservation, @unchecked Sendable {
    static let threshold: TimeInterval = 1

    private static let shared = MainThreadWatchdog()
    private let lock = NSLock()
    private var started = false
    private var currentTest = "(before the first test)"

    /// Idempotent; call from the main thread. Starts `ClockBeats` too.
    @MainActor
    static func start() {
        shared.startOnce()
        ClockBeats.start()
    }

    @MainActor
    private func startOnce() {
        lock.lock()
        let first = !started
        started = true
        lock.unlock()
        guard first else {
            return
        }
        // Started from inside a test, whose start was already announced.
        setTest("(the test that started the watchdog)")
        XCTestObservationCenter.shared.addTestObserver(self)
        let thread = Thread { [self] in self.watch() }
        thread.name = "main-thread watchdog"
        thread.qualityOfService = .userInitiated
        thread.start()
    }

    func testCaseWillStart(_ testCase: XCTestCase) {
        setTest(testCase.name)
    }

    func testCaseDidFinish(_ testCase: XCTestCase) {
        setTest("(after \(testCase.name))")
    }

    private func setTest(_ name: String) {
        lock.lock()
        currentTest = name
        lock.unlock()
    }

    private func test() -> String {
        lock.lock()
        defer { lock.unlock() }
        return currentTest
    }

    private func watch() {
        while true {
            let sent = Date()
            let answered = DispatchSemaphore(value: 0)
            DispatchQueue.main.async { answered.signal() }
            if answered.wait(timeout: .now() + Self.threshold) == .timedOut {
                let from = test()
                print("[main-thread watchdog] held over 1 s in \(from)")
                while answered.wait(timeout: .now() + 10) == .timedOut {
                    print(
                        "[main-thread watchdog] still held after "
                            + "\(Int(Date().timeIntervalSince(sent))) s, now in \(test())"
                    )
                }
                let seconds = Date().timeIntervalSince(sent)
                print(
                    "[main-thread watchdog] blocked \(String(format: "%.1f", seconds)) s, "
                        + "from \(from) to \(test())"
                )
            }
            Thread.sleep(forTimeInterval: 0.25)
        }
    }
}

/// What each clock last did, for the failure a WebKit bound records when it
/// fires (`WebKitReadiness.withinLaunch`, `pageLoadDeadline`). On CI a
/// `Task.sleep` bound fired 392 s late while WebKit was silent (run
/// 47116950334), and a shard's run log has lost its last minutes
/// (47181493079); a failure's text reaches the result bundle either way.
///
/// Every 5 s of wall-clock time a timer on a background dispatch queue (no
/// Swift concurrency, not the main thread) notes a beat, then asks the main
/// queue, the main actor and Swift's cooperative pool to note the same beat
/// when each runs it, with how late (`lag`). A main-actor `Task.sleep` loop,
/// the kind of timer the earlier bounds used, notes its own beats and how
/// late each woke. It starts with the first bound or watchdog and runs for
/// the rest of the bundle; it prints nothing.
final class ClockBeats: @unchecked Sendable {
    enum Source: String, CaseIterable {
        case background
        case mainQueue = "main-queue"
        case mainActor = "main-actor"
        case cooperative
        case mainActorSleep = "main-actor-sleep"
    }

    private struct Seen {
        let beat: Int
        let wall: Date
        let lag: Double
    }

    static let interval = 5

    private static let shared = ClockBeats()
    private let lock = NSLock()
    private let queue = DispatchQueue(
        label: "bot.avibe.ios.tests.clock-beats",
        qos: .userInitiated
    )
    /// Only on the main actor.
    private var timer: DispatchSourceTimer?
    /// Only on the main actor.
    private var sleeper: Task<Void, Never>?
    /// Only on `queue`.
    private var beats = 0
    /// Under `lock`.
    private var seen: [Source: Seen] = [:]

    /// Idempotent.
    @MainActor
    static func start() {
        shared.startOnce()
    }

    /// One line: when, how long into the wait, each clock's last beat with
    /// its wall-clock time and lag, and WebKit's view of `page`.
    @MainActor
    static func summary(
        since started: ContinuousClock.Instant,
        page: WKWebView? = nil
    ) -> String {
        shared.describe(since: started, page: page)
    }

    @MainActor
    private func startOnce() {
        guard timer == nil else {
            return
        }
        let priority = Task.currentPriority
        let timer = DispatchSource.makeTimerSource(queue: queue)
        self.timer = timer
        timer.setEventHandler { [self] in
            tick(priority)
        }
        timer.schedule(
            wallDeadline: .now(),
            repeating: .seconds(Self.interval),
            leeway: .milliseconds(100)
        )
        timer.resume()
        sleeper = Task { @MainActor [self] in
            var beat = 0
            var last = Date()
            while true {
                guard (try? await Task.sleep(for: .seconds(Self.interval))) != nil else {
                    return
                }
                beat += 1
                let now = Date()
                note(.mainActorSleep, beat, lag: now.timeIntervalSince(last) - Double(Self.interval))
                last = now
            }
        }
    }

    /// On `queue`.
    private func tick(_ priority: TaskPriority) {
        let beat = beats
        beats += 1
        let sent = Date()
        note(.background, beat, lag: 0)
        DispatchQueue.main.async { [self] in
            note(.mainQueue, beat, lag: Date().timeIntervalSince(sent))
        }
        Task { @MainActor [self] in
            note(.mainActor, beat, lag: Date().timeIntervalSince(sent))
        }
        Task.detached(priority: priority) { [self] in
            note(.cooperative, beat, lag: Date().timeIntervalSince(sent))
        }
    }

    private func note(_ source: Source, _ beat: Int, lag: Double) {
        let now = Date()
        lock.lock()
        seen[source] = Seen(beat: beat, wall: now, lag: lag)
        lock.unlock()
    }

    @MainActor
    private func describe(since started: ContinuousClock.Instant, page: WKWebView?) -> String {
        lock.lock()
        let seen = self.seen
        lock.unlock()
        let waited = WebKitReadiness.seconds(started.duration(to: .now))
        var parts = [
            "clocks at \(Self.wall(Date())), \(String(format: "%.1f", waited)) s into the wait"
        ]
        let newest = seen[.background]?.beat
        for source in Source.allCases {
            guard let last = seen[source] else {
                parts.append("\(source.rawValue) none yet")
                continue
            }
            var part = "\(source.rawValue) beat \(last.beat) at \(Self.wall(last.wall)) "
                + "lag \(String(format: "%.3f", last.lag)) s"
            if let newest, source != .background, source != .mainActorSleep, newest > last.beat {
                part += " (\(newest - last.beat) later beats unanswered)"
            }
            parts.append(part)
        }
        if let page {
            parts.append(
                "page loading=\(page.isLoading) progress=\(String(format: "%.2f", page.estimatedProgress))"
            )
        }
        return parts.joined(separator: "; ")
    }

    private static func wall(_ date: Date) -> String {
        ISO8601DateFormatter.string(
            from: date,
            timeZone: TimeZone(secondsFromGMT: 0)!,
            formatOptions: [.withInternetDateTime, .withFractionalSeconds]
        )
    }
}

/// Stand-in AI-consent store for existing `AppModel` unit tests that model an
/// already-consented account and test unrelated flows (direct path, push,
/// badges, alarms). `AIConsentTests` always exercises the real `AIConsentStore`.
final class PreConsentedAIConsentStore: AIConsentStoring {
    func acceptedKeys(forAccount accountID: String) -> Set<String> { [] }
    func lastKnownServices(accountID: String, instanceID: String) -> [AIServiceEntry]? { nil }
    func needsConsent(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) -> Bool { false }
    func hasCachedConsent(accountID: String, instanceID: String) -> Bool { true }
    func hasCachedSpeechConsent(accountID: String, instanceID: String) -> Bool { true }
    func recordConsent(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) {}
    func updateLastKnownServices(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) {}
    func noteAlreadyConsented(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) {}
    func markVoiceConsentWritten(accountID: String, instanceID: String) {}
    func markVoiceConsentPendingWrite(accountID: String, instanceID: String) {}
    func clearVoiceConsentPendingWrite(accountID: String, instanceID: String) {}
    func hasPendingVoiceConsentWrite(accountID: String, instanceID: String) -> Bool { false }
    func wasVoiceConsentWritten(accountID: String, instanceID: String) -> Bool { true }
    func clearAccount(_ accountID: String) {}
    func clearAll() {}
}

/// Stand-in AI-service discovery client that performs no network or WebKit
/// work during unrelated `AppModel` unit tests.
@MainActor
final class SilentAIServiceDiscovery: AIServiceDiscovering {
    func discover(
        accountID: String,
        instanceID: String,
        origin: WebOrigin,
        storeIdentifier: UUID,
        allowSessionBootstrap: Bool,
        prepareRoute: (@MainActor () async -> Void)?,
        timeout: Duration
    ) async -> AIServiceDiscoveryResult {
        AIServiceDiscoveryParser.fallback(instanceID: instanceID)
    }

    func grantVoiceConsent(
        accountID: String,
        instanceID: String,
        origin: WebOrigin,
        storeIdentifier: UUID,
        timeout: Duration
    ) async -> Bool {
        true
    }
}
