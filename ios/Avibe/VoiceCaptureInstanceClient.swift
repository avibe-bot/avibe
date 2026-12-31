import Foundation
import OSLog
import WebKit

/// Where a background voice take goes: the selected instance, as the
/// account whose WebKit store holds its session.
///
/// Read-only: it reads the selection and the store identifier the account
/// coordinator persisted, and never writes either (the coordinator owns
/// them, and may be running in this same process).
struct VoiceCaptureTarget: Equatable {
    let accountID: String
    let instanceID: String
    let origin: WebOrigin
    let storeIdentifier: UUID

    /// Mirrors `MobileSessionCoordinator`'s stored selection.
    private struct StoredSelection: Decodable {
        let accountID: String
        let instanceID: String
        let url: URL
    }

    static let selectionKey = "avibe.mobile.selection"
    static let storeIdentifierKey = "avibe.mobile.websiteDataStoreIdentifier"

    /// Nil too once avibe.bot's last confirmation of the stored session is
    /// past its lifetime: the stored address may no longer lead to this
    /// account's instance, so nothing is loaded from it or sent to it until
    /// the App has asked avibe.bot again (the take then asks for the App).
    static func current(defaults: UserDefaults = .standard) -> VoiceCaptureTarget? {
        guard MobileSessionConfirmation.isCurrent(in: defaults) else { return nil }
        return stored(defaults: defaults)
    }

    /// Whether a target is stored that `current` withholds only because the
    /// session's confirmation is past its lifetime: opening Avibe confirms
    /// it again, with no sign-in.
    static func waitsForConfirmation(defaults: UserDefaults = .standard) -> Bool {
        !MobileSessionConfirmation.isCurrent(in: defaults) && stored(defaults: defaults) != nil
    }

    private static func stored(defaults: UserDefaults) -> VoiceCaptureTarget? {
        guard
            let data = defaults.data(forKey: selectionKey),
            let selection = try? JSONDecoder().decode(StoredSelection.self, from: data),
            let origin = WebOrigin(url: selection.url),
            let rawIdentifier = defaults.string(forKey: storeIdentifierKey),
            let storeIdentifier = UUID(uuidString: rawIdentifier)
        else {
            return nil
        }
        return VoiceCaptureTarget(
            accountID: selection.accountID,
            instanceID: selection.instanceID,
            origin: origin,
            storeIdentifier: storeIdentifier
        )
    }
}

/// Calls the selected instance's API from the background, as the signed-in
/// user, without the runtime WebView.
///
/// A hidden WKWebView loads an instance document (`/api/csrf-token`, which
/// needs no session) and runs same-origin `fetch` calls in it, so `Origin`
/// and the CSRF pair are WebKit's, as for the Workbench.
///
/// That view is on a store of this client's own, in memory only, not on the
/// account's: there its connection would be in the page's pool, and a
/// request made with the App's port closed would leave one that takes the
/// page at the return (`InstanceSessionCopy`). The store is given the
/// instance's session cookie from the account's store once its document
/// has loaded and before any request, and again for a request the instance
/// answers "no session"; it has no route of the App, so these requests
/// never pass the App's local listener and go by WebKit's ordinary path,
/// in front and in the background, whatever the connection choice is. The
/// store ends with the view.
@MainActor
final class VoiceCaptureInstanceClient: NSObject, WKNavigationDelegate {
    enum Failure: Error, Equatable {
        /// The instance could not be reached.
        case offline
        /// The instance session is missing or expired; the App signs in again.
        case signIn
        /// The account has not said yes to voice input on this instance, or
        /// said no since (`voice_consent_required`).
        case consentRequired
        /// The instance predates the voice-input consent question.
        case olderAvibe
        /// Voice input is unavailable on the instance (no transcription).
        case unavailable
        /// The take had no words.
        case nothingHeard
        /// The account may not use this route on the instance.
        case forbidden
        /// Anything else the instance answered.
        case server(Int, String?)
        /// The client was closed before this request was made (its take is
        /// over): provably nothing was sent.
        case closed
        /// The instance could not be reached, and the message POST was
        /// provably never made: its document could not be loaded for it.
        /// Only `postMessage` says so; every other request says `offline`.
        case notSent
    }

    struct Status: Equatable {
        enum Consent: Equatable {
            case granted
            case declined
            case notAsked
        }

        let available: Bool
        let consent: Consent
        /// How long the instance takes a repeated `client_message_id` for
        /// the same send (`client_message_id_hours`); nil for an instance
        /// that does not say, which may deliver a repeat twice.
        var dedupeWindow: TimeInterval?
    }

    private static let logger = Logger(
        subsystem: Bundle.main.bundleIdentifier ?? "bot.avibe.ios",
        category: "VoiceCapture"
    )
    static let mainSessionID = "ses_main"

    let target: VoiceCaptureTarget
    /// One id per take for its transcription (`dictation_id`) and message POST
    /// (`metadata.client_message_id`): sending the take again repeats it, so
    /// the service can tell the same take from a new one.
    let dictationID: String
    private var webView: WKWebView?
    private var loadContinuation: CheckedContinuation<Void, Error>?
    private var ready = false

    /// Requests that did not reach the instance, newest last (the last 4):
    /// which request, where it gave up, and when (ms since this client was
    /// made). States and codes only, for `capture_earlier`: no body, no
    /// words.
    private(set) var failures: [String] = []
    private let madeAt = Date()
    /// The request the document is being loaded for.
    private var loadingFor = "-"

    /// The account's session being copied once more after the instance said
    /// there is none: one copy at a time, shared by the requests whose
    /// refusal overlaps it.
    private var sessionCopyingAgain: Task<InstanceSessionCopy.Outcome, Never>?
    /// How often this client's page process has ended.
    private var contentProcessEnds = 0

    init(
        target: VoiceCaptureTarget,
        dictationID: String = "ios-action-\(UUID().uuidString.lowercased())"
    ) {
        self.target = target
        self.dictationID = dictationID
    }

    private func gaveUp(_ request: String, _ cause: String) {
        failures = Self.adding(
            "\(request) \(cause) +\(Int(Date().timeIntervalSince(madeAt) * 1000))ms", to: failures
        )
    }

    static func adding(_ failure: String, to failures: [String]) -> [String] {
        Array((failures + [String(failure.prefix(120))]).suffix(4))
    }

    /// Why a response reads as "could not reach the instance", if it does:
    /// the fetch itself failed (`fetch0`, with the error's name and how
    /// long it took against its deadline), or a gateway answered for it.
    static func unreachableCause(
        status: Int, errorCode: String?, fetchError: String?, elapsed: TimeInterval, deadline: TimeInterval
    ) -> String? {
        switch status {
        case 0:
            return "fetch0 \(fetchError ?? "-") \(Int(elapsed * 1000))/\(Int(deadline * 1000))ms"
        case 400 where errorCode == "asr_unavailable", 503 where errorCode == "asr_unavailable":
            return nil
        case 502, 503, 504, 520...599:
            return "http \(status) \(errorCode ?? "-")"
        default:
            return nil
        }
    }

    // MARK: Instance API

    /// `GET /api/asr/status`. An instance without the `consent` field
    /// predates the consent question and is refused (`olderAvibe`).
    func status() async throws -> Status {
        let status = try Self.parseStatus(try await request("GET", "/api/asr/status"))
        dedupeWindow = status.dedupeWindow
        return status
    }

    /// What the last `status()` said of repeated sends (`Status.dedupeWindow`).
    private(set) var dedupeWindow: TimeInterval?

    static func parseStatus(_ response: Response) throws -> Status {
        try check(response)
        guard let body = response.json else {
            throw Failure.server(response.status, nil)
        }
        guard body.keys.contains("consent") else {
            throw Failure.olderAvibe
        }
        let consent: Status.Consent
        switch body["consent"] as? String {
        case "granted": consent = .granted
        case "declined": consent = .declined
        default: consent = .notAsked
        }
        // Whole hours, 1 to 168; anything else says nothing.
        let hours = (body["client_message_id_hours"] as? NSNumber).flatMap { number -> Int? in
            guard CFGetTypeID(number) != CFBooleanGetTypeID(), number.doubleValue == Double(number.intValue) else { return nil }
            return number.intValue
        }
        return Status(
            available: body["available"] as? Bool == true, consent: consent,
            dedupeWindow: hours.flatMap { (1...168).contains($0) ? TimeInterval($0) * 3600 : nil }
        )
    }

    /// `POST /api/asr/transcribe` with the whole take; the instance relays
    /// it to avibe.bot's transcription and enforces the account's consent.
    func transcribe(audio: Data, name: String, mime: String) async throws -> String {
        let body: [String: Any] = [
            "data": audio.base64EncodedString(),
            "name": name,
            "mime": mime,
            "dictation_id": dictationID,
        ]
        let response = try await request(
            "POST", "/api/asr/transcribe", json: body, deadline: 60
        )
        if response.status == 422, response.errorCode == "transcription_empty" {
            throw Failure.nothingHeard
        }
        try Self.check(response)
        let text = (response.json?["text"] as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        guard !text.isEmpty else {
            throw Failure.nothingHeard
        }
        return text
    }

    /// The main Bot's Session messages path. `GET /api/sessions/main`
    /// creates the Session on first use.
    func mainBotMessagesPath() async throws -> String {
        let main = try await request("GET", "/api/sessions/main")
        try Self.check(main)
        let sessionID = (main.json?["session"] as? [String: Any])?["id"] as? String
            ?? Self.mainSessionID
        return "/api/sessions/"
            + (sessionID.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed)
                ?? Self.mainSessionID)
    }

    /// JSON body for `POST /api/sessions/<id>/messages`. Carries `dictationID`
    /// as `metadata.client_message_id` so retries of the same take share one
    /// idempotency key.
    func messagePayload(
        _ text: String, capture: String? = nil, timing: String? = nil, earlier: String? = nil,
        spokenAt: String? = nil
    ) -> [String: Any] {
        var metadata: [String: Any] = [
            "input": "voice",
            "client_message_id": dictationID,
        ]
        if let capture { metadata["capture_attempt"] = capture }
        if let timing { metadata["capture_timing"] = timing }
        if let earlier { metadata["capture_earlier"] = earlier }
        if let spokenAt { metadata["spoken_at"] = spokenAt }
        return ["text": text, "metadata": metadata]
    }

    /// Posts the words as a spoken message. The reply arrives over the
    /// instance's usual notifications.
    ///
    /// An ordinary submission clears the Session's composer draft, which
    /// this message never came from, so an unsent draft is put back: read
    /// before, restored after, only if nobody has written one since.
    func postMessage(
        _ text: String, to sessionPath: String, capture: String?, timing: String? = nil, earlier: String? = nil,
        spokenAt: String? = nil
    ) async throws {
        let before = try? await request("GET", sessionPath + "/draft")
        let draft = (before?.status == 200 ? before?.json?["text"] as? String : nil) ?? ""
        let response = try await request(
            "POST", sessionPath + "/messages",
            json: messagePayload(
                text, capture: capture, timing: timing, earlier: earlier, spokenAt: spokenAt
            ),
            unsent: .notSent
        )
        try Self.check(response)
        guard !draft.isEmpty else { return }
        guard
            let after = try? await request("GET", sessionPath + "/draft"),
            after.status == 200,
            (after.json?["text"] as? String ?? "").isEmpty
        else {
            return
        }
        _ = try? await request(
            "PUT", sessionPath + "/draft",
            json: ["text": draft, "expected_updated_at": after.json?["updated_at"] ?? NSNull()]
        )
    }

    /// The WebView an account change must wait for: its store holds the
    /// copy of the account's session, and ends with it.
    var releaseBarrier: WebsiteDataStoreReleaseBarrier? {
        webView.map { WebsiteDataStoreReleaseBarrier(webViews: [$0]) }
    }

    /// Releases the hidden WebView, for good: a request made after it (a
    /// send still under way for a take that was given up) loads nothing and
    /// fails as unreachable. Call when a take is finished.
    func close() {
        closed = true
        webView?.stopLoading()
        webView?.navigationDelegate = nil
        webView = nil
        ready = false
        if loadContinuation != nil { gaveUp(loadingFor, "closed") }
        // The request this load was for was never made.
        loadContinuation?.resume(throwing: Failure.closed)
        loadContinuation = nil
    }

    // MARK: Transport

    struct Response {
        let status: Int
        let json: [String: Any]?
        let redirected: Bool

        var errorCode: String? {
            json?["error"] as? String
        }
    }

    static func check(_ response: Response) throws {
        if response.redirected {
            throw Failure.signIn
        }
        switch response.status {
        case 200..<300:
            return
        case 0:
            throw Failure.offline
        case 401:
            throw Failure.signIn
        case 403:
            switch response.errorCode {
            case "voice_consent_required": throw Failure.consentRequired
            case "remote_access_revoked": throw Failure.signIn
            default: throw Failure.forbidden
            }
        case 400 where response.errorCode == "asr_unavailable",
             503 where response.errorCode == "asr_unavailable":
            throw Failure.unavailable
        case 502, 503, 504, 520...599:
            throw Failure.offline
        default:
            throw Failure.server(response.status, response.errorCode)
        }
    }

    func request(
        _ method: String,
        _ path: String,
        json: [String: Any]? = nil,
        deadline: TimeInterval = 15,
        unsent: Failure? = nil
    ) async throws -> Response {
        let label = "\(method) \(path)"
        guard !closed else {
            gaveUp(label, "closed")
            throw Failure.closed
        }
        // `unsent`: what is thrown where the request was provably never
        // made (no document to make it in), instead of `offline`.
        do {
            try await ensureReady(for: label)
        } catch let failure as Failure where failure != .closed {
            throw unsent ?? failure
        }
        var bodyString: Any = NSNull()
        if let json {
            let data = try JSONSerialization.data(withJSONObject: json)
            bodyString = String(decoding: data, as: UTF8.self)
        }
        let response = try await fetch(label, method, path, bodyString, deadline, unsent: unsent)
        // The instance says there is no session: the copy may be older than
        // the account's. A take that is kept keeps its client, and the user
        // may have signed in since it was copied. So the session is copied
        // again and the request made once more: once for each request (the
        // instance refused the first before doing anything with it), and
        // into the store of the document that is current by then (one
        // whose process ended meanwhile is loaded again, with its own copy).
        //
        // From here the request's fate is known, refused, until it is made
        // again: whatever keeps it from being made again leaves the
        // instance's answer standing, and is never thrown as unreachable (a
        // message POST would then count as one that may have arrived).
        guard Self.asksForTheSessionAgain(response), !closed else {
            return response
        }
        guard try await readyAgain(for: label) else {
            return response
        }
        guard !closed, let webView else {
            gaveUp(label, "closed")
            throw Failure.closed
        }
        let copied = await copySessionAgain(into: webView)
        guard !closed else {
            gaveUp(label, "closed")
            throw Failure.closed
        }
        switch copied {
        case .copied:
            guard try await readyAgain(for: label) else {
                return response
            }
            // The first was refused: if this one is not made either,
            // nothing arrived.
            return try await fetch(label, method, path, bodyString, deadline, unsent: unsent)
        case .none:
            // The account has no session either: the instance's answer stands.
            return response
        case .noAnswer:
            // Whether the account has a newer session could not be read.
            gaveUp(label, "session no_answer after 401")
            return response
        }
    }

    /// Whether the document is ready for a request that is to be made
    /// again. `false` when it could not be made ready (its process ended
    /// and the load failed); a closed client still says so.
    private func readyAgain(for label: String) async throws -> Bool {
        do {
            try await ensureReady(for: label)
            return true
        } catch Failure.closed {
            throw Failure.closed
        } catch {
            return false
        }
    }

    /// The instance's answer to a request with no session, or with one it
    /// no longer takes (`vibe/ui_server.py`).
    private static func asksForTheSessionAgain(_ response: Response) -> Bool {
        response.status == 401 && response.errorCode == "remote_access_login_required"
    }

    /// One fetch in the instance document.
    private func fetch(
        _ label: String, _ method: String, _ path: String, _ bodyString: Any, _ deadline: TimeInterval,
        unsent: Failure? = nil
    ) async throws -> Response {
        guard !closed else {
            gaveUp(label, "closed")
            throw Failure.closed
        }
        guard
            let webView,
            let current = webView.url,
            WebOrigin(url: current, requiresHTTPS: false) == target.origin
        else {
            gaveUp(label, "nodoc")
            throw unsent ?? Failure.offline
        }
        let startedAt = Date()
        let raw: Any?
        do {
            raw = try await webView.callAsyncJavaScript(
                Self.fetchScript,
                arguments: [
                    "method": method,
                    "path": path,
                    "body": bodyString,
                    "deadlineMilliseconds": Int(deadline * 1000),
                ],
                in: nil,
                contentWorld: .defaultClient
            )
        } catch {
            Self.logger.error("fetch script failed: \(String(describing: error), privacy: .public)")
            gaveUp(label, "js \((error as NSError).domain) \((error as NSError).code)")
            throw Failure.offline
        }
        guard
            let string = raw as? String,
            let data = string.data(using: .utf8),
            let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else {
            gaveUp(label, "jsresult")
            throw Failure.offline
        }
        let status = object["status"] as? Int ?? 0
        let redirected = object["type"] as? String == "opaqueredirect"
        var body: [String: Any]?
        if let text = object["body"] as? String, let bodyData = text.data(using: .utf8) {
            body = try? JSONSerialization.jsonObject(with: bodyData) as? [String: Any]
        }
        Self.logger.info("\(method, privacy: .public) \(path, privacy: .public) -> \(status, privacy: .public)")
        if let cause = Self.unreachableCause(
            status: status, errorCode: body?["error"] as? String, fetchError: object["error"] as? String,
            elapsed: Date().timeIntervalSince(startedAt), deadline: deadline
        ) {
            gaveUp(label, cause)
        }
        return Response(status: status, json: body, redirected: redirected)
    }

    /// The account's session, copied into `store` (`InstanceSessionCopy`).
    private func copySession(into store: WKWebsiteDataStore) async -> InstanceSessionCopy.Outcome {
        await InstanceSessionCopy.copy(
            from: WKWebsiteDataStore(forIdentifier: target.storeIdentifier),
            to: store,
            host: target.origin.host
        )
    }

    /// The copy after the instance's "no session": one at a time, shared by
    /// the requests whose refusal overlaps it. A closed client reads
    /// nothing of the account's store.
    private func copySessionAgain(into webView: WKWebView) async -> InstanceSessionCopy.Outcome {
        if let sessionCopyingAgain {
            return await sessionCopyingAgain.value
        }
        let store = webView.configuration.websiteDataStore
        let copy = Task { @MainActor in
            self.closed ? .noAnswer : await self.copySession(into: store)
        }
        sessionCopyingAgain = copy
        let outcome = await copy.value
        if sessionCopyingAgain == copy {
            sessionCopyingAgain = nil
        }
        return outcome
    }

    /// Same-origin fetch from the instance document. A mutating request
    /// carries the CSRF token `/api/csrf-token` returns, which also sets the
    /// matching cookie. `redirect: "manual"` turns a sign-in redirect into
    /// an opaque redirect instead of following it to avibe.bot.
    private static let fetchScript = """
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), deadlineMilliseconds);
        try {
          const headers = { "Accept": "application/json" };
          if (method !== "GET") {
            const tokenResponse = await fetch("/api/csrf-token", {
              credentials: "same-origin", cache: "no-store", signal: controller.signal
            });
            const token = await tokenResponse.json();
            headers["Content-Type"] = "application/json";
            headers["X-Vibe-CSRF-Token"] = token.csrf_token;
          }
          const response = await fetch(path, {
            method,
            headers,
            body: body === null ? undefined : body,
            credentials: "same-origin",
            cache: "no-store",
            redirect: "manual",
            signal: controller.signal
          });
          const text = response.type === "opaqueredirect" ? "" : await response.text();
          return JSON.stringify({ status: response.status, type: response.type, body: text });
        } catch (error) {
          return JSON.stringify({ status: 0, error: String(error && error.name) });
        } finally {
          clearTimeout(timer);
        }
        """

    /// Fetches a bounded same-origin binary resource (e.g. a partner avatar
    /// image) inside this client's isolated hidden WebView without touching
    /// the foreground page's connection pool.
    func fetchBinary(
        _ path: String,
        maxBytes: Int = 2_000_000,
        deadline: TimeInterval = 10
    ) async throws -> Data? {
        let label = "GET \(path)"
        guard !closed, path.hasPrefix("/"), !path.hasPrefix("//") else { return nil }
        try await ensureReady(for: label)
        guard !closed, let webView,
              let current = webView.url,
              WebOrigin(url: current, requiresHTTPS: false) == target.origin else {
            return nil
        }
        let raw = try await webView.callAsyncJavaScript(
            Self.fetchBinaryScript,
            arguments: [
                "path": path,
                "maxBytes": maxBytes,
                "deadlineMilliseconds": Int(deadline * 1000),
            ],
            in: nil,
            contentWorld: .defaultClient
        )
        guard let string = raw as? String,
              let data = string.data(using: .utf8),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              (object["status"] as? Int) == 200,
              let base64 = object["base64"] as? String,
              !base64.isEmpty else {
            return nil
        }
        return Data(base64Encoded: base64)
    }

    private static let fetchBinaryScript = """
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), deadlineMilliseconds);
        try {
          const response = await fetch(path, {
            method: "GET",
            credentials: "same-origin",
            cache: "force-cache",
            redirect: "manual",
            signal: controller.signal
          });
          if (response.type === "opaqueredirect" || response.status !== 200) {
            return JSON.stringify({ status: response.status });
          }
          const buffer = await response.arrayBuffer();
          if (buffer.byteLength === 0 || buffer.byteLength > maxBytes) {
            return JSON.stringify({ status: 0 });
          }
          const bytes = new Uint8Array(buffer);
          let binary = "";
          const chunk = 0x8000;
          for (let i = 0; i < bytes.length; i += chunk) {
            binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
          }
          return JSON.stringify({ status: 200, base64: btoa(binary) });
        } catch (error) {
          return JSON.stringify({ status: 0 });
        } finally {
          clearTimeout(timer);
        }
        """

    /// The document being made ready, shared by requests that overlap it.
    private var readying: Task<Void, Error>?
    /// Closed for good (its take is over, or the account is changing):
    /// nothing more is loaded or run, whatever is still on its way here.
    private var closed = false

    private func ensureReady(for label: String) async throws {
        if ready, webView != nil {
            return
        }
        if let readying {
            return try await readying.value
        }
        let task = Task { try await self.makeReady(for: label) }
        readying = task
        defer { readying = nil }
        try await task.value
    }

    private func makeReady(for label: String) async throws {
        loadingFor = label
        let ends = contentProcessEnds
        try await load()
        // The page's process ended while the session was being copied (the
        // load itself had finished): not ready over a dead page. The next
        // request loads again.
        guard contentProcessEnds == ends else {
            gaveUp(label, "webcontent")
            throw Failure.offline
        }
        ready = true
    }

    private func load() async throws {
        // A store of this client's own, in memory, with no route of the App.
        let store = WKWebsiteDataStore.nonPersistent()
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = store
        #if DEBUG
        DebugLockdownMode.apply(to: configuration)
        #endif
        let webView = WKWebView(frame: .zero, configuration: configuration)
        webView.navigationDelegate = self
        self.webView?.navigationDelegate = nil
        self.webView = webView
        let url = target.origin.url.appending(path: "api/csrf-token")
        try await withCheckedThrowingContinuation { continuation in
            loadContinuation = continuation
            webView.load(URLRequest(
                url: url,
                cachePolicy: .reloadIgnoringLocalCacheData,
                timeoutInterval: 10
            ))
        }
        // The document first (it needs no session), the session after it,
        // and only then a request. The order matters: in a process that has
        // made no WebView yet (launched in the background for a take),
        // WebKit answers a read of the account's cookies at once with none,
        // and with what the store holds only once something has been loaded
        // (measured 2026-11-30, docs/plans/remote-direct-ios.md section 8).
        // Copied before the load, a signed-in account read as signed out.
        //
        // A client closed since the load finished (a sign-out, an account
        // change) reads nothing of the account's store.
        guard !closed else {
            gaveUp(loadingFor, "closed")
            throw Failure.closed
        }
        let copied = await copySession(into: store)
        guard !closed else {
            gaveUp(loadingFor, "closed")
            throw Failure.closed
        }
        // Nothing is known of the session and nothing has been asked yet,
        // so nothing is asked without it: a 401 here would read as signed
        // out. (Once the instance has answered 401, that answer stands.)
        if copied == .noAnswer {
            gaveUp(loadingFor, "session no_answer")
            throw Failure.offline
        }
    }

    private func finishLoad(_ result: Result<Void, Error>) {
        guard let continuation = loadContinuation else { return }
        loadContinuation = nil
        continuation.resume(with: result)
    }

    nonisolated func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        Task { @MainActor in
            let origin = webView.url.flatMap { WebOrigin(url: $0, requiresHTTPS: false) }
            if origin == target.origin {
                finishLoad(.success(()))
            } else {
                finishLoad(.failure(Failure.signIn))
            }
        }
    }

    nonisolated func webView(
        _ webView: WKWebView,
        didFail navigation: WKNavigation!,
        withError error: Error
    ) {
        let cause = "load \((error as NSError).domain) \((error as NSError).code)"
        Task { @MainActor in
            if loadContinuation != nil { gaveUp(loadingFor, cause) }
            finishLoad(.failure(Failure.offline))
        }
    }

    nonisolated func webView(
        _ webView: WKWebView,
        didFailProvisionalNavigation navigation: WKNavigation!,
        withError error: Error
    ) {
        let cause = "loadp \((error as NSError).domain) \((error as NSError).code)"
        Task { @MainActor in
            if loadContinuation != nil { gaveUp(loadingFor, cause) }
            finishLoad(.failure(Failure.offline))
        }
    }

    nonisolated func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        Task { @MainActor in
            ready = false
            contentProcessEnds += 1
            gaveUp(loadingFor, "webcontent")
            finishLoad(.failure(Failure.offline))
        }
    }
}
