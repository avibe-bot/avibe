import AVFoundation
import WebKit
import XCTest
@testable import Avibe

/// The in-App hold's microphone (NativeHoldCapture) and its bridge methods.
@MainActor
final class NativeHoldCaptureTests: XCTestCase {
    private let instance = WebOrigin.parseConfigured("https://instance-one.example")!

    /// What waits for the input's queued audio, run when a test says so.
    private var queued: [() -> Void] = []

    override func tearDown() {
        VoiceCaptureAudioState.active = false
        queued = []
        inBackground = false
        timers = []
        waitingForTouches = []
        clock = 0
        haptics = []
        notes = []
        holdEvents = []
        heard = []
        taps = []
        startsAtTouchDown = false
        idleTimerValues = []
        super.tearDown()
    }

    private var inBackground = false

    /// A timer the capture asked for, run when a test says so.
    private final class PendingTimer {
        let delay: TimeInterval
        let work: @MainActor () -> Void
        var cancelled = false
        init(delay: TimeInterval, work: @escaping @MainActor () -> Void) {
            self.delay = delay
            self.work = work
        }
    }

    private var timers: [PendingTimer] = []
    /// What waits for the App to have handled the touch events that reached
    /// it, run when a test says so.
    private var waitingForTouches: [PendingTimer] = []
    /// The capture's clock, in ms.
    private var clock = 0
    private var haptics: [String] = []
    private var notes: [String] = []
    private var holdEvents: [[String: Any]] = []
    /// What reached the page of a hold's take.
    private var heard: [NativeHoldCapture.Event] = []
    /// Touches that were not holds, as counted: how long, and whether moved.
    private var taps: [String] = []
    /// The same, whole: whether the microphone was started, and would have been.
    private var tapRecords: [NativeHoldCapture.Tap] = []
    /// The counts of touches that were not holds that a hold's timings carry.
    private var tapsTotal: String?
    private var tapsLost: String?
    /// The earliest an input starts when the page names no time: its timer.
    private let startDelay = TimeInterval(NativeHoldCapture.defaultStartAfterMs) / 1000
    /// The App's default is to start at touch-down; these tests say which.
    private var startsAtTouchDown = false
    /// Every change `NativeHoldCapture` made to `isIdleTimerDisabled`.
    private var idleTimerValues: [Bool] = []

    private func makeCapture(_ audio: FakeAudio) -> NativeHoldCapture {
        NativeHoldCapture(
            audio: audio,
            afterQueued: { [unowned self] in queued.append($0) },
            isInBackground: { [unowned self] in inBackground },
            after: { [unowned self] delay, work in
                let timer = PendingTimer(delay: delay, work: work)
                timers.append(timer)
                return { timer.cancelled = true }
            },
            onceTouchesAreHeard: { [unowned self] work in
                let waiting = PendingTimer(delay: 0, work: work)
                waitingForTouches.append(waiting)
                return { waiting.cancelled = true }
            },
            uptimeMs: { [unowned self] in clock },
            haptic: NativeHoldHaptic(
                prepare: { [unowned self] in haptics.append("prepare") },
                fire: { [unowned self] in haptics.append("fire") }
            ),
            startsAtTouchDown: { [unowned self] in startsAtTouchDown },
            noteTimings: { [unowned self] in notes.append($0) },
            noteTap: { [unowned self] tap in
                taps.append("\(tap.ms)\(tap.moved ? " moved" : "")")
                tapRecords.append(tap)
            },
            tapsTotal: { [unowned self] in tapsTotal },
            tapsLost: { [unowned self] in tapsLost },
            sendHoldEvent: { [unowned self] _, detail in holdEvents.append(detail) },
            sendCaptureEvent: { [unowned self] _, _, event in heard.append(event) },
            setIdleTimerDisabled: { [unowned self] in idleTimerValues.append($0) }
        )
    }

    /// Runs the pending timer of `delay` seconds (the hold's 0.2 s, the
    /// adoption wait's 1 s); false when there is none.
    ///
    /// A hold's threshold only asks for the cue; it is given once the App has
    /// handled the touch events that reached it. `touchesHeard: false`
    /// leaves that to the test (`hearTouches()`): a lift is still on its way.
    @discardableResult
    private func fire(_ delay: TimeInterval, touchesHeard: Bool = true) -> Bool {
        guard let index = timers.firstIndex(where: { !$0.cancelled && $0.delay == delay }) else { return false }
        let timer = timers.remove(at: index)
        timer.work()
        if touchesHeard { hearTouches() }
        return true
    }

    /// The main thread has handled every touch event that reached the App.
    private func hearTouches() {
        let waiting = waitingForTouches
        waitingForTouches = []
        for wait in waiting where !wait.cancelled { wait.work() }
    }

    private static let composer = NativeHoldCapture.Surface(
        id: "composer", rect: CGRect(x: 0, y: 700, width: 390, height: 60)
    )
    private static let onComposer = CGPoint(x: 100, y: 720)

    /// A capture whose page registered its composer as a hold surface.
    private func makeHoldCapture(_ audio: FakeAudio) -> (NativeHoldCapture, WKWebView) {
        let capture = makeCapture(audio)
        let webView = WKWebView(frame: .zero)
        capture.watch(webView)
        XCTAssertTrue(capture.setSurfaces([Self.composer], for: webView))
        return (capture, webView)
    }

    private func assertGone(
        _ result: Result<[String: Any], NativeHoldCapture.StartError>,
        file: StaticString = #filePath, line: UInt = #line
    ) {
        guard case .failure(.failed("gone")) = result else {
            return XCTFail("\(result)", file: file, line: line)
        }
    }

    /// A press on the composer held to recognition; the take's id. Where
    /// the input may start before recognition, it starts at its time.
    private func hold(_ capture: NativeHoldCapture, in webView: WKWebView) throws -> String {
        capture.touchDown(at: Self.onComposer, in: webView)
        startEarly()
        clock += 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        return try XCTUnwrap(holdEvents.last?["take"] as? String)
    }

    /// The earliest moment for the input to start has come, and the App has
    /// handled the touches that reached it: the input starts if the finger
    /// is down. False when no start was waiting for that moment.
    @discardableResult
    private func startEarly(touchesHeard: Bool = true) -> Bool {
        fire(startDelay, touchesHeard: touchesHeard)
    }

    private func drain() {
        let work = queued
        queued = []
        work.forEach { $0() }
    }

    func testTheShellAdvertisesVoiceCaptureAndItsMethods() {
        XCTAssertEqual(NativeShellMetadata.capabilities["voiceCapture"], 2)
        XCTAssertEqual(
            NativeBridgeMethod.allCases.map(\.rawValue).filter { $0.hasPrefix("voice.capture") },
            ["voice.capturePrepare", "voice.captureStart", "voice.captureStop", "voice.captureKeepAwake"]
        )
    }

    func testPrepareSetsTheSessionUpWithoutStartingAnything() {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        capture.prepare()
        XCTAssertEqual(audio.calls, ["prepare"])
        XCTAssertNil(capture.currentTake)
    }

    func testATakeDeliversItsAudioAndEndsOnceWhenStopped() throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        var events: [NativeHoldCapture.Event] = []

        let timings = try capture.start(take: "take-1", webView: nil) { events.append($0) }.get()
        XCTAssertEqual(timings, .init(activateMs: 12, engineMs: 34, categoryMs: 7))
        // The first audio goes at once: the page learns when the microphone began.
        audio.onPCM?(Data([1, 0, 2, 0]))
        XCTAssertEqual(events, [.pcm(Data([1, 0, 2, 0]))])
        audio.onPCM?(Data([3, 0]))
        capture.stop(take: "other")
        capture.stop(take: "take-1")
        XCTAssertEqual(audio.calls, ["start", "stop"])
        XCTAssertNil(capture.currentTake)
        // What the input had sent before it stopped still arrives, and is the take's.
        audio.onPCM?(Data([4, 0]))
        capture.stop(take: "take-1")
        drain()
        audio.onPCM?(Data([5, 0]))
        drain()

        XCTAssertEqual(events, [.pcm(Data([1, 0, 2, 0])), .pcm(Data([3, 0, 4, 0])), .ended(reason: nil)])
        XCTAssertEqual(audio.calls, ["start", "stop"])
    }

    func testAfterItsFirstAudioATakeCarriesAbout100msAnEvent() throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        var events: [NativeHoldCapture.Event] = []
        _ = try capture.start(take: "take-1", webView: nil) { events.append($0) }.get()

        audio.onPCM?(Data(count: 640))
        for _ in 0..<4 { audio.onPCM?(Data(count: 640)) }
        XCTAssertEqual(events.count, 1)
        audio.onPCM?(Data(count: 640))
        XCTAssertEqual(events, [.pcm(Data(count: 640)), .pcm(Data(count: 3_200))])
    }

    func testTheSystemEndingTheInputEndsTheTakeWithItsReason() throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        var events: [NativeHoldCapture.Event] = []
        _ = try capture.start(take: "take-1", webView: nil) { events.append($0) }.get()

        audio.onEnd?("interrupted")
        audio.onEnd?("interrupted")
        drain()

        XCTAssertEqual(events, [.ended(reason: "interrupted")])
        XCTAssertEqual(audio.calls, ["start", "stop"])
    }

    func testGoingToTheBackgroundEndsTheTake() throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        var events: [NativeHoldCapture.Event] = []
        _ = try capture.start(take: "take-1", webView: nil) { events.append($0) }.get()

        NotificationCenter.default.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        drain()

        XCTAssertEqual(events, [.ended(reason: "background")])
        XCTAssertEqual(audio.calls, ["start", "stop"])
    }

    func testATakeEndsWhenItsPageGoesOrTheActionButtonTakesTheMicrophone() throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        let page = WKWebView()
        var events: [NativeHoldCapture.Event] = []
        _ = try capture.start(take: "one", webView: page) { events.append($0) }.get()
        capture.stop(webView: WKWebView())
        XCTAssertEqual(capture.currentTake, "one", "another page's going is not this take's")
        capture.stop(webView: page)
        drain()
        XCTAssertEqual(events, [.ended(reason: "gone")])

        events = []
        _ = try capture.start(take: "two", webView: nil) { events.append($0) }.get()
        capture.yieldToActionButton()
        drain()
        XCTAssertEqual(events, [.ended(reason: "action_button")])
        XCTAssertEqual(audio.calls, ["start", "stop", "start", "stop"])
    }

    /// A take whose audio goes to its page (`start` with no `deliver`) ends
    /// when that page goes away: its WebView's controller says so
    /// (`stop(webView:)`, at each teardown), the input stops, and audio
    /// still on its way reaches nothing. Told directly: a test cannot make
    /// WebKit free a WKWebView (in every simulator run on record it kept
    /// it alive, and the earlier form of this test skipped itself).
    func testAudioForAPageThatWentAwayEndsTheTake() throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        let page = WKWebView()
        _ = try capture.start(take: "one", webView: page).get()
        XCTAssertEqual(capture.currentTake, "one")
        capture.stop(webView: page)
        XCTAssertNil(capture.currentTake)
        XCTAssertEqual(audio.calls, ["start", "stop"])
        // Late audio from the stopped input is dropped: no new take, no restart.
        audio.onPCM?(Data([1, 0]))
        drain()
        XCTAssertNil(capture.currentTake)
        XCTAssertEqual(audio.calls, ["start", "stop"])
    }

    func testAHiddenAppStartsNoMicrophone() {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        inBackground = true
        XCTAssertEqual(capture.start(take: "one", webView: nil) { _ in }, .failure(.failed("background")))
        XCTAssertEqual(audio.calls, [])
    }

    func testNoTakeStartsWithoutThePermissionOrWhileTheActionButtonRecords() {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        audio.permissionGranted = false
        XCTAssertEqual(capture.start(take: "a", webView: nil) { _ in }, .failure(.permission))

        audio.permissionGranted = true
        VoiceCaptureAudioState.active = true
        XCTAssertEqual(capture.start(take: "a", webView: nil) { _ in }, .failure(.busy))
        capture.prepare()
        XCTAssertEqual(audio.calls, [], "nothing touches a session an Action Button take holds")
    }

    func testASecondPageCannotTakeTheMicrophoneButTheSamePageReplacesItsTake() throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        let page = WKWebView()
        var first: [NativeHoldCapture.Event] = []
        _ = try capture.start(take: "one", webView: page) { first.append($0) }.get()

        XCTAssertEqual(capture.start(take: "two", webView: WKWebView()) { _ in }, .failure(.busy))
        XCTAssertEqual(capture.start(take: "two", webView: nil) { _ in }, .failure(.busy))
        _ = try capture.start(take: "two", webView: page) { _ in }.get()
        drain()

        XCTAssertEqual(first, [.ended(reason: "replaced")])
        XCTAssertEqual(capture.currentTake, "two")
        XCTAssertEqual(audio.calls, ["start", "stop", "start"])
    }

    func testAFailedStartLeavesNoTake() {
        let audio = FakeAudio()
        audio.failure = NativeHoldCapture.StartError.failed("activate:561017449")
        let capture = makeCapture(audio)
        XCTAssertEqual(
            capture.start(take: "a", webView: nil) { _ in },
            .failure(.failed("activate:561017449"))
        )
        XCTAssertNil(capture.currentTake)
    }

    func testTakeIdentifiersAreShortAndPlain() {
        XCTAssertEqual(NativeHoldCapture.isValidTake("d-1_A"), "d-1_A")
        XCTAssertNil(NativeHoldCapture.isValidTake(""))
        XCTAssertNil(NativeHoldCapture.isValidTake(String(repeating: "a", count: 65)))
        XCTAssertNil(NativeHoldCapture.isValidTake("a\"); alert(1); //"))
        XCTAssertNil(NativeHoldCapture.isValidTake(7))
    }

    func testTheEventCarriesTheTakeAndItsAudioAsBase64() {
        XCTAssertEqual(
            NativeHoldCapture.eventScript(take: "t", event: .pcm(Data([1, 0, 255, 127]))),
            #"window.dispatchEvent(new CustomEvent("avibe:native:voice.capture", { detail: {"pcm":"AQD\/fw==","take":"t"} }));"#
        )
        XCTAssertEqual(
            NativeHoldCapture.eventScript(take: "t", event: .ended(reason: "route")),
            #"window.dispatchEvent(new CustomEvent("avibe:native:voice.capture", { detail: {"ended":true,"reason":"route","take":"t"} }));"#
        )
    }

    func testTheConverterTurnsTheInputInto16kHzMonoInt16AndLosesNone() throws {
        let input = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1))
        let converter = try XCTUnwrap(NativeHoldPCMConverter(input: input))
        var samples: [Int16] = []
        // Two seconds in 100 ms buffers, as the input's tap delivers them.
        for part in 0..<20 {
            let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: input, frameCapacity: 4_800))
            buffer.frameLength = 4_800
            for index in 0..<4_800 {
                let time = Double(part * 4_800 + index) / 48_000
                buffer.floatChannelData![0][index] = Float(0.5 * sin(2 * .pi * 440 * time))
            }
            let data = try XCTUnwrap(converter.convert(buffer))
            samples += data.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }
            // The resampler holds a little back (about 15 ms, never more than
            // 50 ms) and gives it with the next buffer: nothing is lost.
            let behind = (part + 1) * 1_600 - samples.count
            XCTAssertGreaterThanOrEqual(behind, 0, "buffer \(part)")
            XCTAssertLessThan(behind, 800, "buffer \(part)")
        }
        let peak = samples.map { abs(Int($0)) }.max() ?? 0
        XCTAssertGreaterThan(peak, 12_000)
        XCTAssertLessThan(peak, 20_000)
    }

    // MARK: A hold the App recognises itself

    func testTheShellAdvertisesItsOwnHoldRecognition() {
        // 2: a tap is never taken for a hold. The page names surfaces from 2 on, so the one
        // build that announced 1 (TestFlight 50.1) follows nothing. 3: a surface may name when
        // its input starts (`startAfterMs`) and whether anything is prepared before (`prepare`).
        // 4: the vibration and `{phase: "live"}` wait for the first real audio at or after
        // recognition, never earlier.
        XCTAssertEqual(NativeShellMetadata.capabilities["voiceHold"], 4)
        XCTAssertEqual(
            NativeBridgeMethod.allCases.map(\.rawValue).filter { $0.hasPrefix("voice.hold") },
            ["voice.holdSurfaces", "voice.holdAdopt", "voice.holdReject"]
        )
    }

    func testATapPreparesTheMicrophoneWithoutStartingItAndTakesItDown() {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)

        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertEqual(audio.calls, ["arm"])
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertTrue(capture.followsPress)

        clock = 120
        capture.touchEnded(in: webView)
        XCTAssertEqual(audio.calls, ["arm", "disarm"])
        XCTAssertFalse(capture.followsPress)
        XCTAssertNil(capture.currentTake)
        // Not a hold: no cue, nothing for the page, and its timer is spent.
        XCTAssertFalse(fire(NativeHoldCapture.defaultHoldSeconds))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertTrue(holdEvents.isEmpty)
        XCTAssertTrue(heard.isEmpty)
        // Counted by how long it lasted, with no line of its own.
        XCTAssertEqual(taps, ["120"])
        XCTAssertTrue(notes.isEmpty)
    }

    /// `recognised` goes to the page at the hold threshold so its card appears
    /// while the microphone is still starting; the vibration and `live` wait
    /// until the first real audio arrives.
    func testRecognisedComesAtThresholdAndVibrationWaitsForAudio() throws {
        let audio = FakeAudio()
        audio.holdsAnswers = true
        let (capture, webView) = makeHoldCapture(audio)

        capture.touchDown(at: Self.onComposer, in: webView)
        clock = 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))

        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.count, 1)
        XCTAssertEqual(holdEvents.first?["phase"] as? String, "recognised")
        XCTAssertEqual(holdEvents.first?["surface"] as? String, "composer")
        let take = try XCTUnwrap(holdEvents.first?["take"] as? String)
        XCTAssertNotNil(NativeHoldCapture.isValidTake(take))
        XCTAssertEqual(capture.currentTake, take)
        // Asked to start, with no answer yet from either step.
        XCTAssertEqual(audio.calls, ["arm", "begin"])
        XCTAssertEqual(audio.pendingAnswers, 2)

        audio.answer()
        // Engine started, still no real audio: still no vibration or `live`.
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.count, 1)

        audio.onPCM?(Data([1, 0]))
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
    }

    func testAHoldsAudioWaitsInMemoryUntilItsPageTakesIt() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        XCTAssertEqual(audio.calls, ["arm", "begin"])

        clock = 240
        audio.onPCM?(Data([1, 0]))
        audio.onPCM?(Data([2, 0]))
        XCTAssertTrue(heard.isEmpty)

        clock = 250
        let timings = try capture.adopt(take: take, webView: webView).get()
        // Everything since the input started, first and in one event.
        XCTAssertEqual(heard, [.pcm(Data([1, 0, 2, 0]))])
        XCTAssertEqual(timings["variant"] as? String, "quiet")
        XCTAssertEqual(timings["recognisedAt"] as? Int, 200)
        XCTAssertEqual(timings["hapticAt"] as? Int, 240)
        XCTAssertEqual(timings["cueMs"] as? Int, 240)
        XCTAssertEqual(timings["liveAt"] as? Int, 200)
        XCTAssertEqual(timings["cueToLive"] as? Int, -40)
        XCTAssertEqual(timings["firstBufferAt"] as? Int, 240)
        XCTAssertEqual(timings["firstBufferBytes"] as? Int, 2)
        XCTAssertEqual(timings["adoptedAt"] as? Int, 250)
        XCTAssertEqual(timings["activateMs"] as? Int, 12)
        XCTAssertEqual(timings["startMs"] as? Int, 5)
        // Touch-down to the first captured audio: measured for the variant
        // that ran, and what the other would have given (7 + 12 + 3 + 5).
        XCTAssertEqual(timings["liveQuiet"] as? Int, 200)
        XCTAssertEqual(timings["liveEarly"] as? Int, 27)
        XCTAssertEqual(timings["holdMs"] as? Int, 200)
        // The input is told, so its bound on an untaken take is lifted.
        XCTAssertEqual(audio.takens, 1)
        // Taken once.
        assertGone(capture.adopt(take: take, webView: webView))
        XCTAssertEqual(audio.takens, 1)
        // No longer waited for.
        XCTAssertFalse(fire(NativeHoldCapture.adoptionWait))

        audio.onPCM?(Data([3, 0]))
        clock = 900
        capture.touchEnded(in: webView)
        capture.stop(take: take)
        drain()
        XCTAssertEqual(heard, [.pcm(Data([1, 0, 2, 0])), .pcm(Data([3, 0])), .ended(reason: nil)])
        XCTAssertEqual(audio.calls, ["arm", "begin", "stop"])
        XCTAssertFalse(capture.followsPress)
        XCTAssertEqual(holdEvents.last?["phase"] as? String, "timings")
        XCTAssertEqual((holdEvents.last?["timings"] as? [String: Any])?["releasedAt"] as? Int, 900)
        XCTAssertTrue(try XCTUnwrap(notes.last).contains(" rec=200 hap=240 start=5 live=200 gap=-40 e=27 q=200 "), notes.last ?? "")
        XCTAssertTrue(try XCTUnwrap(notes.last).hasSuffix("end=stopped"), notes.last ?? "")
    }

    /// A surface that moved under the finger: the App recognises a hold the
    /// page does not. Nothing recorded is kept or reaches the page.
    func testAHoldThePageRefusesIsDroppedWithNothingDelivered() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        XCTAssertEqual(haptics, ["prepare"])
        audio.onPCM?(Data([1, 0]))
        XCTAssertEqual(haptics, ["prepare", "fire"])

        capture.reject(take: "other", webView: webView)
        XCTAssertEqual(capture.currentTake, take)
        capture.reject(take: take, webView: webView)
        XCTAssertNil(capture.currentTake)
        XCTAssertFalse(capture.followsPress)
        XCTAssertEqual(audio.calls, ["arm", "begin", "stop"])
        audio.onPCM?(Data([2, 0]))
        drain()
        XCTAssertTrue(heard.isEmpty)
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        XCTAssertTrue(try XCTUnwrap(notes.last).hasSuffix("end=rejected"), notes.last ?? "")
        assertGone(capture.adopt(take: take, webView: webView))
    }

    func testAHoldNoPageTakesIsDroppedAfterItsWaitOrItsLimit() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        _ = try hold(capture, in: webView)
        audio.onPCM?(Data([1, 0]))
        // The microphone stays open no longer than a second for a page
        // that does not answer, and the kept audio is bounded with it.
        XCTAssertEqual(NativeHoldCapture.adoptionWait, 1)
        XCTAssertEqual(NativeHoldCapture.unadoptedBytes, 64_000)
        XCTAssertTrue(fire(NativeHoldCapture.adoptionWait))
        drain()
        XCTAssertNil(capture.currentTake)
        XCTAssertEqual(audio.calls, ["arm", "begin", "stop"])
        XCTAssertTrue(heard.isEmpty)
        XCTAssertTrue(try XCTUnwrap(notes.last).hasSuffix("end=unadopted"), notes.last ?? "")

        // More audio than is kept for a page that has not taken it.
        let (second, secondWebView) = makeHoldCapture(audio)
        _ = try hold(second, in: secondWebView)
        audio.onPCM?(Data(count: NativeHoldCapture.unadoptedBytes))
        XCTAssertNotNil(second.currentTake)
        audio.onPCM?(Data([1, 0]))
        drain()
        XCTAssertNil(second.currentTake)
        XCTAssertTrue(heard.isEmpty)
        XCTAssertEqual(audio.takens, 0)
    }

    /// The input reached its bound by itself (the main thread was stalled,
    /// so nothing here could count): the take ends unheard, and the page
    /// can no longer take it.
    func testATakeItsInputEndedAtTheBoundIsDroppedUnheard() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        audio.onPCM?(Data([1, 0]))
        audio.onEnd?("unadopted")
        drain()
        XCTAssertNil(capture.currentTake)
        XCTAssertFalse(capture.followsPress)
        XCTAssertEqual(audio.calls, ["arm", "begin", "stop"])
        XCTAssertTrue(heard.isEmpty)
        XCTAssertEqual(audio.takens, 0)
        XCTAssertTrue(try XCTUnwrap(notes.last).hasSuffix("end=unadopted"), notes.last ?? "")
        assertGone(capture.adopt(take: take, webView: webView))
        XCTAssertTrue(heard.isEmpty)
    }

    // MARK: The bound, where the audio arrives

    /// What the input passes on before the page has taken the take: never
    /// more than the bound, then nothing, and one call to stop the input.
    func testTheInputPassesOnNoMoreThanItsBoundUntilThePageTakesTheTake() {
        let sink = NativeHoldSink()
        var passed = 0
        var overflows = 0
        sink.open(limit: 10, onPCM: { passed += $0.count }, overflow: { overflows += 1 })
        sink.send(Data(count: 6))
        sink.send(Data(count: 4))
        XCTAssertEqual(passed, 10)
        XCTAssertEqual(overflows, 0)
        // The buffer that would pass the bound is dropped whole.
        sink.send(Data(count: 1))
        XCTAssertEqual(passed, 10)
        XCTAssertEqual(overflows, 1)
        sink.send(Data(count: 6))
        sink.unlimit()
        sink.send(Data(count: 6))
        XCTAssertEqual(passed, 10)
        XCTAssertEqual(overflows, 1)
    }

    func testATakenTakesAudioIsNotBounded() {
        let sink = NativeHoldSink()
        var passed = 0
        var overflows = 0
        sink.open(limit: 10, onPCM: { passed += $0.count }, overflow: { overflows += 1 })
        sink.send(Data(count: 10))
        sink.unlimit()
        sink.send(Data(count: 1_000))
        XCTAssertEqual(passed, 1_010)
        XCTAssertEqual(overflows, 0)
        sink.close()
        sink.send(Data(count: 4))
        XCTAssertEqual(passed, 1_010)
        XCTAssertEqual(overflows, 0)
    }

    /// The invariant itself: ten seconds of audio arrive on the input's own
    /// thread while the main thread does nothing (it waits here, as it
    /// would in a stall). No more than the App's bound of 2 s was passed on,
    /// and the input was told to stop once.
    func testTheBoundHoldsWhileTheMainThreadIsStalled() {
        let sink = NativeHoldSink()
        let counted = NSLock()
        var passed = 0
        var overflows = 0
        sink.open(
            limit: NativeHoldCapture.unadoptedBytes,
            onPCM: { data in
                counted.lock()
                passed += data.count
                counted.unlock()
            },
            overflow: {
                counted.lock()
                overflows += 1
                counted.unlock()
            }
        )
        let tenSeconds = 10 * 16_000 * 2
        DispatchQueue(label: "bot.avibe.ios.tests.hold-input").sync {
            for _ in 0..<(tenSeconds / nativeHoldBatchBytes) {
                sink.send(Data(count: nativeHoldBatchBytes))
            }
        }
        XCTAssertEqual(NativeHoldCapture.unadoptedBytes, 64_000)
        XCTAssertEqual(passed, 64_000)
        XCTAssertEqual(overflows, 1)
    }

    /// Activating would pause the music, or switch a headset to its call
    /// mode: nothing is prepared at touch-down. The cue still comes at
    /// recognition, and the input starts then.
    func testOtherAudioOrABluetoothRoutePreparesNothingAtTouchDown() throws {
        for (other, bluetooth, why) in [(true, false, "other"), (false, true, "bluetooth")] {
            let audio = FakeAudio()
            audio.otherAudioPlaying = other
            audio.routeIsBluetooth = bluetooth
            // The start's answer comes when the test gives it.
            audio.holdsAnswers = true
            let (capture, webView) = makeHoldCapture(audio)
            haptics = []
            holdEvents = []
            clock = 0

            capture.touchDown(at: Self.onComposer, in: webView)
            XCTAssertEqual(audio.calls, [], why)
            capture.touchEnded(in: webView)
            XCTAssertEqual(audio.calls, [], why)

            let take = try hold(capture, in: webView)
            XCTAssertEqual(haptics, ["prepare", "prepare"], why)
            XCTAssertEqual(audio.calls, ["begin"], why)
            clock += 150
            audio.answer()
            XCTAssertEqual(haptics, ["prepare", "prepare"], why)
            clock += 50
            audio.onPCM?(Data([1, 0]))
            XCTAssertEqual(haptics, ["prepare", "prepare", "fire"], why)
            let timings = try capture.adopt(take: take, webView: webView).get()
            XCTAssertEqual(timings["variant"] as? String, "late", why)
            XCTAssertEqual(timings["why"] as? String, why)
            // The vibration came when real audio arrived, 50 ms after engine.start() returned.
            XCTAssertEqual(timings["cueMs"] as? Int, 400, why)
            XCTAssertEqual(timings["cueToLive"] as? Int, -50, why)
            XCTAssertEqual(timings["liveEarly"] as? Int, 27, why)
            XCTAssertEqual(timings["liveQuiet"] as? Int, 205, why)
            capture.stop(take: take)
            drain()
            XCTAssertTrue(try XCTUnwrap(notes.last).hasPrefix("hold late:\(why) Speaker "), notes.last ?? "")
        }
    }

    /// The privacy sentence: a touch that ends as a tap or a scroll opens
    /// the microphone (the input starts at touch-down), and its audio never
    /// leaves the App's memory. Nothing of it reaches the page, no event
    /// says it existed, and what is kept of the touch is one count.
    func testAudioOfATouchThatIsNotAHoldNeverLeavesMemory() {
        startsAtTouchDown = true
        for scroll in [false, true] {
            let audio = FakeAudio()
            let (capture, webView) = makeHoldCapture(audio)
            heard = []
            holdEvents = []
            notes = []
            taps = []
            tapRecords = []
            clock = 0

            capture.touchDown(at: Self.onComposer, in: webView)
            XCTAssertEqual(audio.calls, ["arm"])
            // Its time has come with the finger still down: the input starts.
            XCTAssertTrue(startEarly())
            XCTAssertEqual(audio.calls, ["arm", "begin"])
            audio.onPCM?(Data([1, 0, 2, 0]))
            clock = 150
            if scroll {
                capture.touchMoved(to: CGPoint(x: 100, y: 700), in: webView)
            } else {
                capture.touchEnded(in: webView)
            }
            // The input is stopped at once, and the take is gone.
            XCTAssertEqual(audio.calls, ["arm", "begin", "stop"], "\(scroll)")
            XCTAssertNil(capture.currentTake)
            XCTAssertFalse(capture.followsPress)
            // What the input had still on its way is dropped too.
            audio.onPCM?(Data([3, 0]))
            drain()
            XCTAssertTrue(heard.isEmpty, "\(scroll)")
            XCTAssertTrue(holdEvents.isEmpty, "\(scroll)")
            XCTAssertEqual(haptics.filter { $0 != "prepare" }, [], "\(scroll)")
            // Kept of it: how long it lasted, as a count.
            XCTAssertTrue(notes.isEmpty, "\(scroll)")
            XCTAssertEqual(taps, [scroll ? "150 moved" : "150"])
            XCTAssertEqual(tapRecords.map(\.opened), [true])
            // And no page can take it afterwards.
            XCTAssertFalse(fire(NativeHoldCapture.defaultHoldSeconds))
            capture.stop(take: "anything")
            drain()
            XCTAssertTrue(heard.isEmpty, "\(scroll)")
        }
    }

    /// A surface the page marked "at recognition" opens no microphone on a
    /// touch, though the App's default is to start at touch-down: a tap
    /// there only prepares the input, and a hold starts it with the cue.
    /// A surface without the mark, in the same list, starts at touch-down.
    func testASurfaceMarkedAtRecognitionStartsItsInputOnlyWithTheCue() throws {
        startsAtTouchDown = true
        let button = NativeHoldCapture.Surface(
            id: "main", rect: CGRect(x: 150, y: 780, width: 90, height: 50), startsAtRecognition: true
        )
        let onButton = CGPoint(x: 190, y: 800)
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        let webView = WKWebView(frame: .zero)
        capture.watch(webView)
        XCTAssertTrue(capture.setSurfaces([Self.composer, button], for: webView))

        // A tap on the marked surface: prepared, never started.
        capture.touchDown(at: onButton, in: webView)
        XCTAssertEqual(audio.calls, ["arm"])
        clock = 80
        capture.touchEnded(in: webView)
        XCTAssertEqual(audio.calls, ["arm", "disarm"])
        XCTAssertFalse(capture.followsPress)
        XCTAssertNil(audio.onPCM)

        // A hold on it: the input starts when the hold is recognised.
        audio.calls = []
        clock = 1_000
        capture.touchDown(at: onButton, in: webView)
        XCTAssertEqual(audio.calls, ["arm"])
        clock = 1_200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        XCTAssertEqual(audio.calls, ["arm", "begin"])
        XCTAssertEqual(holdEvents.last?["phase"] as? String, "recognised")
        XCTAssertEqual(holdEvents.last?["surface"] as? String, "main")
        let take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        let timings = try capture.adopt(take: take, webView: webView).get()
        XCTAssertEqual(timings["variant"] as? String, "quiet")
        capture.touchEnded(in: webView)
        capture.stop(take: take)
        drain()
        XCTAssertNil(capture.currentTake)

        // The unmarked surface beside it keeps the App's default.
        audio.calls = []
        clock = 3_000
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertTrue(startEarly())
        XCTAssertEqual(audio.calls, ["arm", "begin"])
        clock = 3_200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        let second = try XCTUnwrap(holdEvents.last?["take"] as? String)
        XCTAssertEqual(try capture.adopt(take: second, webView: webView).get()["variant"] as? String, "early")
    }

    // MARK: When the input may start

    /// The invariant: **a lift before the input starts never opens the
    /// microphone.** The input is prepared at touch-down and starts only
    /// once it is prepared, its time has come, and the finger, asked itself
    /// after the App has handled the touches that reached it, is still down
    /// and where it came down. A tap that lifted first, told to the App or
    /// not, ends as a tap with nothing started.
    func testALiftBeforeTheStartNeverOpensTheMicrophone() {
        startsAtTouchDown = true
        for told in [true, false] {
            let audio = FakeAudio()
            let (capture, webView) = makeHoldCapture(audio)
            heard = []
            holdEvents = []
            haptics = []
            taps = []
            tapRecords = []
            clock = 0
            var lifted: TimeInterval?
            capture.touchDown(
                at: Self.onComposer, in: webView, timestamp: 50,
                touch: { .init(liftedAt: lifted, point: Self.onComposer) }
            )
            XCTAssertEqual(audio.calls, ["arm"], "\(told)")
            // A 30 ms tap.
            lifted = 50.03
            clock = 30
            if told { capture.touchEnded(in: webView, timestamp: 50.03) }
            // Its time comes; nothing is started.
            clock = 50
            XCTAssertEqual(startEarly(), !told, "\(told)")
            XCTAssertEqual(audio.calls, ["arm", "disarm"], "\(told)")
            XCTAssertFalse(capture.followsPress, "\(told)")
            XCTAssertNil(capture.currentTake, "\(told)")
            XCTAssertNil(audio.onPCM, "\(told)")
            XCTAssertFalse(fire(NativeHoldCapture.defaultHoldSeconds), "\(told)")
            XCTAssertEqual(haptics, ["prepare"], "\(told)")
            XCTAssertTrue(holdEvents.isEmpty, "\(told)")
            XCTAssertEqual(taps, ["30"], "\(told)")
            XCTAssertEqual(tapRecords.map(\.opened), [false], "\(told)")
        }
    }

    /// A finger that has moved away when the input could start: a drag,
    /// and nothing is started.
    func testAFingerThatHasMovedAwayByTheStartOpensNothing() {
        startsAtTouchDown = true
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        var point = Self.onComposer
        capture.touchDown(at: Self.onComposer, in: webView, timestamp: 50, touch: { .init(liftedAt: nil, point: point) })
        point = CGPoint(x: Self.onComposer.x, y: Self.onComposer.y - 30)
        clock = 50
        XCTAssertTrue(startEarly())
        XCTAssertEqual(audio.calls, ["arm", "disarm"])
        XCTAssertFalse(capture.followsPress)
        XCTAssertEqual(taps, ["50 moved"])
        XCTAssertEqual(tapRecords.map(\.opened), [false])
    }

    /// The start comes at the later of "prepared" and the surface's time:
    /// preparing quicker than the time waits for it, preparing slower is
    /// waited for. The cue is not moved by either.
    func testTheInputStartsAtTheLaterOfPreparedAndItsTime() throws {
        startsAtTouchDown = true
        // Preparing answers at 30 ms; the time is 80 ms.
        let audio = FakeAudio()
        audio.holdsAnswers = true
        let capture = makeCapture(audio)
        let webView = WKWebView(frame: .zero)
        capture.watch(webView)
        let surface = NativeHoldCapture.Surface(id: "composer", rect: Self.composer.rect, startAfterMs: 80)
        XCTAssertTrue(capture.setSurfaces([surface], for: webView))
        capture.touchDown(at: Self.onComposer, in: webView)
        clock = 30
        audio.answer()
        XCTAssertEqual(audio.calls, ["arm"])
        clock = 80
        XCTAssertTrue(fire(0.08))
        XCTAssertEqual(audio.calls, ["arm", "begin"])
        audio.answer()
        clock = 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        var take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        var timings = try capture.adopt(take: take, webView: webView).get()
        XCTAssertEqual(timings["startAfterMs"] as? Int, 80)
        XCTAssertEqual(timings["armedAt"] as? Int, 30)
        XCTAssertEqual(timings["beginAt"] as? Int, 80)
        XCTAssertEqual(timings["liveAt"] as? Int, 80)
        XCTAssertEqual(timings["recognisedAt"] as? Int, 200)
        capture.touchEnded(in: webView)
        capture.stop(take: take)
        drain()

        // Preparing answers at 120 ms, after the time: the start is then.
        audio.calls = []
        clock = 1_000
        capture.touchDown(at: Self.onComposer, in: webView)
        clock = 1_080
        XCTAssertTrue(fire(0.08))
        XCTAssertEqual(audio.calls, ["arm"])
        clock = 1_120
        audio.answer()
        XCTAssertEqual(audio.calls, ["arm"])
        hearTouches()
        XCTAssertEqual(audio.calls, ["arm", "begin"])
        audio.answer()
        clock = 1_200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        timings = try capture.adopt(take: take, webView: webView).get()
        XCTAssertEqual(timings["armedAt"] as? Int, 120)
        XCTAssertEqual(timings["beginAt"] as? Int, 120)
        capture.touchEnded(in: webView)
        capture.stop(take: take)
        drain()
    }

    /// The App's default when the page names no time: 50 ms. A surface may
    /// name 0 (the start as soon as prepared, the finger still asked), and
    /// a surface at recognition starts with the cue.
    func testTheSurfacesTimeOrTheAppsDefault() throws {
        startsAtTouchDown = true
        XCTAssertEqual(NativeHoldCapture.defaultStartAfterMs, 50)
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        let webView = WKWebView(frame: .zero)
        capture.watch(webView)

        XCTAssertTrue(capture.setSurfaces([Self.composer], for: webView))
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertTrue(timers.contains { !$0.cancelled && $0.delay == 0.05 })
        capture.touchEnded(in: webView)

        let now = NativeHoldCapture.Surface(id: "composer", rect: Self.composer.rect, startAfterMs: 0)
        XCTAssertTrue(capture.setSurfaces([now], for: webView))
        audio.calls = []
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertTrue(fire(0))
        XCTAssertEqual(audio.calls, ["arm", "begin"])
        clock += 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        var take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        XCTAssertEqual(try capture.adopt(take: take, webView: webView).get()["startAfterMs"] as? Int, 0)
        capture.touchEnded(in: webView)
        capture.stop(take: take)
        drain()

        // A time past the threshold is the threshold: the start is the cue's.
        let late = NativeHoldCapture.Surface(id: "composer", rect: Self.composer.rect, startAfterMs: 400)
        XCTAssertTrue(capture.setSurfaces([late], for: webView))
        audio.calls = []
        timers = []
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertEqual(timers.filter { !$0.cancelled }.map(\.delay), [NativeHoldCapture.defaultHoldSeconds])
        clock += 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        let timings = try capture.adopt(take: take, webView: webView).get()
        XCTAssertEqual(timings["variant"] as? String, "quiet")
        XCTAssertEqual(timings["startAfterMs"] as? Int, 200)
        capture.touchEnded(in: webView)
        capture.stop(take: take)
        drain()
    }

    /// `prepare: "start"`: nothing is activated before the input starts.
    /// A tap then touches the session not at all.
    func testASurfaceThatPreparesAtTheStartActivatesNothingBeforeIt() throws {
        startsAtTouchDown = true
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        let webView = WKWebView(frame: .zero)
        capture.watch(webView)
        let surface = NativeHoldCapture.Surface(id: "composer", rect: Self.composer.rect, preparesAtStart: true)
        XCTAssertTrue(capture.setSurfaces([surface], for: webView))

        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertEqual(audio.calls, [])
        clock = 40
        capture.touchEnded(in: webView)
        XCTAssertFalse(startEarly())
        XCTAssertEqual(audio.calls, [])
        XCTAssertEqual(taps, ["40"])

        clock = 1_000
        capture.touchDown(at: Self.onComposer, in: webView)
        clock = 1_050
        XCTAssertTrue(startEarly())
        // The start prepares as it starts.
        XCTAssertEqual(audio.calls, ["begin"])
        clock = 1_200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        let take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        let timings = try capture.adopt(take: take, webView: webView).get()
        XCTAssertEqual(timings["bare"] as? Bool, true)
        XCTAssertEqual(timings["beginAt"] as? Int, 50)
        XCTAssertEqual(timings["activateMs"] as? Int, 12)
        capture.touchEnded(in: webView)
        capture.stop(take: take)
        drain()
    }

    /// For each threshold judged, a tap says whether the input would have
    /// started with it: the finger still down once prepared and the
    /// threshold had passed. And whether it did start.
    func testATapSaysWhetherTheMicrophoneOpenedAndWouldHaveForEachThreshold() {
        startsAtTouchDown = true
        XCTAssertEqual(NativeHoldTaps.thresholds, [50, 80, 100, 120])
        // Prepared at 60 ms; a 90 ms tap, the input started at 60 ms.
        let audio = FakeAudio()
        audio.holdsAnswers = true
        let (capture, webView) = makeHoldCapture(audio)
        capture.touchDown(at: Self.onComposer, in: webView, timestamp: 10)
        clock = 50
        XCTAssertTrue(startEarly())
        clock = 60
        audio.answer()
        hearTouches()
        XCTAssertEqual(audio.calls, ["arm", "begin"])
        clock = 90
        capture.touchEnded(in: webView, timestamp: 10.09)
        var tap = tapRecords.last
        XCTAssertEqual(tap?.ms, 90)
        XCTAssertEqual(tap?.opened, true)
        XCTAssertEqual(tap?.wouldOpen, [50: true, 80: true, 100: false, 120: false])
        audio.answer()
        drain()

        // A 40 ms tap whose preparing had not answered: no threshold opens it.
        audio.calls = []
        clock = 1_000
        capture.touchDown(at: Self.onComposer, in: webView, timestamp: 20)
        clock = 1_040
        capture.touchEnded(in: webView, timestamp: 20.04)
        tap = tapRecords.last
        XCTAssertEqual(tap?.ms, 40)
        XCTAssertEqual(tap?.opened, false)
        XCTAssertEqual(tap?.wouldOpen, [50: false, 80: false, 100: false, 120: false])
        XCTAssertEqual(audio.calls, ["arm", "disarm"])
        audio.answer()

        // A 120 ms tap whose touch reached the App 100 ms late, prepared 10 ms
        // after that: by the App's clock the finger was down for 20 ms only,
        // so no threshold would have opened it.
        clock = 2_000
        capture.touchDown(at: Self.onComposer, in: webView, timestamp: 30, deliveredAfterMs: 100)
        clock = 2_010
        audio.answer()
        clock = 2_020
        capture.touchEnded(in: webView, timestamp: 30.12)
        tap = tapRecords.last
        XCTAssertEqual(tap?.ms, 120)
        XCTAssertEqual(tap?.wouldOpen, [50: false, 80: false, 100: false, 120: false])
    }

    /// The counts keep `open` and each threshold's `w…`, and come back from
    /// their line; a hold's timings carry the counts to its page.
    func testTheTapCountsKeepOpenAndWouldOpenAndAHoldCarriesThem() throws {
        var tap = NativeHoldCapture.Tap(ms: 90, moved: false, opened: true)
        tap.wouldOpen = [50: true, 80: true, 100: false, 120: false]
        var counts = NativeHoldTaps.adding(tap, to: [:])
        counts = NativeHoldTaps.adding(NativeHoldCapture.Tap(ms: 40, moved: false, wouldOpen: [50: false]), to: counts)
        counts = NativeHoldTaps.adding(NativeHoldCapture.Tap(ms: 300, moved: true), to: counts)
        let line = try XCTUnwrap(NativeHoldTaps.line(for: counts))
        XCTAssertEqual(line, "hold taps 25:1 75:1 moved=1 open=1 w50=1 w80=1")
        XCTAssertEqual(NativeHoldTaps.counts(in: line), counts)

        tapsTotal = "75:1 moved=1 open=1 w50=1"
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()
        capture.stop(take: take)
        drain()
        let timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["taps"] as? String, "75:1 moved=1 open=1 w50=1")
    }

    // 11-28 15:07: a cold hold's engine took 658 ms to start, delivered
    // zeros, then its configuration changed and the take ended.
    func testAnEngineWhoseConfigurationChangesStartsAgainWhileAnInputRemains() {
        let builtIn = NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 48_000, channels: 1)
        let settled = NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 24_000, channels: 1)
        let input = FakeRestartableInput(builtIn)
        let recovery = NativeHoldEngineRecovery(input: builtIn)

        input.state = settled
        let change = recovery.changed(input)
        XCTAssertTrue(change.restarted)
        XCTAssertEqual(input.restarts, 1)
        XCTAssertEqual(recovery.restarts, 1)
        XCTAssertEqual(change.text, "BuiltIn:48000/1>BuiltIn:24000/1")

        // The input gone (a headset unplugged with nothing else to record
        // from): not started again, and the take ends as before.
        input.state = nil
        let gone = recovery.changed(input)
        XCTAssertFalse(gone.restarted)
        XCTAssertEqual(input.restarts, 1)
        XCTAssertEqual(gone.text, "BuiltIn:24000/1>none!")

        // One that has no format yet, or will not start, ends it too.
        input.state = NativeHoldInputState(port: "BluetoothHFP", rate: 0, channels: 0)
        XCTAssertFalse(recovery.changed(input).restarted)
        input.state = settled
        input.failure = NSError(domain: "engine", code: -10_868)
        XCTAssertFalse(recovery.changed(input).restarted)
        XCTAssertEqual(input.restarts, 1)

        // An input that keeps changing ends the take after a few restarts.
        input.failure = nil
        for _ in 1..<NativeHoldEngineRecovery.maxRestarts {
            XCTAssertTrue(recovery.changed(input).restarted)
        }
        XCTAssertFalse(recovery.changed(input).restarted)
        XCTAssertEqual(input.restarts, NativeHoldEngineRecovery.maxRestarts)
    }

    /// An input stopped at the bound of a take no page took: a change of its
    /// configuration already on its way (queued behind the stop) starts
    /// nothing, the microphone stays off.
    func testAChangeAfterTheInputStoppedForGoodStartsNothing() {
        let builtIn = NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 48_000, channels: 1)
        let input = FakeRestartableInput(builtIn)
        let recovery = NativeHoldEngineRecovery(input: builtIn)
        recovery.stop()
        XCTAssertTrue(recovery.stopped)
        XCTAssertFalse(recovery.changed(input).restarted)
        XCTAssertEqual(input.restarts, 0)
    }

    /// 11-29, TestFlight 61.1: AVFAudio raised an Objective-C exception in a
    /// restart's `installTap` (a tap on a format the hardware input no longer
    /// had), and the App ended. A tap AVFAudio refuses is now an error, which
    /// ends the take (a restart that throws is not a restart, above). A
    /// second tap on one bus is a refusal AVFAudio raises on every device.
    func testATapAVFAudioRefusesIsAnErrorThatEndsTheTakeNotTheApp() throws {
        let engine = AVAudioEngine()
        let node = engine.mainMixerNode
        let format = node.outputFormat(forBus: 0)
        try AudioTapInstall.install(on: node, format: format) { _, _ in }
        defer { node.removeTap(onBus: 0) }
        XCTAssertThrowsError(try AudioTapInstall.install(on: node, format: format) { _, _ in }) { error in
            XCTAssertNotNil(error as? AudioTapInstall.Refused, "\(error)")
        }
    }

    /// A refit after a configuration change taps the output side's layout at
    /// the hardware's present rate. With voice processing on (the Action
    /// Button recorder) the hardware side is the raw microphones, several
    /// channels; the tap sits on the processed mono.
    func testARefitTapsTheOutputsLayoutAtTheHardwaresRate() throws {
        func format(_ rate: Double, _ channels: AVAudioChannelCount) throws -> AVAudioFormat {
            try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: rate, channels: channels))
        }
        // Voice processing: raw 2-channel hardware at 48 kHz, processed mono
        // still at the old 24 kHz.
        let refit = try XCTUnwrap(AudioTapInstall.tapFormat(hardware: format(48_000, 2), output: format(24_000, 1)))
        XCTAssertEqual(refit.sampleRate, 48_000)
        XCTAssertEqual(refit.channelCount, 1)
        // Rates that already agree: the output side as it is.
        let output = try format(48_000, 1)
        let hardware = try format(48_000, 2)
        XCTAssertTrue(AudioTapInstall.tapFormat(hardware: hardware, output: output) === output)
    }

    /// A take whose input started again goes on, and its timings name the
    /// change; one whose input did not ends as before, naming it too.
    func testAHoldsTakeGoesOnThroughARestartAndItsTimingsNameTheChange() throws {
        let builtIn = NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 48_000, channels: 1)
        let settled = NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 24_000, channels: 1)
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()
        audio.onPCM?(Data([1, 0]))
        audio.onChange?(NativeHoldInputChange(from: builtIn, to: settled, restarted: true))
        audio.onPCM?(Data([2, 0]))
        drain()
        XCTAssertFalse(heard.contains { if case .ended = $0 { true } else { false } }, "\(heard)")
        capture.stop(take: take)
        drain()
        XCTAssertEqual(heard.last, .ended(reason: nil))
        var timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["restarts"] as? Int, 1)
        XCTAssertEqual(timings["cfgAt"] as? Int, 200)
        XCTAssertEqual(timings["cfgFrom"] as? String, "MicrophoneBuiltIn")
        XCTAssertEqual(timings["cfgFromHz"] as? Int, 48_000)
        XCTAssertEqual(timings["cfgTo"] as? String, "MicrophoneBuiltIn")
        XCTAssertEqual(timings["cfgToHz"] as? Int, 24_000)
        XCTAssertEqual(timings["cfgToCh"] as? Int, 1)
        XCTAssertTrue(
            try XCTUnwrap(notes.last).hasSuffix(" end=stopped rs=1 cfg=BuiltIn:48000/1>BuiltIn:24000/1 cfgt=200"),
            notes.last ?? ""
        )
        // A hold's full line, every time and this change named, keeps its
        // end within what the phone keeps of a line (it cuts from the tail).
        var full = NativeHoldCapture.HoldTimings()
        full.route = "Speaker"
        (full.startAfterMs, full.deliveryMs, full.categoryMs, full.activateMs, full.prepareMs) = (50, 29, 26, 54, 19)
        (full.armedAt, full.beginAt, full.recognisedAt, full.hapticAt, full.startMs) = (107, 107, 217, 217, 658)
        (full.liveAt, full.firstBufferAt, full.firstBufferBytes, full.adoptedAt, full.releasedAt) = (767, 858, 2720, 227, 1219)
        full.cuePeakDbfs = -14
        full.interruptReason = .routeDisconnected
        full.interruptRestart = .helped
        full.end = "stopped"
        full.restarts = 1
        full.cfgAt = 600
        full.change = NativeHoldInputChange(from: builtIn, to: settled, restarted: true)
        let kept = String(full.line.prefix(NativeHoldTimings.maximumLength))
        XCTAssertTrue(kept.contains(" ir=route_disconnected"), full.line)
        XCTAssertTrue(kept.contains(" irs=helped"), full.line)
        XCTAssertTrue(kept.contains(" end=stopped"), full.line)

        // No input left: the input says so, then ends the take.
        heard = []
        let next = try hold(capture, in: webView)
        _ = try capture.adopt(take: next, webView: webView).get()
        audio.onChange?(NativeHoldInputChange(from: builtIn, to: nil, restarted: false))
        audio.onEnd?("route")
        drain()
        XCTAssertEqual(heard.last, .ended(reason: "route"))
        timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertNil(timings["restarts"])
        XCTAssertEqual(timings["cfgFrom"] as? String, "MicrophoneBuiltIn")
        XCTAssertEqual(timings["cfgTo"] as? String, "none")
        XCTAssertNil(timings["cfgToHz"])
        XCTAssertTrue(try XCTUnwrap(notes.last).hasSuffix(" end=route cfg=BuiltIn:48000/1>none! cfgt=200"), notes.last ?? "")
    }

    /// A take the page started keeps the change on the phone's line.
    func testAPageStartedTakeNotesTheChangeOnThePhone() throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        _ = try capture.start(take: "t1", webView: nil) { _ in }.get()
        audio.onChange?(NativeHoldInputChange(
            from: NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 48_000, channels: 1),
            to: NativeHoldInputState(port: "BluetoothHFP", rate: 16_000, channels: 1),
            restarted: true
        ))
        XCTAssertEqual(notes.last, "hold page cfg=BuiltIn:48000/1>BluetoothHFP:16000/1")
        capture.stop(take: "t1")
        drain()
    }

    /// How long the touch took to reach the App is kept with the hold.
    func testAHoldKeepsHowLongItsTouchTookToReachTheApp() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        capture.touchDown(at: Self.onComposer, in: webView, deliveredAfterMs: 18)
        clock = 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        let take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        XCTAssertEqual(try capture.adopt(take: take, webView: webView).get()["deliveryMs"] as? Int, 18)
        capture.stop(take: take)
        drain()
        XCTAssertTrue(try XCTUnwrap(notes.last).contains(" dly=18 "), notes.last ?? "")
    }

    /// Started before recognition too, `recognised` goes at the threshold
    /// while preparing has not answered, and recognition starts the input;
    /// vibration and `live` wait until real audio arrives.
    func testRecognisedComesAtThresholdWhileEarlyStartHasNotAnswered() {
        startsAtTouchDown = true
        let audio = FakeAudio()
        audio.holdsAnswers = true
        let (capture, webView) = makeHoldCapture(audio)

        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertEqual(audio.calls, ["arm"])
        // Its time has come, but preparing has not answered: the start waits.
        clock = 50
        XCTAssertTrue(startEarly())
        XCTAssertEqual(audio.calls, ["arm"])
        clock = 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.first?["phase"] as? String, "recognised")
        XCTAssertEqual(audio.calls, ["arm", "begin"])
        XCTAssertEqual(audio.pendingAnswers, 2)
        // Preparing answers later: nothing more is started, still no vibration before audio.
        audio.answer()
        XCTAssertEqual(audio.calls, ["arm", "begin"])
        XCTAssertEqual(haptics, ["prepare"])
        audio.onPCM?(Data([1, 0]))
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
    }

    /// A recognised hold whose page never took it ends however it ends
    /// (its page stops it, the App leaves the front or goes to the
    /// background, the Action Button takes the microphone, the page starts
    /// a take of its own, the WebView goes): its audio is dropped.
    func testAnUntakenHoldsAudioIsDroppedHoweverItEnds() throws {
        let enders: [(String, (NativeHoldCapture, WKWebView, String) -> Void)] = [
            ("stopped", { capture, _, take in capture.stop(take: take) }),
            ("inactive", { capture, _, _ in capture.appWillResignActive() }),
            ("background", { _, _, _ in
                NotificationCenter.default.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
            }),
            ("action_button", { capture, _, _ in capture.yieldToActionButton() }),
            ("replaced", { capture, webView, _ in _ = capture.start(take: "own", webView: webView) { _ in } }),
            ("gone", { capture, webView, _ in capture.stop(webView: webView) }),
        ]
        for early in [false, true] {
            for (name, end) in enders {
                startsAtTouchDown = early
                let audio = FakeAudio()
                let (capture, webView) = makeHoldCapture(audio)
                heard = []
                notes = []
                let take = try hold(capture, in: webView)
                audio.onPCM?(Data([1, 0]))

                end(capture, webView, take)
                audio.onPCM?(Data([2, 0]))
                drain()
                XCTAssertTrue(heard.isEmpty, "\(name) \(early)")
                XCTAssertFalse(capture.followsPress, "\(name) \(early)")
                XCTAssertTrue(
                    notes.contains { $0.hasSuffix("end=\(name)") }, "\(name) \(early): \(notes)"
                )
                assertGone(capture.adopt(take: take, webView: webView))
                capture.stop(webView: webView)
                drain()
            }
        }
    }

    /// A press that is only pressing ends when the App leaves the front
    /// (App Lock) or goes to the background; a take its page has taken is
    /// the page's to end, as before.
    func testLeavingTheFrontEndsAPressButNotATakeItsPageHas() throws {
        for early in [false, true] {
            startsAtTouchDown = early
            let audio = FakeAudio()
            let (capture, webView) = makeHoldCapture(audio)
            capture.touchDown(at: Self.onComposer, in: webView)
            XCTAssertEqual(startEarly(), early)
            capture.appWillResignActive()
            XCTAssertFalse(capture.followsPress, "\(early)")
            XCTAssertNil(capture.currentTake)
            XCTAssertEqual(audio.calls, early ? ["arm", "begin", "stop"] : ["arm", "disarm"])
            XCTAssertFalse(fire(NativeHoldCapture.defaultHoldSeconds))

            heard = []
            let take = try hold(capture, in: webView)
            _ = try capture.adopt(take: take, webView: webView).get()
            capture.appWillResignActive()
            XCTAssertEqual(capture.currentTake, take, "\(early)")
            capture.stop(take: take)
            drain()
            XCTAssertEqual(heard, [.ended(reason: nil)], "\(early)")
        }
    }

    /// The session has one owner at a time: before the Action Button takes
    /// it, and before a page's own start sets it, whatever a press asked of
    /// the input has finished.
    func testThePressesWorkIsFinishedBeforeTheSessionsNextOwner() throws {
        let audio = FakeAudio()
        audio.listsSettle = true
        let (capture, webView) = makeHoldCapture(audio)

        capture.touchDown(at: Self.onComposer, in: webView)
        capture.yieldToActionButton()
        XCTAssertEqual(audio.calls, ["arm", "disarm", "settle"])

        // A tap, then the page's own take.
        audio.calls = []
        capture.touchDown(at: Self.onComposer, in: webView)
        capture.touchEnded(in: webView)
        _ = try capture.start(take: "own", webView: webView) { _ in }.get()
        XCTAssertEqual(audio.calls, ["arm", "disarm", "settle", "start"])

        // A press still pressing when the page starts its own.
        capture.stop(take: "own")
        drain()
        audio.calls = []
        capture.touchDown(at: Self.onComposer, in: webView)
        _ = try capture.start(take: "own-2", webView: webView) { _ in }.get()
        XCTAssertEqual(audio.calls, ["arm", "disarm", "settle", "start"])
        XCTAssertFalse(capture.followsPress)
        XCTAssertFalse(fire(NativeHoldCapture.defaultHoldSeconds))
    }

    func testAFailedStartEndsTheHoldWithItsStep() throws {
        // Before its page took it: dropped.
        let audio = FakeAudio()
        audio.beginFailure = .failed("engine:1")
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        XCTAssertNil(capture.currentTake)
        drain()
        XCTAssertTrue(heard.isEmpty)
        XCTAssertTrue(try XCTUnwrap(notes.last).hasSuffix("end=engine:1"), notes.last ?? "")
        assertGone(capture.adopt(take: take, webView: webView))
        // Its page is told which step, so it can start the take itself.
        let failed = try XCTUnwrap(holdEvents.first { $0["phase"] as? String == "failed" })
        XCTAssertEqual(failed["take"] as? String, take)
        XCTAssertEqual(failed["surface"] as? String, "composer")
        XCTAssertEqual(failed["step"] as? String, "engine:1")

        // After: its page hears the end, as for any take.
        audio.holdsAnswers = true
        holdEvents = []
        let later = try hold(capture, in: webView)
        _ = try capture.adopt(take: later, webView: webView).get()
        audio.answer()
        drain()
        XCTAssertEqual(heard, [.ended(reason: "engine:1")])
        XCTAssertNil(capture.currentTake)
        XCTAssertFalse(holdEvents.contains { $0["phase"] as? String == "failed" })

        // Started at touch-down, a start that fails before the threshold
        // leaves no press and gives no cue: the page is told, or it could
        // not tell the press from a tap.
        startsAtTouchDown = true
        heard = []
        holdEvents = []
        haptics = []
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertTrue(capture.followsPress)
        // Prepared; then its time comes, and the start fails.
        audio.answer()
        XCTAssertTrue(startEarly())
        audio.answer()
        XCTAssertFalse(capture.followsPress)
        XCTAssertNil(capture.currentTake)
        XCTAssertEqual(holdEvents.count, 1)
        XCTAssertEqual(holdEvents.first?["phase"] as? String, "failed")
        XCTAssertEqual(holdEvents.first?["surface"] as? String, "composer")
        XCTAssertEqual(holdEvents.first?["step"] as? String, "engine:1")
        XCTAssertFalse(fire(NativeHoldCapture.defaultHoldSeconds))
        XCTAssertEqual(haptics, ["prepare"])
        drain()
        XCTAssertTrue(heard.isEmpty)
    }

    /// A finger lifted just before the threshold while the main thread was
    /// busy: the hold's timer can run before the touch's end is handled.
    /// By the touch's own times it was a tap, and its audio is a tap's.
    func testATouchShorterThanTheThresholdIsATapEvenWhenItsEndIsHandledLate() throws {
        startsAtTouchDown = true
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)

        capture.touchDown(at: Self.onComposer, in: webView, timestamp: 10)
        XCTAssertTrue(startEarly())
        audio.onPCM?(Data([1, 0]))
        clock = 230
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        let take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        XCTAssertEqual(capture.currentTake, take)
        // The touch ended at 190 ms; its end is handled after the timer.
        capture.touchEnded(in: webView, timestamp: 10.19)
        XCTAssertNil(capture.currentTake)
        XCTAssertFalse(capture.followsPress)
        XCTAssertEqual(audio.calls, ["arm", "begin", "stop"])
        assertGone(capture.adopt(take: take, webView: webView))
        audio.onPCM?(Data([2, 0]))
        drain()
        XCTAssertTrue(heard.isEmpty)
        // Counted as the tap it was, by its own length.
        XCTAssertEqual(taps, ["190"])
        XCTAssertTrue(notes.isEmpty)

        // Past the threshold, a hold: the release is only noted.
        clock = 1_000
        capture.touchDown(at: Self.onComposer, in: webView, timestamp: 20)
        clock = 1_200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        let held = try XCTUnwrap(holdEvents.last?["take"] as? String)
        capture.touchEnded(in: webView, timestamp: 20.25)
        XCTAssertEqual(capture.currentTake, held)
        // And one its page has taken is the page's, whatever its length.
        capture.stop(take: held)
        drain()
        clock = 2_000
        capture.touchDown(at: Self.onComposer, in: webView, timestamp: 30)
        clock = 2_200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        let taken = try XCTUnwrap(holdEvents.last?["take"] as? String)
        _ = try capture.adopt(take: taken, webView: webView).get()
        capture.touchEnded(in: webView, timestamp: 30.1)
        XCTAssertEqual(capture.currentTake, taken)
        capture.stop(take: taken)
        drain()
    }

    /// The page's calls count in the order it made them: a list is applied
    /// only while it is still its WebView's last call, in the same document.
    func testAListOvertakenByALaterCallOrItsDocumentGoingIsNotApplied() {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let other = WKWebView(frame: .zero)

        let first = capture.surfacesRequested(by: webView)
        XCTAssertTrue(capture.isLatestSurfacesRequest(first, of: webView))
        XCTAssertFalse(capture.isLatestSurfacesRequest(first, of: other))
        let second = capture.surfacesRequested(by: webView)
        XCTAssertFalse(capture.isLatestSurfacesRequest(first, of: webView))
        XCTAssertTrue(capture.isLatestSurfacesRequest(second, of: webView))
        // Another WebView's calls are its own.
        _ = capture.surfacesRequested(by: other)
        XCTAssertTrue(capture.isLatestSurfacesRequest(second, of: webView))
        // Its document went (a navigation, a reload).
        capture.stop(webView: webView)
        XCTAssertFalse(capture.isLatestSurfacesRequest(second, of: webView))
    }

    /// A hold's input stops on its own queue, a moment after the take ends:
    /// what it sends until then is the take's, and `ended` comes after it.
    func testATakesLastAudioArrivesBeforeItsEndWhenTheInputStopsLater() throws {
        let audio = FakeAudio()
        audio.holdsStop = true
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()
        audio.onPCM?(Data([1, 0]))
        XCTAssertEqual(heard, [.pcm(Data([1, 0]))])

        capture.stop(take: take)
        XCTAssertNil(capture.currentTake)
        // The main queue's next turn comes before the input has stopped.
        drain()
        audio.onPCM?(Data([2, 0]))
        drain()
        XCTAssertEqual(heard, [.pcm(Data([1, 0]))])

        audio.finishStop()
        drain()
        XCTAssertEqual(heard, [.pcm(Data([1, 0])), .pcm(Data([2, 0])), .ended(reason: nil)])
        // Nothing after its end.
        audio.onPCM?(Data([3, 0]))
        drain()
        XCTAssertEqual(heard.count, 3)

        // An untaken hold's is dropped all the same.
        heard = []
        let untaken = try hold(capture, in: webView)
        audio.onPCM?(Data([4, 0]))
        capture.reject(take: untaken, webView: webView)
        audio.onPCM?(Data([5, 0]))
        audio.finishStop()
        drain()
        XCTAssertTrue(heard.isEmpty)
    }

    /// Adopted before any audio (the usual order: the page answers within a
    /// few tens of ms), the first audio still goes to the page at once.
    func testTheFirstAudioGoesAtOnceWhenThePageTookTheHoldBeforeIt() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()
        XCTAssertTrue(heard.isEmpty)
        audio.onPCM?(Data([1, 0]))
        XCTAssertEqual(heard, [.pcm(Data([1, 0]))])
        audio.onPCM?(Data([2, 0]))
        XCTAssertEqual(heard, [.pcm(Data([1, 0]))])
        capture.stop(take: take)
        drain()
    }

    /// The page takes a surface back while a finger is on it and not yet a
    /// hold: that press is no longer followed, and gets no cue.
    func testAPressOnASurfaceThePageTakesBackIsNoLongerFollowed() {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        capture.touchDown(at: Self.onComposer, in: webView)
        // Named again as it is: still followed.
        XCTAssertTrue(capture.setSurfaces([Self.composer], for: webView))
        XCTAssertTrue(capture.followsPress)
        // Moved from under the finger, or gone.
        XCTAssertTrue(capture.setSurfaces(
            [.init(id: "composer", rect: CGRect(x: 0, y: 400, width: 390, height: 60))], for: webView
        ))
        XCTAssertFalse(capture.followsPress)
        XCTAssertEqual(audio.calls, ["arm", "disarm"])
        XCTAssertFalse(fire(NativeHoldCapture.defaultHoldSeconds))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertTrue(holdEvents.isEmpty)
        XCTAssertEqual(notes.count, 1)
        XCTAssertTrue(try XCTUnwrap(notes.last).hasSuffix("end=withdrawn"), notes.last ?? "")

        XCTAssertTrue(capture.setSurfaces([Self.composer], for: webView))
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertTrue(capture.setSurfaces([], for: webView))
        XCTAssertFalse(capture.followsPress)
    }

    /// The tap that focuses the composer: the page takes the press for
    /// itself, so the App is not told of the lift, and the page takes the
    /// focused composer back from its list before the App learns the finger
    /// has gone. Asked, the touch says it lifted: the press is counted as
    /// the tap it was, with its own length, whether the microphone was
    /// started for it, and what each judged time would have done.
    func testATapThatFocusesTheComposerIsCountedAsATap() {
        for early in [false, true] {
            startsAtTouchDown = early
            let audio = FakeAudio()
            let (capture, webView) = makeHoldCapture(audio)
            taps = []
            tapRecords = []
            notes = []
            clock = 0
            var lifted: TimeInterval?
            capture.touchDown(
                at: Self.onComposer, in: webView, timestamp: 50,
                touch: { .init(liftedAt: lifted, point: Self.onComposer) }
            )
            // At 50 ms the finger is down: where the input may start then, it starts.
            XCTAssertEqual(startEarly(), early, "\(early)")
            // A 120 ms tap; nothing tells the App, and the page takes the surface back.
            lifted = 50.12
            clock = 160
            XCTAssertTrue(capture.setSurfaces([], for: webView), "\(early)")
            XCTAssertFalse(capture.followsPress, "\(early)")
            XCTAssertNil(capture.currentTake, "\(early)")
            XCTAssertEqual(audio.calls, early ? ["arm", "begin", "stop"] : ["arm", "disarm"], "\(early)")
            XCTAssertEqual(taps, ["120"], "\(early)")
            XCTAssertEqual(tapRecords.map(\.opened), [early], "\(early)")
            // Prepared at once (the fake answers at touch-down): a 120 ms tap lasts as long as every judged time.
            XCTAssertEqual(tapRecords.first?.wouldOpen, [50: true, 80: true, 100: true, 120: true], "\(early)")
            XCTAssertTrue(notes.isEmpty, "\(early): \(notes)")
            capture.stop(webView: webView)
            drain()
        }
    }

    /// The tap that focuses the composer on a phone: by the time the page
    /// takes the composer back (the keyboard has come up), UIKit has let its
    /// touch go. It lifted before now, at a time not known: it is counted as
    /// a tap, with the most it can have lasted, whether the microphone was
    /// started for it, and for which thresholds it surely ended first.
    func testATapWhoseTouchWasGoneWhenItWasTakenBackIsCountedWithItsBound() {
        for early in [false, true] {
            startsAtTouchDown = early
            let audio = FakeAudio()
            let (capture, webView) = makeHoldCapture(audio)
            taps = []
            tapRecords = []
            notes = []
            clock = 0
            var gone = false
            capture.touchDown(
                at: Self.onComposer, in: webView, timestamp: 50,
                touch: { gone ? .init(liftedAt: 50.4, point: nil, gone: true) : .init(liftedAt: nil, point: Self.onComposer) }
            )
            // Prepared at once (the fake answers at touch-down); where it may, it starts at 50 ms.
            XCTAssertEqual(startEarly(), early, "\(early)")
            gone = true
            clock = 90
            XCTAssertTrue(capture.setSurfaces([], for: webView), "\(early)")
            XCTAssertFalse(capture.followsPress, "\(early)")
            XCTAssertNil(capture.currentTake, "\(early)")
            XCTAssertEqual(audio.calls, early ? ["arm", "begin", "stop"] : ["arm", "disarm"], "\(early)")
            XCTAssertTrue(notes.isEmpty, "\(early): \(notes)")
            let tap = tapRecords.first
            XCTAssertEqual(tapRecords.count, 1, "\(early)")
            XCTAssertEqual(tap?.ms, 90, "\(early)")
            XCTAssertEqual(tap?.lengthUnknown, true, "\(early)")
            XCTAssertEqual(tap?.opened, early, "\(early)")
            XCTAssertEqual(tap?.wouldOpen, [:], "\(early)")
            // At most 90 ms down: it surely ended before 100 and 120, not surely before 50 or 80.
            XCTAssertEqual(tap?.surelyClosed, [50: false, 80: false, 100: true, 120: true], "\(early)")
            capture.stop(webView: webView)
            drain()
        }

        // Preparing had not answered when it was taken back: no threshold could have opened it.
        startsAtTouchDown = true
        let audio = FakeAudio()
        audio.holdsAnswers = true
        let (capture, webView) = makeHoldCapture(audio)
        tapRecords = []
        clock = 0
        capture.touchDown(
            at: Self.onComposer, in: webView, timestamp: 50,
            touch: { .init(liftedAt: 50.4, point: nil, gone: true) }
        )
        clock = 300
        XCTAssertTrue(capture.setSurfaces([], for: webView))
        XCTAssertEqual(tapRecords.first?.surelyClosed, [50: true, 80: true, 100: true, 120: true])
        XCTAssertEqual(tapRecords.first?.opened, false)
        capture.stop(webView: webView)
        audio.answer()
        drain()
    }

    /// The same when the start's look at the finger, or the cue's, finds its
    /// touch already gone: counted with the bound of that moment, not as a
    /// tap as long as the time of asking.
    func testATapWhoseTouchWasGoneAtTheStartOrTheCueIsCountedWithItsBound() {
        // At the start, 50 ms in.
        startsAtTouchDown = true
        var audio = FakeAudio()
        var (capture, webView) = makeHoldCapture(audio)
        tapRecords = []
        clock = 0
        capture.touchDown(at: Self.onComposer, in: webView, timestamp: 50, touch: { .init(liftedAt: 51, point: nil, gone: true) })
        clock = 50
        XCTAssertTrue(startEarly())
        XCTAssertEqual(audio.calls, ["arm", "disarm"])
        XCTAssertEqual(tapRecords.map(\.ms), [50])
        XCTAssertEqual(tapRecords.first?.lengthUnknown, true)
        XCTAssertEqual(tapRecords.first?.wouldOpen, [:])
        XCTAssertEqual(tapRecords.first?.surelyClosed, [50: false, 80: true, 100: true, 120: true])
        capture.stop(webView: webView)

        // At the cue, 200 ms in: it may have been down long enough for any threshold.
        startsAtTouchDown = false
        audio = FakeAudio()
        (capture, webView) = makeHoldCapture(audio)
        tapRecords = []
        clock = 0
        capture.touchDown(at: Self.onComposer, in: webView, timestamp: 50, touch: { .init(liftedAt: 51, point: nil, gone: true) })
        clock = 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        XCTAssertTrue(holdEvents.isEmpty)
        XCTAssertEqual(tapRecords.map(\.ms), [200])
        XCTAssertEqual(tapRecords.first?.lengthUnknown, true)
        XCTAssertEqual(tapRecords.first?.surelyClosed, [50: false, 80: false, 100: false, 120: false])
        capture.stop(webView: webView)
    }

    /// Such taps are in their bound's bucket and in no `w…` count, counted
    /// apart (`lost`, `c…`). The line a page reads leaves those names out: a
    /// page from before them refuses a line with a name it does not know.
    func testTapsOfUnknownLengthAreCountedApartAndOldPagesStillReadTheCounts() throws {
        var lost = NativeHoldCapture.Tap(ms: 90, moved: false, opened: true, lengthUnknown: true)
        lost.surelyClosed = [50: false, 80: false, 100: true, 120: true]
        var counts = NativeHoldTaps.adding(lost, to: [:])
        var known = NativeHoldCapture.Tap(ms: 60, moved: false)
        known.wouldOpen = [50: true, 80: false, 100: false, 120: false]
        counts = NativeHoldTaps.adding(known, to: counts)
        let line = try XCTUnwrap(NativeHoldTaps.line(for: counts))
        XCTAssertEqual(line, "hold taps 50:1 75:1 open=1 w50=1 lost=1 c100=1 c120=1")
        XCTAssertEqual(NativeHoldTaps.counts(in: line), counts)
        XCTAssertEqual(NativeHoldTaps.line(for: counts, lengths: false), "hold taps 50:1 75:1 open=1 w50=1")
        XCTAssertEqual(NativeHoldTaps.lostLine(for: counts), "lost=1 c50=0 c80=0 c100=1 c120=1")
        XCTAssertNil(NativeHoldTaps.lostLine(for: NativeHoldTaps.adding(known, to: [:])))

        // A hold's timings carry both.
        tapsTotal = "50:1 75:1 open=1 w50=1"
        tapsLost = "lost=1 c50=0 c80=0 c100=1 c120=1"
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()
        capture.stop(take: take)
        drain()
        let timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["taps"] as? String, "50:1 75:1 open=1 w50=1")
        XCTAssertEqual(timings["tapsLost"] as? String, "lost=1 c50=0 c80=0 c100=1 c120=1")
    }

    /// A press the page takes back while the finger is still down is not a
    /// tap: it stays a line of its own, and counts nothing.
    func testAPressWithdrawnWithTheFingerStillDownIsNotATap() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        capture.touchDown(
            at: Self.onComposer, in: webView, timestamp: 50,
            touch: { .init(liftedAt: nil, point: Self.onComposer) }
        )
        clock = 120
        XCTAssertTrue(capture.setSurfaces([], for: webView))
        XCTAssertFalse(capture.followsPress)
        XCTAssertTrue(taps.isEmpty)
        XCTAssertEqual(notes.count, 1)
        XCTAssertTrue(try XCTUnwrap(notes.last).hasSuffix("end=withdrawn"), notes.last ?? "")
    }

    /// One WebView's surfaces at a time, and only for a WebView whose
    /// touches the App sees.
    func testSurfacesBelongToTheWebViewThatNamedThem() {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let popup = WKWebView(frame: .zero)

        // Not watched: refused, and the first one's surfaces stand.
        XCTAssertFalse(capture.setSurfaces([Self.composer], for: popup))
        // Another WebView cannot take them back.
        XCTAssertTrue(capture.setSurfaces([], for: popup))
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertTrue(capture.followsPress)

        // A watched WebView's own list replaces it, and ends that press.
        let second = WKWebView(frame: .zero)
        capture.watch(second)
        XCTAssertTrue(capture.setSurfaces([Self.composer], for: second))
        XCTAssertFalse(capture.followsPress)
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertFalse(capture.followsPress)
        capture.touchDown(at: Self.onComposer, in: second)
        XCTAssertTrue(capture.followsPress)
        capture.touchEnded(in: second)
    }

    func testOnlyItsOwnWebViewTakesOrRefusesAHold() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let other = WKWebView(frame: .zero)
        let take = try hold(capture, in: webView)
        audio.onPCM?(Data([1, 0]))

        assertGone(capture.adopt(take: take, webView: other))
        capture.reject(take: take, webView: other)
        XCTAssertEqual(capture.currentTake, take)
        _ = try capture.adopt(take: take, webView: webView).get()
        XCTAssertEqual(heard, [.pcm(Data([1, 0]))])
        capture.stop(take: take)
        drain()
    }

    /// After the cue a finger's slides are the page's: it sees them on every
    /// surface and gives their haptics. The App gives none, and a slide
    /// does not end the take.
    func testAfterTheCueTheFingersSlidesAreThePages() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        haptics = []
        for up: CGFloat in [81, 60, 120, 0] {
            capture.touchMoved(to: CGPoint(x: Self.onComposer.x, y: Self.onComposer.y - up), in: webView)
        }
        XCTAssertEqual(haptics, [])
        XCTAssertEqual(capture.currentTake, take)
        capture.stop(take: take)
        drain()
    }

    /// The page's hold threshold is the App's: one number, named with the
    /// surfaces.
    func testTheHoldThresholdIsTheOneThePageNames() throws {
        XCTAssertEqual(NativeHoldCapture.holdMs(from: 250), 250)
        // At most half a second: the privacy policy calls what a touch that
        // is not a hold records "that fraction of a second".
        XCTAssertEqual(NativeHoldCapture.holdMsRange, 100...500)
        XCTAssertEqual(NativeHoldCapture.holdMs(from: 100), 100)
        XCTAssertEqual(NativeHoldCapture.holdMs(from: 500), 500)
        XCTAssertTrue(NativeHoldCapture.holdMsRange.contains(Int((NativeHoldCapture.defaultHoldSeconds * 1000).rounded())))
        let invalid: [Any?] = [nil, 99, 501, 1000, 250.5, true, "250"]
        for value in invalid {
            XCTAssertNil(NativeHoldCapture.holdMs(from: value), String(describing: value))
        }
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertEqual(timers.last?.delay, 0.2)
        capture.touchEnded(in: webView)

        XCTAssertTrue(capture.setSurfaces([Self.composer], holdMs: 250, for: webView))
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertEqual(timers.last?.delay, 0.25)
        clock = 250
        XCTAssertTrue(fire(0.25))
        let take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        let timings = try capture.adopt(take: take, webView: webView).get()
        XCTAssertEqual(timings["holdMs"] as? Int, 250)
        XCTAssertEqual(timings["recognisedAt"] as? Int, 250)
        // Prepared at touch-down and started at recognition.
        XCTAssertEqual(timings["liveQuiet"] as? Int, 250)
        capture.stop(take: take)
        drain()

        // A list that names none is timed with the default again.
        XCTAssertTrue(capture.setSurfaces([Self.composer], for: webView))
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertEqual(timers.last?.delay, 0.2)
        capture.touchEnded(in: webView)
    }

    /// Touches on a surface that were not holds are counted by how long
    /// they lasted, in 25 ms steps, and those that moved away apart.
    func testTapsAreCountedByDurationToJudgeTheThreshold() {
        var counts: [String: Int] = [:]
        for (ms, moved) in [(0, false), (24, false), (25, false), (120, false), (124, false), (199, false), (5_000, false), (60, true), (130, true)] {
            counts = NativeHoldTaps.adding(ms: ms, moved: moved, to: counts)
        }
        XCTAssertEqual(counts, ["0": 2, "25": 1, "100": 2, "175": 1, "975": 1, "moved": 2])
        let line = NativeHoldTaps.line(for: counts)
        XCTAssertEqual(line, "hold taps 0:2 25:1 100:2 175:1 975:1 moved=2")
        XCTAssertNil(NativeHoldTaps.line(for: [:]))
        XCTAssertEqual(NativeHoldTaps.counts(in: line ?? ""), counts)
        XCTAssertNil(NativeHoldTaps.counts(in: "hold quiet Speaker rec=200"))
        // What a message carried is taken off; touches counted since stay.
        XCTAssertEqual(
            NativeHoldTaps.removing(["0": 2, "100": 1, "moved": 2], from: counts),
            ["25": 1, "100": 1, "175": 1, "975": 1]
        )
    }

    /// The invariant: a touch whose lift happened before the threshold, by
    /// the touch's own times, never gets the cue (no haptic, no word to the
    /// page) and never keeps the microphone, however late the App hears of
    /// the lift. On a busy main thread the threshold's timer runs while the
    /// lift still waits to be handled (TestFlight 50.1 gave the cue then).
    func testATapWhoseLiftIsHeardLateGetsNoCueAndKeepsNoMicrophone() {
        for early in [true, false] {
            startsAtTouchDown = early
            let audio = FakeAudio()
            let (capture, webView) = makeHoldCapture(audio)
            haptics = []
            holdEvents = []
            heard = []
            taps = []
            tapRecords = []
            notes = []
            clock = 0

            // A tap of 80 ms. The main thread is busy for a second from its touch-down.
            capture.touchDown(at: Self.onComposer, in: webView, timestamp: 50)
            clock = 1_000
            // The timers, late, run before the lift is handled: the start
            // waits for the App to have heard the touches, as the cue does.
            XCTAssertEqual(startEarly(touchesHeard: false), early, "\(early)")
            XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds, touchesHeard: false), "\(early)")
            XCTAssertEqual(haptics, ["prepare"], "\(early)")
            XCTAssertTrue(holdEvents.isEmpty, "\(early)")
            // No start without the finger seen down: the microphone is not opened.
            XCTAssertEqual(audio.calls, ["arm"], "\(early)")

            // The lift is handled: a tap, with what a tap leaves.
            capture.touchEnded(in: webView, timestamp: 50.08)
            XCTAssertFalse(capture.followsPress, "\(early)")
            XCTAssertNil(capture.currentTake, "\(early)")
            XCTAssertEqual(audio.calls, ["arm", "disarm"], "\(early)")
            XCTAssertEqual(tapRecords.map(\.opened), [false], "\(early)")
            // Nothing more once the App has caught up, and nothing later.
            hearTouches()
            audio.onPCM?(Data([2, 0]))
            drain()
            XCTAssertFalse(fire(NativeHoldCapture.adoptionWait), "\(early)")
            XCTAssertEqual(haptics, ["prepare"], "\(early)")
            XCTAssertTrue(holdEvents.isEmpty, "\(early)")
            XCTAssertTrue(heard.isEmpty, "\(early)")
            // Counted as the tap it was, by its own length, not by when it was heard.
            XCTAssertEqual(taps, ["80"], "\(early)")
            XCTAssertTrue(notes.isEmpty, "\(early)")
            capture.stop(webView: webView)
        }
    }

    /// On a surface whose page took the press for itself, UIKit does not tell
    /// the App that the finger lifted (it resets the observer, later). The
    /// touch itself is asked before the cue: lifted, it was a tap.
    func testATapTheAppWasNeverToldOfGetsNoCueAndKeepsNoMicrophone() {
        for early in [true, false] {
            startsAtTouchDown = early
            let audio = FakeAudio()
            let (capture, webView) = makeHoldCapture(audio)
            haptics = []
            holdEvents = []
            heard = []
            taps = []
            notes = []
            clock = 0
            var lifted: TimeInterval?

            capture.touchDown(
                at: Self.onComposer, in: webView, timestamp: 50,
                touch: { .init(liftedAt: lifted, point: Self.onComposer) }
            )
            // At 50 ms the finger is down: the input starts where it may.
            XCTAssertEqual(startEarly(), early, "\(early)")
            audio.onPCM?(Data([1, 0]))
            // The finger lifts after 70 ms; nothing tells the App.
            lifted = 50.07
            clock = 500
            XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds), "\(early)")
            XCTAssertFalse(capture.followsPress, "\(early)")
            XCTAssertNil(capture.currentTake, "\(early)")
            XCTAssertEqual(haptics, ["prepare"], "\(early)")
            XCTAssertTrue(holdEvents.isEmpty, "\(early)")
            XCTAssertEqual(audio.calls, early ? ["arm", "begin", "stop"] : ["arm", "disarm"], "\(early)")
            audio.onPCM?(Data([2, 0]))
            drain()
            XCTAssertTrue(heard.isEmpty, "\(early)")
            XCTAssertEqual(taps, ["70"], "\(early)")
            XCTAssertTrue(notes.isEmpty, "\(early)")
            // UIKit's late word of the lift finds nothing left to end.
            capture.touchEnded(in: webView, timestamp: 50.07)
            XCTAssertEqual(taps, ["70"], "\(early)")
            capture.stop(webView: webView)
        }
    }

    /// Nor is the App told of the finger's moves there. A finger still down
    /// at the threshold but away from where it came down is a drag, which
    /// the page has already given back: no cue.
    func testADragTheAppWasNeverToldOfGetsNoCue() {
        for early in [true, false] {
            startsAtTouchDown = early
            let audio = FakeAudio()
            let (capture, webView) = makeHoldCapture(audio)
            haptics = []
            holdEvents = []
            taps = []
            clock = 0
            var point = Self.onComposer

            capture.touchDown(at: Self.onComposer, in: webView, timestamp: 50, touch: { .init(liftedAt: nil, point: point) })
            // At 50 ms the finger is where it came down: the input starts where it may.
            XCTAssertEqual(startEarly(), early, "\(early)")
            // The finger moves 40 pt, past the slop, with no word of a move to the App.
            point = CGPoint(x: Self.onComposer.x + 40, y: Self.onComposer.y)
            clock = 200
            XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds), "\(early)")
            XCTAssertFalse(capture.followsPress, "\(early)")
            XCTAssertNil(capture.currentTake, "\(early)")
            XCTAssertEqual(haptics, ["prepare"], "\(early)")
            XCTAssertTrue(holdEvents.isEmpty, "\(early)")
            XCTAssertEqual(audio.calls, early ? ["arm", "begin", "stop"] : ["arm", "disarm"], "\(early)")
            XCTAssertEqual(taps, ["200 moved"], "\(early)")
            capture.stop(webView: webView)
            drain()
        }
    }

    /// The same wait gives a finger still down its cue: at once on an idle
    /// main thread, and as soon as a busy one has caught up.
    func testAHoldGetsItsCueOnceTheTouchesThatArrivedAreHandled() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        // Its touch, asked, says the finger is down, within the slop of where it came down.
        capture.touchDown(
            at: Self.onComposer, in: webView, timestamp: 50,
            touch: { .init(liftedAt: nil, point: CGPoint(x: Self.onComposer.x + 4, y: Self.onComposer.y)) }
        )
        clock = 450
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds, touchesHeard: false))
        XCTAssertEqual(haptics, ["prepare"])
        // A move that had been waiting, within the slop: still a press.
        capture.touchMoved(to: CGPoint(x: 100, y: 724), in: webView)
        hearTouches()
        XCTAssertEqual(haptics, ["prepare"])
        let take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        XCTAssertEqual(holdEvents.last?["phase"] as? String, "recognised")
        // When the hold was recognised, by the App's clock: the main thread's lateness shows.
        XCTAssertEqual(try capture.adopt(take: take, webView: webView).get()["recognisedAt"] as? Int, 450)
        audio.onPCM?(Data([1, 0]))
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        // Asked once: catching up again gives nothing more.
        hearTouches()
        XCTAssertEqual(haptics, ["prepare", "fire"])
        capture.stop(take: take)
        drain()
    }

    /// The App's own wait (the main run loop about to rest): it ends at once
    /// on an idle main thread, and a cancelled one never runs.
    func testTheWaitForTouchesEndsOnAnIdleMainThreadAndCanBeCancelled() async {
        var cancelledRan = false
        let cancel = NativeHoldCapture.whenTouchesAreHeard { cancelledRan = true }
        cancel()
        let idle = expectation(description: "the main thread has handled what reached it")
        _ = NativeHoldCapture.whenTouchesAreHeard { idle.fulfill() }
        await fulfillment(of: [idle], timeout: 5)
        XCTAssertFalse(cancelledRan)
    }

    /// Whatever ends a press between its threshold and its cue ends the wait
    /// for the cue too.
    func testAPressThatEndsWhileItsCueWaitsGetsNone() {
        let enders: [(String, (NativeHoldCapture, WKWebView) -> Void)] = [
            ("moved", { capture, webView in capture.touchMoved(to: CGPoint(x: 100, y: 760), in: webView) }),
            ("withdrawn", { capture, webView in _ = capture.setSurfaces([], for: webView) }),
            ("inactive", { capture, _ in capture.appWillResignActive() }),
            ("action_button", { capture, _ in capture.yieldToActionButton() }),
            ("replaced", { capture, webView in _ = capture.start(take: "own", webView: webView) { _ in } }),
        ]
        for early in [true, false] {
            for (name, end) in enders {
                startsAtTouchDown = early
                let audio = FakeAudio()
                let (capture, webView) = makeHoldCapture(audio)
                haptics = []
                holdEvents = []
                capture.touchDown(at: Self.onComposer, in: webView)
                clock += 400
                XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds, touchesHeard: false), "\(name) \(early)")
                end(capture, webView)
                hearTouches()
                XCTAssertFalse(capture.followsPress, "\(name) \(early)")
                XCTAssertEqual(haptics, ["prepare"], "\(name) \(early)")
                XCTAssertTrue(holdEvents.isEmpty, "\(name) \(early)")
                capture.stop(webView: webView)
                drain()
            }
        }
    }

    func testAPressThatMovesOrIsNotOnASurfaceIsNotAHold() {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)

        // Off the surface, or in a WebView that registered none.
        capture.touchDown(at: CGPoint(x: 100, y: 300), in: webView)
        capture.touchDown(at: Self.onComposer, in: WKWebView(frame: .zero))
        XCTAssertFalse(capture.followsPress)

        // Within the slop it stays a press; past it, it is a scroll.
        capture.touchDown(at: Self.onComposer, in: webView)
        capture.touchMoved(to: CGPoint(x: 100, y: 729), in: webView)
        XCTAssertTrue(capture.followsPress)
        capture.touchMoved(to: CGPoint(x: 100, y: 731), in: webView)
        XCTAssertFalse(capture.followsPress)
        XCTAssertEqual(audio.calls, ["arm", "disarm"])
        XCTAssertEqual(taps, ["0 moved"])
        XCTAssertFalse(fire(NativeHoldCapture.defaultHoldSeconds))
        XCTAssertEqual(haptics, ["prepare"])

        // A second finger while one is followed is not a press of its own.
        capture.touchDown(at: Self.onComposer, in: webView)
        capture.touchDown(at: CGPoint(x: 200, y: 720), in: webView)
        XCTAssertEqual(audio.calls, ["arm", "disarm", "arm"])
        capture.touchEnded(in: webView)

        // The page took its surfaces back.
        capture.setSurfaces([], for: webView)
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertFalse(capture.followsPress)
    }

    func testNoPressIsFollowedWithoutThePermissionInTheBackgroundOrUnderAnActionButtonTake() {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)

        audio.permissionGranted = false
        capture.touchDown(at: Self.onComposer, in: webView)
        audio.permissionGranted = true
        inBackground = true
        capture.touchDown(at: Self.onComposer, in: webView)
        inBackground = false
        VoiceCaptureAudioState.active = true
        capture.touchDown(at: Self.onComposer, in: webView)
        VoiceCaptureAudioState.active = false
        XCTAssertFalse(capture.followsPress)
        XCTAssertEqual(audio.calls, [])

        // An Action Button take ends a press that was only prepared.
        capture.touchDown(at: Self.onComposer, in: webView)
        capture.yieldToActionButton()
        XCTAssertFalse(capture.followsPress)
        XCTAssertEqual(audio.calls, ["arm", "disarm"])
        XCTAssertFalse(fire(NativeHoldCapture.defaultHoldSeconds))
    }

    /// The variant behind the switch: the input starts at touch-down, and a
    /// touch that is not a hold drops what it recorded in the App.
    func testStartingAtTouchDownDropsATapsAudioAndKeepsAHolds() throws {
        startsAtTouchDown = true
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)

        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertEqual(audio.calls, ["arm"])
        XCTAssertTrue(startEarly())
        XCTAssertEqual(audio.calls, ["arm", "begin"])
        audio.onPCM?(Data([9, 0]))
        clock = 90
        capture.touchEnded(in: webView)
        drain()
        XCTAssertEqual(audio.calls, ["arm", "begin", "stop"])
        XCTAssertTrue(heard.isEmpty)
        XCTAssertTrue(holdEvents.isEmpty)
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(taps, ["90"])
        XCTAssertTrue(notes.isEmpty)

        clock = 1_000
        capture.touchDown(at: Self.onComposer, in: webView)
        clock = 1_050
        XCTAssertTrue(startEarly())
        audio.onPCM?(Data([1, 0]))
        clock = 1_200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        let take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        let timings = try capture.adopt(take: take, webView: webView).get()
        // What was said before the cue is the take's.
        XCTAssertEqual(heard, [.pcm(Data([1, 0]))])
        XCTAssertEqual(timings["variant"] as? String, "early")
        XCTAssertEqual(timings["startAfterMs"] as? Int, 50)
        XCTAssertEqual(timings["armedAt"] as? Int, 0)
        XCTAssertEqual(timings["beginAt"] as? Int, 50)
        XCTAssertEqual(timings["liveAt"] as? Int, 50)
        XCTAssertEqual(timings["cueToLive"] as? Int, -150)
        // Had it started at touch-down with no wait: its own set-up and start (7 + 12 + 3 + 5).
        XCTAssertEqual(timings["liveEarly"] as? Int, 27)
        XCTAssertEqual(timings["liveQuiet"] as? Int, 205)
        capture.stop(take: take)
        drain()
        XCTAssertTrue(try XCTUnwrap(notes.last).hasPrefix("hold early Speaker "), notes.last ?? "")
    }

    /// Starting at touch-down is the default; the switch for starting at
    /// recognition is off, and only an internal build can turn it on.
    func testTheSwitchForStartingAtRecognitionIsOffAndForInternalBuildsOnly() throws {
        let suite = "NativeHoldQuietSwitch.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let on = try XCTUnwrap(URL(string: "avibe-diagnostics://voice/hold-quiet?on=1"))
        let off = try XCTUnwrap(URL(string: "avibe-diagnostics://voice/hold-quiet?on=0"))

        XCTAssertFalse(NativeHoldQuietSwitch.isOn(in: defaults, internalBuild: true))
        XCTAssertFalse(NativeHoldQuietSwitch.handle(on, allowed: false, defaults: defaults))
        XCTAssertFalse(NativeHoldQuietSwitch.isOn(in: defaults, internalBuild: true))
        XCTAssertTrue(NativeHoldQuietSwitch.handle(on, allowed: true, defaults: defaults))
        XCTAssertTrue(NativeHoldQuietSwitch.isOn(in: defaults, internalBuild: true))
        // An App Store build ignores what a TestFlight build had set.
        XCTAssertFalse(NativeHoldQuietSwitch.isOn(in: defaults, internalBuild: false))
        XCTAssertTrue(NativeHoldQuietSwitch.handle(off, allowed: true, defaults: defaults))
        XCTAssertFalse(NativeHoldQuietSwitch.isOn(in: defaults, internalBuild: true))
        XCTAssertFalse(NativeHoldQuietSwitch.handle(
            try XCTUnwrap(URL(string: "avibe-diagnostics://voice/end-after-background?on=1")),
            allowed: true, defaults: defaults
        ))
    }

    /// A page of an older Avibe starts its take itself: that still works,
    /// and its timings are kept on the phone (it drops them).
    func testAPagesOwnStartKeepsItsTimingsOnThePhone() throws {
        let audio = FakeAudio()
        audio.otherAudioPlaying = true
        let capture = makeCapture(audio)
        _ = try capture.start(take: "take-1", webView: nil) { _ in }.get()
        XCTAssertEqual(notes, ["hold page Speaker cat=7 act=12 eng=34 other=1"])
        XCTAssertEqual(audio.settles, 1)
        XCTAssertEqual(
            NativeHoldTimings.adding("x", to: (1...12).map(String.init)),
            (2...12).map(String.init) + ["x"]
        )
        XCTAssertEqual(NativeHoldTimings.removing(["a", "a"], from: ["a", "b", "a", "a"]), ["b", "a"])
    }

    func testTheSurfacesArgumentIsAShortListOfPlainRectangles() {
        let surface: [String: Any] = ["id": "composer", "x": 0, "y": 700.5, "width": 390, "height": 60]
        XCTAssertEqual(
            NativeHoldCapture.surfaces(from: [surface]),
            [.init(id: "composer", rect: CGRect(x: 0, y: 700.5, width: 390, height: 60))]
        )
        XCTAssertEqual(NativeHoldCapture.surfaces(from: [[String: Any]]()), [])
        // When a surface's input starts: at touch-down unless the page says
        // at recognition.
        let rect = CGRect(x: 0, y: 700.5, width: 390, height: 60)
        XCTAssertEqual(
            NativeHoldCapture.surfaces(from: [surface.merging(["start": "recognition"]) { _, new in new }]),
            [.init(id: "composer", rect: rect, startsAtRecognition: true)]
        )
        XCTAssertEqual(
            NativeHoldCapture.surfaces(from: [surface.merging(["start": "touch"]) { _, new in new }]),
            [.init(id: "composer", rect: rect, startsAtRecognition: false)]
        )
        XCTAssertEqual(NativeHoldCapture.surfaces(from: [surface])?.first?.startsAtRecognition, false)
        // The earliest the input may start, and whether anything is prepared before it.
        XCTAssertEqual(
            NativeHoldCapture.surfaces(from: [surface.merging(["startAfterMs": 80, "prepare": "start"]) { _, new in new }]),
            [.init(id: "composer", rect: rect, startAfterMs: 80, preparesAtStart: true)]
        )
        XCTAssertEqual(
            NativeHoldCapture.surfaces(from: [surface.merging(["startAfterMs": 0, "prepare": "touch", "start": "touch"]) { _, new in new }]),
            [.init(id: "composer", rect: rect, startAfterMs: 0)]
        )
        XCTAssertNil(NativeHoldCapture.surfaces(from: [surface])?.first?.startAfterMs)
        XCTAssertEqual(NativeHoldCapture.startAfterMs(from: 500), 500)
        for value in [-1, 501, 50.5, true, "50"] as [Any] {
            XCTAssertNil(NativeHoldCapture.startAfterMs(from: value), String(describing: value))
        }
        let invalid: [Any?] = [
            [surface.merging(["startAfterMs": 501]) { _, new in new }],
            [surface.merging(["startAfterMs": "50"]) { _, new in new }],
            [surface.merging(["startAfterMs": 50, "start": "recognition"]) { _, new in new }],
            [surface.merging(["prepare": "later"]) { _, new in new }],
            [surface.merging(["prepare": true]) { _, new in new }],
            [surface.merging(["startAfterMs": 50, "prepare": "touch", "start": "touch", "extra": 1]) { _, new in new }],
            [surface.merging(["start": "later"]) { _, new in new }],
            [surface.merging(["start": true]) { _, new in new }],
            [surface.merging(["start": 1]) { _, new in new }],
            [surface.merging(["start": "recognition", "extra": 1]) { _, new in new }],
            nil,
            "x",
            Array(repeating: surface, count: 9),
            [surface.merging(["width": 0]) { _, new in new }],
            [surface.merging(["x": Double.infinity]) { _, new in new }],
            [surface.merging(["y": true]) { _, new in new }],
            [surface.merging(["id": "not plain!"]) { _, new in new }],
            [surface.merging(["extra": 1]) { _, new in new }],
            [surface.filter { $0.key != "height" }],
        ]
        for value in invalid {
            XCTAssertNil(NativeHoldCapture.surfaces(from: value), String(describing: value))
        }
    }

    /// Only the selected instance's own document, in its main frame, names
    /// hold surfaces or takes a hold's take; a document that does not ask
    /// for voice consent gets none of its audio.
    func testOnlyTheInstancesOwnMainFrameNamesSurfacesAndTakesAHold() async throws {
        let marked = #"<!doctype html><meta name="avibe-voice-consent" content="1"><iframe id="child" srcdoc="<p>x</p>"></iframe>"#
        let surfaces = #"{surfaces: [{id: "composer", x: 0, y: 700, width: 390, height: 60}]}"#
        let script = """
            if (!window.avibeNative) return "forbidden";
            const code = async (method, params) => {
              try { await window.avibeNative.call(method, params); return "ok"; }
              catch (error) { return error.code === "failed" ? error.message : error.code; }
            };
            const subframe = await document.querySelector("#child")?.contentWindow.webkit
              ?.messageHandlers.avibeNative.postMessage({method: "voice.holdSurfaces", params: \(surfaces)});
            const codes = [
              await code("voice.holdSurfaces", \(surfaces)),
              await code("voice.holdSurfaces", {surfaces: [{id: "composer"}]}),
              await code("voice.holdSurfaces", {}),
              await code("voice.holdAdopt", {take: "nothing"}),
              await code("voice.holdReject", {take: "nothing"}),
              await code("voice.holdAdopt", {}),
              subframe?.error?.code ?? (subframe ? "ok" : "none"),
            ];
            if (codes.every((value) => value === "forbidden" || value === "none")) return "forbidden";
            return JSON.stringify(codes);
            """
        for (html, base, watched, expected) in [
            (marked, "https://instance-one.example/chat", true,
             #"["ok","invalid_argument","invalid_argument","gone","ok","invalid_argument","forbidden"]"#),
            // A document that does not ask for voice consent names no
            // surface: no touch there opens the microphone.
            ("<!doctype html><title>t</title>", "https://instance-one.example/chat", true,
             #"["consent","invalid_argument","invalid_argument","consent","ok","invalid_argument","none"]"#),
            // A WebView whose touches the App does not see (a popup).
            (marked, "https://instance-one.example/chat", false,
             #"["unwatched","invalid_argument","invalid_argument","gone","ok","invalid_argument","forbidden"]"#),
            (marked, "https://elsewhere.example/chat", true, "forbidden"),
        ] {
            let audio = FakeAudio()
            let capture = makeCapture(audio)
            let webView = WKWebView(
                frame: .zero,
                configuration: NativeBridgeConfiguration.make(
                    instanceOrigin: instance,
                    setOuterScrollLocked: { _, _ in false },
                    voiceCapture: capture
                )
            )
            if watched { capture.watch(webView) }
            let loader = FixtureDocumentLoadProbe()
            webView.navigationDelegate = loader
            try await loader.loadHTML(html, baseURL: URL(string: base)!, in: webView)
            let result = try await webView.callAsyncJavaScript(script, arguments: [:], in: nil, contentWorld: .page)
            XCTAssertEqual(result as? String, expected, base)
            // Only a surface that was taken makes the App follow a press.
            capture.touchDown(at: Self.onComposer, in: webView)
            XCTAssertEqual(capture.followsPress, expected.hasPrefix(#"["ok""#), "\(base) \(expected)")
            capture.touchEnded(in: webView)
        }
    }

    /// A list and then its withdrawal, sent one after the other: the list's
    /// consent answer comes back after the withdrawal was applied, and must
    /// not put the surface back.
    func testAWithdrawalSentRightAfterAListIsNotOvertakenByIt() async throws {
        let marked = #"<!doctype html><meta name="avibe-voice-consent" content="1"><title>t</title>"#
        let surfaces = #"{surfaces: [{id: "composer", x: 0, y: 700, width: 390, height: 60}]}"#
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        let webView = WKWebView(
            frame: .zero,
            configuration: NativeBridgeConfiguration.make(
                instanceOrigin: instance,
                setOuterScrollLocked: { _, _ in false },
                voiceCapture: capture
            )
        )
        capture.watch(webView)
        let loader = FixtureDocumentLoadProbe()
        webView.navigationDelegate = loader
        try await loader.loadHTML(marked, baseURL: URL(string: "https://instance-one.example/chat")!, in: webView)
        let result = try await webView.callAsyncJavaScript(
            """
            const code = (method, params) => window.avibeNative.call(method, params).then(
              () => "ok",
              (error) => (error.code === "failed" ? error.message : error.code),
            );
            const named = code("voice.holdSurfaces", \(surfaces));
            const withdrawn = code("voice.holdSurfaces", {surfaces: []});
            const codes = [await named, await withdrawn];
            // A threshold over half a second is refused, with its list.
            codes.push(await code("voice.holdSurfaces", {...\(surfaces), holdMs: 501}));
            codes.push(await code("voice.holdSurfaces", {...\(surfaces), holdMs: 500}));
            return JSON.stringify(codes);
            """,
            arguments: [:], in: nil, contentWorld: .page
        )
        XCTAssertEqual(result as? String, #"["superseded","ok","invalid_argument","ok"]"#)
        // The last call stands: a list named on its own is applied, with
        // its threshold.
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertTrue(capture.followsPress)
        XCTAssertEqual(timers.last?.delay, 0.5)
        capture.touchEnded(in: webView)

        let again = try await webView.callAsyncJavaScript(
            """
            const code = (method, params) => window.avibeNative.call(method, params).then(
              () => "ok",
              (error) => (error.code === "failed" ? error.message : error.code),
            );
            const named = code("voice.holdSurfaces", \(surfaces));
            const withdrawn = code("voice.holdSurfaces", {surfaces: []});
            return JSON.stringify([await named, await withdrawn]);
            """,
            arguments: [:], in: nil, contentWorld: .page
        )
        XCTAssertEqual(again as? String, #"["superseded","ok"]"#)
        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertFalse(capture.followsPress)
    }

    func testOnlyTheInstancesOwnDocumentReachesTheMicrophone() async throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        let marked = #"<!doctype html><meta name="avibe-voice-consent" content="1"><title>t</title>"#
        for (base, html, expected) in [
            ("https://elsewhere.example", marked, "forbidden"),
            // As WebKit's own microphone: a page that does not ask each account
            // first (an older Workbench, a Show Page on its own) gets none.
            ("https://instance-one.example", "<!doctype html><title>t</title>", "consent"),
            ("https://instance-one.example", marked, "ok"),
        ] {
            let webView = WKWebView(
                frame: .zero,
                configuration: NativeBridgeConfiguration.make(
                    instanceOrigin: instance,
                    setOuterScrollLocked: { _, _ in false },
                    voiceCapture: capture
                )
            )
            let loader = FixtureDocumentLoadProbe()
            webView.navigationDelegate = loader
            try await loader.loadHTML(html, baseURL: URL(string: base)!, in: webView)
            let result = try await webView.callAsyncJavaScript(
                """
                if (!window.avibeNative) return "forbidden";
                try {
                  await window.avibeNative.call("voice.capturePrepare");
                  const started = await window.avibeNative.call("voice.captureStart", { take: "t1" });
                  await window.avibeNative.call("voice.captureStop", { take: "t1" });
                  return started.sampleRate === 16000 && started.inputPort === "built_in" ? "ok" : JSON.stringify(started);
                } catch (error) {
                  return error.code === "failed" ? error.message : error.code;
                }
                """,
                arguments: [:],
                in: nil,
                contentWorld: .page
            )
            XCTAssertEqual(result as? String, expected, base)
        }
        // Both instance documents may ready the session (it starts nothing);
        // only the one that asks for consent first records.
        XCTAssertEqual(audio.calls, ["prepare", "prepare", "start", "stop"])
    }

    func testThePageHearsItsTakeAsEvents() async throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        let webView = WKWebView(
            frame: .zero,
            configuration: NativeBridgeConfiguration.make(
                instanceOrigin: instance,
                setOuterScrollLocked: { _, _ in false },
                voiceCapture: capture
            )
        )
        let loader = FixtureDocumentLoadProbe()
        webView.navigationDelegate = loader
        try await loader.loadHTML(
            #"<!doctype html><meta name="avibe-voice-consent" content="1"><title>t</title>"#,
            baseURL: instance.url,
            in: webView
        )
        _ = try await webView.callAsyncJavaScript(
            """
            window.heard = [];
            window.avibeNative.on("voice.capture", (detail) => window.heard.push(detail));
            await window.avibeNative.call("voice.captureStart", { take: "t1" });
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        audio.onPCM?(Data([1, 0]))
        audio.onEnd?("route")
        drain()
        let heard = try await webView.callAsyncJavaScript(
            """
            for (let i = 0; i < 50 && window.heard.length < 2; i += 1) {
              await new Promise((resolve) => setTimeout(resolve, 20));
            }
            return JSON.stringify(window.heard);
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        XCTAssertEqual(
            heard as? String,
            #"[{"pcm":"AQA=","take":"t1"},{"ended":true,"reason":"route","take":"t1"}]"#
        )

        // A take still flushing when its document is replaced: the next
        // document hears none of it.
        _ = try await webView.callAsyncJavaScript(
            """
            window.heard = [];
            await window.avibeNative.call("voice.captureStart", { take: "t2" });
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        audio.onPCM?(Data([2, 0]))
        audio.onPCM?(Data([3, 0]))
        capture.stop(take: "t2")
        capture.stop(webView: webView)
        drain()
        let after = try await webView.callAsyncJavaScript(
            """
            await new Promise((resolve) => setTimeout(resolve, 100));
            return JSON.stringify(window.heard);
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        XCTAssertEqual(after as? String, #"[{"pcm":"AgA=","take":"t2"}]"#)
    }

    func testKeepAwakeHoldsIdleTimerOnlyForOwningAdoptedTakeAndAlwaysReleases() throws {
        let audio = FakeAudio()
        let (capture, page) = makeHoldCapture(audio)
        let otherPage = WKWebView(frame: .zero)

        // No running take: enabling keep-awake does nothing.
        capture.setKeepAwake(true, webView: page)
        XCTAssertEqual(idleTimerValues, [])

        // Running take owned by `page`: only `page` may enable or disable it.
        _ = try capture.start(take: "t1", webView: page) { _ in }.get()
        capture.setKeepAwake(true, webView: otherPage)
        XCTAssertEqual(idleTimerValues, [])

        capture.setKeepAwake(true, webView: page)
        capture.setKeepAwake(true, webView: page)
        XCTAssertEqual(idleTimerValues, [true])

        capture.setKeepAwake(false, webView: otherPage)
        XCTAssertEqual(idleTimerValues, [true])

        capture.setKeepAwake(false, webView: page)
        XCTAssertEqual(idleTimerValues, [true, false])

        // Re-enable, then stop the take: idle timer is always restored.
        capture.setKeepAwake(true, webView: page)
        capture.stop(take: "t1")
        drain()
        XCTAssertEqual(idleTimerValues, [true, false, true, false])

        // System interruption restores the idle timer.
        idleTimerValues = []
        _ = try capture.start(take: "t2", webView: page) { _ in }.get()
        capture.setKeepAwake(true, webView: page)
        audio.onEnd?("interrupted")
        drain()
        XCTAssertEqual(idleTimerValues, [true, false])

        // Backgrounding restores the idle timer.
        idleTimerValues = []
        _ = try capture.start(take: "t3", webView: page) { _ in }.get()
        capture.setKeepAwake(true, webView: page)
        NotificationCenter.default.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        drain()
        XCTAssertEqual(idleTimerValues, [true, false])

        // Resign-active restores the idle timer even if the take is still running.
        idleTimerValues = []
        _ = try capture.start(take: "t4", webView: page) { _ in }.get()
        capture.setKeepAwake(true, webView: page)
        capture.appWillResignActive()
        XCTAssertEqual(idleTimerValues, [true, false])
        capture.stop(take: "t4")
        drain()

        // An unadopted App-recognised hold cannot enable keep-awake until adopted.
        idleTimerValues = []
        let holdTake = try hold(capture, in: page)
        capture.setKeepAwake(true, webView: page)
        XCTAssertEqual(idleTimerValues, [])
        _ = try capture.adopt(take: holdTake, webView: page).get()
        capture.setKeepAwake(true, webView: page)
        XCTAssertEqual(idleTimerValues, [true])
        capture.stop(webView: page)
        drain()
        XCTAssertEqual(idleTimerValues, [true, false])
    }

    func testBridgeKeepAwakeValidatesAndDrivesIdleTimer() async throws {
        let audio = FakeAudio()
        let capture = makeCapture(audio)
        let webView = WKWebView(
            frame: .zero,
            configuration: NativeBridgeConfiguration.make(
                instanceOrigin: instance,
                setOuterScrollLocked: { _, _ in false },
                voiceCapture: capture
            )
        )
        let loader = FixtureDocumentLoadProbe()
        webView.navigationDelegate = loader
        try await loader.loadHTML(
            #"<!doctype html><meta name="avibe-voice-consent" content="1"><title>t</title>"#,
            baseURL: instance.url,
            in: webView
        )

        let result = try await webView.callAsyncJavaScript(
            """
            const errors = [];
            for (const bad of [{}, { enabled: 1 }, { enabled: "true" }, { enabled: true, extra: 1 }]) {
              try {
                await window.avibeNative.call("voice.captureKeepAwake", bad);
                errors.push("ok");
              } catch (e) {
                errors.push(e.code);
              }
            }
            await window.avibeNative.call("voice.captureStart", { take: "t1" });
            await window.avibeNative.call("voice.captureKeepAwake", { enabled: true });
            await window.avibeNative.call("voice.captureStop", { take: "t1" });
            return JSON.stringify(errors);
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        XCTAssertEqual(result as? String, #"["invalid_argument","invalid_argument","invalid_argument","invalid_argument"]"#)
        XCTAssertEqual(idleTimerValues, [true, false])
    }

    // MARK: No HFP detour, pre-audio interruption restart, live cue & trace

    /// Output on the speaker (even with a Bluetooth headset connected) omits
    /// `.allowBluetooth` so the session takes the built-in microphone directly;
    /// output on a Bluetooth headset keeps `.allowBluetooth`; a route change
    /// between touch-down and recognition uses the live route at `begin`.
    func testNonBluetoothOutputOmitsAllowBluetoothAndTracksRouteChanges() throws {
        // Category options directly enforce the HFP boundary.
        let speakerOptions = SystemNativeHoldCaptureAudio.categoryOptions(allowBluetooth: false)
        XCTAssertTrue(speakerOptions.contains(.defaultToSpeaker))
        XCTAssertFalse(speakerOptions.contains(.allowBluetooth))
        let headsetOptions = SystemNativeHoldCaptureAudio.categoryOptions(allowBluetooth: true)
        XCTAssertTrue(headsetOptions.contains(.defaultToSpeaker))
        XCTAssertTrue(headsetOptions.contains(.allowBluetooth))

        // 1. Speaker output (e.g. headset connected in pocket): arm, begin, and start omit Bluetooth.
        let audio = FakeAudio()
        audio.route = "Speaker"
        audio.routeIsBluetooth = false
        let (capture, webView) = makeHoldCapture(audio)
        let speakerTake = try hold(capture, in: webView)
        XCTAssertEqual(audio.armAllowBluetooth, [false])
        XCTAssertEqual(audio.beginAllowBluetooth, [false])
        capture.stop(take: speakerTake)
        drain()

        // Second start path (`voice.captureStart`) follows the same rule.
        _ = try capture.start(take: "page-speaker", webView: webView) { _ in }.get()
        XCTAssertEqual(audio.startAllowBluetooth, [false])
        capture.stop(take: "page-speaker")
        drain()

        // 2. Output on the headset: keeps `.allowBluetooth` on both hold and start paths.
        audio.route = "BluetoothA2DPOutput"
        audio.routeIsBluetooth = true
        let headsetTake = try hold(capture, in: webView)
        XCTAssertEqual(audio.armAllowBluetooth, [false]) // late: not armed at touch-down
        XCTAssertEqual(audio.beginAllowBluetooth, [false, true])
        capture.stop(take: headsetTake)
        drain()

        _ = try capture.start(take: "page-headset", webView: webView) { _ in }.get()
        XCTAssertEqual(audio.startAllowBluetooth, [false, true])
        capture.stop(take: "page-headset")
        drain()

        // 3. Route changes between touch-down and recognition: live route at `begin` governs.
        // Headset at touch-down -> Speaker by recognition => no Bluetooth HFP.
        audio.route = "BluetoothA2DPOutput"
        audio.routeIsBluetooth = true
        capture.touchDown(at: Self.onComposer, in: webView)
        audio.route = "Speaker"
        audio.routeIsBluetooth = false
        clock += 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        let switchedToSpeaker = try XCTUnwrap(holdEvents.last?["take"] as? String)
        XCTAssertEqual(audio.beginAllowBluetooth.last, false)
        capture.stop(take: switchedToSpeaker)
        drain()

        // Other audio on Speaker at touch-down -> Headset by recognition => allows Bluetooth.
        audio.otherAudioPlaying = true
        audio.route = "Speaker"
        audio.routeIsBluetooth = false
        capture.touchDown(at: Self.onComposer, in: webView)
        audio.route = "BluetoothA2DPOutput"
        audio.routeIsBluetooth = true
        clock += 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        let switchedToHeadset = try XCTUnwrap(holdEvents.last?["take"] as? String)
        XCTAssertEqual(audio.beginAllowBluetooth.last, true)
        capture.stop(take: switchedToHeadset)
        drain()
    }

    /// An interruption before the first real audio while the finger is still
    /// down restarts the input once, keeps the take alive, suppresses vibration
    /// and `live` during the restart, and marks the restart as `helped` once
    /// post-restart audio arrives.
    func testAnInterruptionBeforeFirstAudioWithFingerDownRestartsOnceAndRecordsOutcome() throws {
        let audio = FakeAudio()
        audio.holdsAnswers = true
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()
        audio.answer() // arm + begin complete
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])

        // Interruption before first buffer, with finger still down.
        let staleOnPCM = audio.onPCM
        clock += 100
        audio.onInterruption?(.routeDisconnected)
        XCTAssertEqual(audio.calls, ["arm", "begin", "restart"])
        XCTAssertEqual(audio.restartAllowBluetooth, [false])
        XCTAssertEqual(capture.currentTake, take)
        XCTAssertFalse(heard.contains { if case .ended = $0 { true } else { false } })

        // Stale PCM from the interrupted engine is ignored; no vibration during restart.
        staleOnPCM?(Data([9, 0]))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])

        // Restart completes with its own engine timings; still no audio, so still no vibration or `live`.
        audio.restartStartMs = 42
        audio.restartInputPort = .builtIn
        clock += 80
        audio.answer()
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])

        // First real audio arrives after restart: vibration + `live`, and `interruptRestart` is `helped`.
        clock += 60
        audio.onPCM?(Data([5, 0]))
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        XCTAssertEqual(heard, [.pcm(Data([5, 0]))])

        capture.stop(take: take)
        drain()
        let timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["interruptReason"] as? String, "route_disconnected")
        XCTAssertEqual(timings["interruptRestart"] as? String, "helped")
        XCTAssertEqual(timings["startMs"] as? Int, 42)
        XCTAssertEqual(timings["liveAt"] as? Int, 380)
        XCTAssertEqual(timings["inputPort"] as? String, "built_in")
        XCTAssertEqual(timings["cueMs"] as? Int, 440)
        XCTAssertTrue(try XCTUnwrap(notes.last).contains(" ir=route_disconnected irs=helped end=stopped"), notes.last ?? "")
    }

    /// An interruption before the first audio ends as today if the finger is
    /// already up on an unadopted take, or if the single restart fails (e.g. a real call refuses activation).
    func testAnInterruptionBeforeFirstAudioWithFingerUpOrRefusedActivationEndsAsToday() throws {
        // 1. Finger already up before adoption when interruption arrives: never restarts.
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        _ = try hold(capture, in: webView)
        capture.touchEnded(in: webView)
        audio.onInterruption?(.default)
        drain()
        XCTAssertEqual(audio.calls, ["arm", "begin", "stop"])
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertTrue(try XCTUnwrap(notes.last).contains(" ir=default end=interrupted"), notes.last ?? "")

        // 2. Finger still down, but activation is refused (real call): fails once and ends.
        heard = []
        holdEvents = []
        haptics = []
        audio.calls = []
        audio.restartFailure = .failed("activate:561017449")
        let callTake = try hold(capture, in: webView)
        _ = try capture.adopt(take: callTake, webView: webView).get()
        audio.onInterruption?(.default)
        drain()
        XCTAssertEqual(audio.calls, ["arm", "begin", "restart", "stop"])
        XCTAssertEqual(heard, [.ended(reason: "interrupted")])
        XCTAssertEqual(haptics, ["prepare"])
        let timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["interruptReason"] as? String, "default")
        XCTAssertEqual(timings["interruptRestart"] as? String, "failed")
        XCTAssertTrue(try XCTUnwrap(notes.last).contains(" ir=default irs=failed end=interrupted"), notes.last ?? "")
    }

    /// Never restarts a second time, and never restarts after real audio has arrived.
    func testASecondInterruptionOrOneAfterAudioNeverRestarts() throws {
        // 1. Second interruption before audio: ends without a second restart (`no_audio`).
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()
        audio.onInterruption?(.default)
        XCTAssertEqual(audio.calls, ["arm", "begin", "restart"])
        audio.onInterruption?(.micMuted)
        drain()
        XCTAssertEqual(audio.calls, ["arm", "begin", "restart", "stop"])
        XCTAssertEqual(heard, [.ended(reason: "interrupted")])
        var timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["interruptReason"] as? String, "mic_muted")
        XCTAssertEqual(timings["interruptRestart"] as? String, "no_audio")

        // 2. Interruption after real audio has arrived: ends immediately, no restart.
        heard = []
        holdEvents = []
        audio.calls = []
        let afterAudioTake = try hold(capture, in: webView)
        _ = try capture.adopt(take: afterAudioTake, webView: webView).get()
        audio.onPCM?(Data([4, 0]))
        audio.onInterruption?(.default)
        drain()
        XCTAssertEqual(audio.calls, ["arm", "begin", "stop"])
        XCTAssertEqual(heard, [.pcm(Data([4, 0])), .ended(reason: "interrupted")])
        timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["interruptReason"] as? String, "default")
        XCTAssertNil(timings["interruptRestart"])
    }

    /// Vibration and `live` never fire before real audio, ignore all-zero
    /// buffers, ignore pre-restart buffers if nothing came after the restart,
    /// fire at most once (never before `recognised`), and never fire when the
    /// finger lifted before audio arrived.
    func testVibrationAndLiveWaitForFirstRealAudioAndFireOnce() throws {
        // 1. Zero buffer does not trigger vibration or `live`; real buffer triggers both once.
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()
        clock += 30
        audio.onPCM?(Data(count: 64)) // all zeros
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])

        clock += 40
        audio.onPCM?(Data([7, 0])) // real audio
        audio.onPCM?(Data([8, 0])) // second buffer must not fire again
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        XCTAssertEqual(holdEvents.last?["take"] as? String, take)
        XCTAssertEqual(holdEvents.last?["surface"] as? String, "composer")
        capture.stop(take: take)
        drain()

        // 2. Early audio before recognition: never `live` before `recognised`;
        //    both fire at recognition in order (`recognised`, then `live`).
        startsAtTouchDown = true
        haptics = []
        holdEvents = []
        clock = 1_000
        capture.touchDown(at: Self.onComposer, in: webView)
        clock = 1_050
        XCTAssertTrue(startEarly())
        clock = 1_100
        audio.onPCM?(Data([3, 0]))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertTrue(holdEvents.isEmpty)
        clock = 1_200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        let earlyTake = try XCTUnwrap(holdEvents.first?["take"] as? String)
        capture.stop(take: earlyTake)
        drain()

        // 3. Buffer before a configuration-change restart does not count if nothing came after.
        haptics = []
        holdEvents = []
        clock = 2_000
        capture.touchDown(at: Self.onComposer, in: webView)
        clock = 2_050
        XCTAssertTrue(startEarly())
        audio.onPCM?(Data([3, 0]))
        let builtIn = NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 48_000, channels: 1)
        let settled = NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 24_000, channels: 1)
        clock = 2_120
        audio.onChange?(NativeHoldInputChange(from: builtIn, to: settled, restarted: true))
        clock = 2_200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])
        clock = 2_280
        audio.onPCM?(Data([4, 0]))
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        let restartedTake = try XCTUnwrap(holdEvents.first?["take"] as? String)
        capture.stop(take: restartedTake)
        drain()

        // 4. Finger lifts before any audio arrives (e.g. locked take): no vibration
        //    and empty `cueMs`, while `live` is still sent because the take runs on.
        startsAtTouchDown = false
        haptics = []
        holdEvents = []
        clock = 3_000
        let liftedTake = try hold(capture, in: webView)
        _ = try capture.adopt(take: liftedTake, webView: webView).get()
        clock = 3_250
        capture.touchEnded(in: webView)
        clock = 3_270
        audio.onPCM?(Data([5, 0]))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        capture.stop(take: liftedTake)
        drain()
        let liftedTimings = try XCTUnwrap(
            holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any]
        )
        XCTAssertNil(liftedTimings["cueMs"])
        XCTAssertNil(liftedTimings["hapticAt"])
        XCTAssertNil(liftedTimings["cuePeakDbfs"])
    }

    /// Trace carries closed interruption reason codes, input port on every take,
    /// haptics allowance failures on both start paths, and capture-time anchored
    /// peak dBFS of the 150 ms of audio strictly after the vibration.
    func testTraceCarriesTimingHapticsAllowanceAndPostCuePeakDbfs() throws {
        // Closed interruption reason code mapping.
        XCTAssertEqual(NativeHoldInterruptionReason.from(rawValue: 0), .default)
        XCTAssertEqual(NativeHoldInterruptionReason.from(rawValue: 1), .appSuspended)
        XCTAssertEqual(NativeHoldInterruptionReason.from(rawValue: 2), .micMuted)
        XCTAssertEqual(NativeHoldInterruptionReason.from(rawValue: 4), .routeDisconnected)
        XCTAssertEqual(NativeHoldInterruptionReason.from(rawValue: nil), .none)
        XCTAssertEqual(NativeHoldInterruptionReason.from(rawValue: 99), .other)

        // Closed input port classification mapping (shared by `voice.captureStart` and trace).
        XCTAssertEqual(NativeHoldInputPort.from(portType: AVAudioSession.Port.builtInMic.rawValue), .builtIn)
        XCTAssertEqual(NativeHoldInputPort.from(portType: AVAudioSession.Port.bluetoothHFP.rawValue), .bluetooth)
        XCTAssertEqual(NativeHoldInputPort.from(portType: AVAudioSession.Port.bluetoothLE.rawValue), .bluetooth)
        XCTAssertEqual(NativeHoldInputPort.from(portType: AVAudioSession.Port.bluetoothA2DP.rawValue), .bluetooth)
        XCTAssertEqual(NativeHoldInputPort.from(portType: AVAudioSession.Port.headsetMic.rawValue), .wired)
        XCTAssertEqual(NativeHoldInputPort.from(portType: AVAudioSession.Port.usbAudio.rawValue), .wired)
        XCTAssertEqual(NativeHoldInputPort.from(portType: AVAudioSession.Port.lineIn.rawValue), .wired)
        XCTAssertEqual(NativeHoldInputPort.from(portType: AVAudioSession.Port.carAudio.rawValue), .other)
        XCTAssertEqual(NativeHoldInputPort.from(portType: "none"), .other)
        XCTAssertEqual(NativeHoldInputPort.from(portType: nil), .other)
        XCTAssertEqual(NativeHoldInputPort.from(portType: "UnknownPort"), .other)

        func pcmSamples(_ values: [Int16]) -> Data {
            var data = Data(capacity: values.count * 2)
            for value in values {
                let le = value.littleEndian
                withUnsafeBytes(of: le) { data.append(contentsOf: $0) }
            }
            return data
        }

        let audio = FakeAudio()
        audio.hapticsAllowance = .refused
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()

        // Triggering buffer (loud: full scale) fires vibration at uptime 240 ms.
        clock = 240
        audio.onPCMAt?(pcmSamples([Int16.max, Int16.max]), 240)
        // A pre-cue buffer that was already queued on the main queue (captured at 200 ms <= 240 ms)
        // must be excluded completely despite being full scale.
        audio.onPCMAt?(pcmSamples([Int16](repeating: Int16.max, count: 1_600)), 200)
        // A 100 ms buffer (1,600 samples) straddling 240 ms (captured [190..290] ms):
        // first 50 ms (800 samples, pre-cue) is full scale and must be skipped;
        // second 50 ms (800 samples, post-cue) has peak 8,192 (-12 dBFS).
        var straddle = [Int16](repeating: 0, count: 1_600)
        straddle[100] = Int16.max
        straddle[1_000] = 8_192
        audio.onPCMAt?(pcmSamples(straddle), 290)
        // Next 100 ms buffer (captured [290..390] ms) completes the 150 ms (2,400-sample) window.
        audio.onPCMAt?(pcmSamples([Int16](repeating: 1_024, count: 1_600)), 390)
        // Audio AFTER the 150 ms window (full scale) must NOT overwrite `cuePeakDbfs`.
        audio.onPCMAt?(pcmSamples([Int16.min]), 490)

        capture.stop(take: take)
        drain()
        let timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["cueMs"] as? Int, 240)
        XCTAssertEqual(timings["cueSource"] as? String, "audio")
        XCTAssertEqual(timings["inputPort"] as? String, "built_in")
        XCTAssertEqual(timings["haptics"] as? String, "refused")
        XCTAssertEqual(timings["cuePeakDbfs"] as? Int, -12)
        XCTAssertTrue(try XCTUnwrap(notes.last).contains(" cueDb=-12 "), notes.last ?? "")
        XCTAssertTrue(try XCTUnwrap(notes.last).contains(" hapAllow=refused"), notes.last ?? "")

        // Second start path (`voice.captureStart`) also surfaces haptics allowance failure and input port.
        audio.startHapticsAllowance = .failed
        audio.startInputPort = .bluetooth
        let startTimings = try capture.start(take: "page-haptics", webView: webView) { _ in }.get()
        XCTAssertEqual(startTimings.haptics, .failed)
        XCTAssertEqual(startTimings.inputPort, .bluetooth)
        XCTAssertTrue(try XCTUnwrap(notes.last).contains(" hapAllow=failed"), notes.last ?? "")
        capture.stop(take: "page-haptics")
        drain()
    }

    /// A hold locked while the microphone is still starting (adopted, finger lifted)
    /// still receives `live` without vibration and still gets the one restart on interruption.
    func testLockedTakeSendsLiveWithoutVibrationAndRestartsOnceOnInterruption() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()

        // User locked the hold and lifted the finger before audio arrived.
        clock += 30
        capture.touchEnded(in: webView)

        // Interruption before audio: adopted locked take still gets its one restart.
        clock += 20
        audio.onInterruption?(.default)
        XCTAssertEqual(audio.calls, ["arm", "begin", "restart"])
        XCTAssertEqual(capture.currentTake, take)

        // Post-restart audio arrives: `live` is sent so the card leaves "Starting...",
        // while the App fires no vibration and leaves `cueMs` empty.
        clock += 50
        audio.onPCM?(Data([5, 0]))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])

        capture.stop(take: take)
        drain()
        let timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["interruptRestart"] as? String, "helped")
        XCTAssertNil(timings["cueMs"])
        XCTAssertNil(timings["hapticAt"])
        XCTAssertNil(timings["cuePeakDbfs"])
    }

    /// A headset connecting after `arm` does not make `begin` re-query the route
    /// or re-arm while the audio queue may still be activating the session.
    func testHeadsetConnectingAfterArmUsesArmedChoiceWithoutReArming() throws {
        let audio = FakeAudio()
        audio.route = "Speaker"
        audio.routeIsBluetooth = false
        let (capture, webView) = makeHoldCapture(audio)

        capture.touchDown(at: Self.onComposer, in: webView)
        XCTAssertEqual(audio.armAllowBluetooth, [false])

        // Headset connects between `arm` and recognition.
        audio.route = "BluetoothA2DPOutput"
        audio.routeIsBluetooth = true
        clock += 200
        XCTAssertTrue(fire(NativeHoldCapture.defaultHoldSeconds))
        let take = try XCTUnwrap(holdEvents.last?["take"] as? String)
        XCTAssertEqual(audio.beginAllowBluetooth, [false])
        capture.stop(take: take)
        drain()
    }

    /// Covers both adoption and release happening while an interruption restart is in flight.
    func testReleaseAndAdoptionWhileInterruptionRestartIsInFlight() throws {
        // 1. Adoption while restart is in flight: take is adopted, `taken()` is called,
        //    and post-restart audio flows immediately with vibration + `live`.
        let audio = FakeAudio()
        audio.holdsAnswers = true
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        audio.answer() // arm + begin complete
        audio.onInterruption?(.default)
        XCTAssertEqual(audio.calls, ["arm", "begin", "restart"])

        _ = try capture.adopt(take: take, webView: webView).get()
        XCTAssertEqual(audio.takens, 1)
        clock += 70
        audio.restartStartMs = 31
        audio.answer() // restart completes
        audio.onPCM?(Data([6, 0]))
        XCTAssertEqual(heard, [.pcm(Data([6, 0]))])
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        capture.stop(take: take)
        drain()
        var timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["interruptRestart"] as? String, "helped")
        XCTAssertEqual(timings["startMs"] as? Int, 31)

        // 2. Release while restart is in flight on an adopted (locked) take:
        //    restart finishes, audio sends `live` without vibration.
        heard = []
        holdEvents = []
        haptics = []
        audio.calls = []
        let lockedTake = try hold(capture, in: webView)
        _ = try capture.adopt(take: lockedTake, webView: webView).get()
        audio.answer() // arm + begin complete
        audio.onInterruption?(.default)
        capture.touchEnded(in: webView) // finger lifts while restart is in flight
        audio.answer() // restart completes
        audio.onPCM?(Data([7, 0]))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        capture.stop(take: lockedTake)
        drain()
        timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertNil(timings["cueMs"])

        // 3. Page stops take while restart is in flight: late restart answer is ignored.
        heard = []
        holdEvents = []
        haptics = []
        audio.calls = []
        let stoppedTake = try hold(capture, in: webView)
        _ = try capture.adopt(take: stoppedTake, webView: webView).get()
        audio.answer()
        audio.onInterruption?(.default)
        capture.stop(take: stoppedTake)
        drain()
        audio.answer() // late restart completion after stop
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertFalse(holdEvents.contains { $0["phase"] as? String == "live" })
    }

    /// A configuration change after recognition and before vibration records `cfgAt`,
    /// updates `inputPort`, does not vibrate prematurely, and waits for post-change audio.
    func testConfigurationChangeAfterRecognitionAndBeforeVibration() throws {
        let audio = FakeAudio()
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()

        let hfp = NativeHoldInputState(port: "BluetoothHFP", rate: 16_000, channels: 1)
        let builtIn = NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 48_000, channels: 1)
        clock += 120
        audio.onChange?(NativeHoldInputChange(from: hfp, to: builtIn, restarted: true))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])

        clock += 90
        audio.onPCM?(Data([4, 0]))
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])

        capture.stop(take: take)
        drain()
        let timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["cfgAt"] as? Int, 320)
        XCTAssertEqual(timings["restarts"] as? Int, 1)
        XCTAssertEqual(timings["inputPort"] as? String, "built_in")
        XCTAssertEqual(timings["cueMs"] as? Int, 410)
    }

    /// On the built-in microphone, exact zeros never trigger vibration or `live`.
    /// On a Bluetooth input, exact zeros trigger both once 300 ms have flowed without
    /// a configuration change, recorded as `cueSource = "bluetooth_zeros"`.
    func testBluetoothZerosCountAfter300msWithoutConfigChangeWhileBuiltInZerosNeverCount() throws {
        // 1. Built-in microphone: 500 ms of exact zeros never fires vibration or `live`.
        let audio = FakeAudio()
        audio.inputPort = .builtIn
        let (capture, webView) = makeHoldCapture(audio)
        let builtInTake = try hold(capture, in: webView)
        _ = try capture.adopt(take: builtInTake, webView: webView).get()
        // 500 ms = 8,000 samples = 16,000 bytes of zeros.
        audio.onPCM?(Data(count: 16_000))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])
        capture.stop(take: builtInTake)
        drain()

        // 2. BluetoothHFP input: 200 ms of zeros is not enough; a configuration change
        //    resets the 300 ms window; 300 ms without a configuration change fires vibration + `live`.
        haptics = []
        holdEvents = []
        audio.route = "BluetoothA2DPOutput"
        audio.routeIsBluetooth = true
        audio.inputPort = .bluetooth
        let btTake = try hold(capture, in: webView)
        _ = try capture.adopt(take: btTake, webView: webView).get()
        // 200 ms = 3,200 samples = 6,400 bytes of zeros: not enough yet.
        audio.onPCM?(Data(count: 6_400))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])

        // Configuration change resets the consecutive zero count.
        let hfp = NativeHoldInputState(port: "BluetoothHFP", rate: 16_000, channels: 1)
        audio.onChange?(NativeHoldInputChange(from: hfp, to: hfp, restarted: true))
        audio.onPCM?(Data(count: 6_400)) // 200 ms after change: still not enough
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])

        // +100 ms (3,200 bytes) reaches 300 ms (4,800 samples) without a config change.
        clock += 300
        audio.onPCM?(Data(count: 3_200))
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        capture.stop(take: btTake)
        drain()
        let timings = try XCTUnwrap(holdEvents.last { $0["phase"] as? String == "timings" }?["timings"] as? [String: Any])
        XCTAssertEqual(timings["cueSource"] as? String, "bluetooth_zeros")
        XCTAssertEqual(timings["inputPort"] as? String, "bluetooth")
        XCTAssertTrue(try XCTUnwrap(notes.last).contains(" cue=bt_zeros"), notes.last ?? "")
    }

    /// Zeros arriving before `begin` has answered do not count as Bluetooth
    /// (and never query the route on main), and a restart clears the old
    /// headset port so zeros before the restart answers never count as Bluetooth.
    func testBluetoothZerosRequireAnsweredInputPortAndClearPortAcrossRestart() throws {
        // 1. Zeros before `begin` has answered: never counted as Bluetooth.
        let audio = FakeAudio()
        audio.holdsAnswers = true
        audio.route = "BluetoothA2DPOutput"
        audio.routeIsBluetooth = true
        audio.inputPort = .bluetooth
        let (capture, webView) = makeHoldCapture(audio)
        let take = try hold(capture, in: webView)
        _ = try capture.adopt(take: take, webView: webView).get()
        // `begin` has not answered yet -> `hold.inputPort` is still nil.
        audio.onPCM?(Data(count: 16_000)) // 500 ms of zeros before answer
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])

        // Once `begin` answers with `.bluetooth`, 300 ms of zeros count.
        audio.answer()
        audio.onPCM?(Data(count: 9_600)) // 300 ms = 4,800 samples
        XCTAssertEqual(haptics, ["prepare", "fire"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised", "live"])
        capture.stop(take: take)
        drain()

        // 2. Restart from a Bluetooth headset to the built-in mic: `hold.inputPort`
        //    is cleared when the restart begins, so zeros before (and after) the
        //    restart answers never count as Bluetooth zeros.
        haptics = []
        holdEvents = []
        audio.calls = []
        audio.route = "BluetoothA2DPOutput"
        audio.routeIsBluetooth = true
        audio.inputPort = .bluetooth
        let restartTake = try hold(capture, in: webView)
        _ = try capture.adopt(take: restartTake, webView: webView).get()
        audio.answer() // `begin` answers with `.bluetooth`
        audio.route = "Speaker"
        audio.routeIsBluetooth = false
        audio.restartInputPort = .builtIn
        audio.onInterruption?(.routeDisconnected)
        XCTAssertEqual(audio.calls, ["begin", "restart"])

        // Zeros while restart is still in flight (before its answer): must NOT count as Bluetooth.
        audio.onPCM?(Data(count: 16_000))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])

        // Restart answers with `.builtIn`: still no vibration or `live` from zeros.
        audio.answer()
        audio.onPCM?(Data(count: 16_000))
        XCTAssertEqual(haptics, ["prepare"])
        XCTAssertEqual(holdEvents.map { $0["phase"] as? String }, ["recognised"])
        capture.stop(take: restartTake)
        drain()
    }

    /// Exercises `NativeHoldHeldInput` directly via `NativeHoldHeldOps`:
    /// after an interruption restart, an unadopted take still enforces the 2 s
    /// bound while an adopted (`unlimit()`) take remains unlimited.
    func testHeldInputEnforcesUnadoptedBoundAndPreservesUnlimitedAcrossRestart() throws {
        let queue = DispatchQueue(label: "test.hold-held-bound")
        var sinks: [NativeHoldSink] = []
        var stoppedEngines = 0
        let ops = NativeHoldHeldOps(
            configure: { _ in },
            activate: {},
            deactivate: {},
            restoreInactiveCategory: {},
            makeEngine: {
                let sink = NativeHoldSink()
                sinks.append(sink)
                return .init(
                    sink: sink,
                    start: {},
                    stop: { stoppedEngines += 1 },
                    inputState: { NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 48_000, channels: 1) },
                    restartable: FakeRestartableInput(nil),
                    configurationChangeObject: nil
                )
            },
            enableHaptics: { .allowed },
            isActionButtonActive: { false }
        )

        // 1. Unadopted take: 2 s bound still holds after restart.
        let held = NativeHoldHeldInput(queue: queue, ops: ops)
        let ticket = held.ticket()
        var ended: [String] = []
        var passedBytes = 0
        _ = try queue.sync {
            held.begin(
                ticket, allowBluetooth: false,
                onPCM: { data, _ in passedBytes += data.count },
                onEnd: { ended.append($0) },
                onInterruption: { _ in },
                onChange: { _ in }
            )
        }.get()
        _ = try queue.sync {
            held.restartAfterInterruption(
                ticket, allowBluetooth: false,
                onPCM: { data, _ in passedBytes += data.count },
                onEnd: { ended.append($0) },
                onInterruption: { _ in },
                onChange: { _ in }
            )
        }.get()
        let restartedSink = try XCTUnwrap(sinks.last)
        restartedSink.send(Data(count: NativeHoldCapture.unadoptedBytes))
        XCTAssertEqual(passedBytes, NativeHoldCapture.unadoptedBytes)
        XCTAssertEqual(ended, [])
        restartedSink.send(Data(count: 2))
        queue.sync {} // flush stopAtTheBound
        XCTAssertEqual(passedBytes, NativeHoldCapture.unadoptedBytes)
        XCTAssertEqual(ended, ["unadopted"])
        XCTAssertEqual(stoppedEngines, 2) // initial engine stopped on restart + restarted engine stopped at bound

        // 2. Adopted take (`unlimit()` before restart): post-restart sink stays unlimited.
        queue.sync { held.takeDown(deactivate: false) }
        sinks = []
        ended = []
        passedBytes = 0
        let ticket2 = held.ticket()
        _ = try queue.sync {
            held.begin(
                ticket2, allowBluetooth: false,
                onPCM: { data, _ in passedBytes += data.count },
                onEnd: { ended.append($0) },
                onInterruption: { _ in },
                onChange: { _ in }
            )
        }.get()
        queue.sync { held.unlimit() }
        _ = try queue.sync {
            held.restartAfterInterruption(
                ticket2, allowBluetooth: false,
                onPCM: { data, _ in passedBytes += data.count },
                onEnd: { ended.append($0) },
                onInterruption: { _ in },
                onChange: { _ in }
            )
        }.get()
        let unlimitedSink = try XCTUnwrap(sinks.last)
        unlimitedSink.send(Data(count: NativeHoldCapture.unadoptedBytes + 4_096))
        queue.sync {}
        XCTAssertEqual(passedBytes, NativeHoldCapture.unadoptedBytes + 4_096)
        XCTAssertEqual(ended, [])
        queue.sync { held.takeDown(deactivate: false) }
    }

    /// Exercises `NativeHoldHeldInput` directly via `NativeHoldHeldOps`:
    /// when `restartAfterInterruption` fails activation, the session is deactivated
    /// with notify (so other apps' music resumes) and the inactive category is restored,
    /// unless the Action Button now owns the session.
    func testHeldInputGivesSessionBackAfterFailedRestart() throws {
        let queue = DispatchQueue(label: "test.hold-held-deactivate")
        var failActivate = false
        var actionButtonActive = false
        var deactivations = 0
        var categoryRestores = 0
        let ops = NativeHoldHeldOps(
            configure: { _ in },
            activate: {
                if failActivate {
                    throw NSError(domain: NSOSStatusErrorDomain, code: 561_017_449)
                }
            },
            deactivate: { deactivations += 1 },
            restoreInactiveCategory: { categoryRestores += 1 },
            makeEngine: {
                let sink = NativeHoldSink()
                return .init(
                    sink: sink,
                    start: {},
                    stop: {},
                    inputState: { NativeHoldInputState(port: "MicrophoneBuiltIn", rate: 48_000, channels: 1) },
                    restartable: FakeRestartableInput(nil),
                    configurationChangeObject: nil
                )
            },
            enableHaptics: { .allowed },
            isActionButtonActive: { actionButtonActive }
        )

        // 1. Activation refused on restart: session deactivated and category restored.
        let held = NativeHoldHeldInput(queue: queue, ops: ops)
        let ticket = held.ticket()
        _ = try queue.sync {
            held.begin(
                ticket, allowBluetooth: false,
                onPCM: { _, _ in }, onEnd: { _ in }, onInterruption: { _ in }, onChange: { _ in }
            )
        }.get()
        failActivate = true
        let failed = queue.sync {
            held.restartAfterInterruption(
                ticket, allowBluetooth: false,
                onPCM: { _, _ in }, onEnd: { _ in }, onInterruption: { _ in }, onChange: { _ in }
            )
        }
        guard case .failure(.failed("activate:561017449")) = failed else {
            return XCTFail("Expected activate failure, got \(failed)")
        }
        XCTAssertEqual(deactivations, 1)
        XCTAssertEqual(categoryRestores, 1)

        // 2. Action Button owns the session during failed restart: never deactivates or alters category.
        failActivate = false
        deactivations = 0
        categoryRestores = 0
        _ = try queue.sync {
            held.begin(
                ticket, allowBluetooth: false,
                onPCM: { _, _ in }, onEnd: { _ in }, onInterruption: { _ in }, onChange: { _ in }
            )
        }.get()
        failActivate = true
        actionButtonActive = true
        _ = queue.sync {
            held.restartAfterInterruption(
                ticket, allowBluetooth: false,
                onPCM: { _, _ in }, onEnd: { _ in }, onInterruption: { _ in }, onChange: { _ in }
            )
        }
        XCTAssertEqual(deactivations, 0)
        XCTAssertEqual(categoryRestores, 0)
    }

    func testVoiceRequestPermissionCapabilityAndGate() async throws {
        XCTAssertEqual(NativeShellMetadata.capabilities["voicePermissionRequest"], 1)
        XCTAssertEqual(
            NativeBridgeMethod(rawValue: "voice.requestPermission"),
            .voiceRequestPermission
        )

        let marked = #"<!doctype html><meta name="avibe-voice-consent" content="1"><iframe id="child" srcdoc="<p>x</p>"></iframe>"#
        let unmarkedWorkbench = #"<!doctype html><link rel="manifest" href="/manifest.webmanifest"><div id="root"></div>"#
        let showPage = #"<!doctype html><title>Show</title>"#

        var state: NativeVoicePermissionRequester.State = .prompt
        var askCount = 0
        let requester = NativeVoicePermissionRequester(
            currentState: { state },
            isActive: { true },
            isCovered: { false },
            askSystem: { completion in
                askCount += 1
                state = .granted
                completion(true)
            }
        )

        // Foreign origin, unmarked Workbench, and standalone /show/ or /p/ pages (even with
        // the consent meta tag) cannot ask.
        for (base, html, expected) in [
            ("https://elsewhere.example/chat", marked, "forbidden"),
            ("https://instance-one.example/chat", unmarkedWorkbench, "consent"),
            ("https://instance-one.example/show/demo", showPage, "consent"),
            ("https://instance-one.example/show/demo", marked, "consent"),
            ("https://instance-one.example/p/demo", marked, "consent"),
        ] {
            let webView = WKWebView(
                frame: .zero,
                configuration: NativeBridgeConfiguration.make(
                    instanceOrigin: instance,
                    setOuterScrollLocked: { _, _ in false },
                    voicePermission: requester
                )
            )
            let loader = FixtureDocumentLoadProbe()
            webView.navigationDelegate = loader
            try await loader.loadHTML(html, baseURL: URL(string: base)!, in: webView)
            let result = try await webView.callAsyncJavaScript(
                """
                const raw = (method, params) => window.webkit.messageHandlers.avibeNative
                  .postMessage({ method, params })
                  .then((reply) => (reply.ok ? reply.result.state : (reply.error.code === "failed" ? reply.error.message : reply.error.code)));
                if (!window.avibeNative) return await raw("voice.requestPermission", {});
                try {
                  const answer = await window.avibeNative.call("voice.requestPermission");
                  return answer.state;
                } catch (error) {
                  return error.code === "failed" ? error.message : error.code;
                }
                """,
                arguments: [:],
                in: nil,
                contentWorld: .page
            )
            XCTAssertEqual(result as? String, expected, base)
        }
        XCTAssertEqual(askCount, 0)

        // Marked instance document hosting an embedded Show Page iframe (as in chat /
        // /apps/show/): rejects parameters, rejects subframes, allows parameterless call.
        let embeddedHost = #"<!doctype html><meta name="avibe-voice-consent" content="1">"#
            + #"<iframe id="child" srcdoc="<p>x</p>"></iframe>"#
            + #"<iframe id="show" src="/show/demo/?vibe-embed=1"></iframe>"#
        let webView = WKWebView(
            frame: .zero,
            configuration: NativeBridgeConfiguration.make(
                instanceOrigin: instance,
                setOuterScrollLocked: { _, _ in false },
                voicePermission: requester
            )
        )
        let loader = FixtureDocumentLoadProbe()
        webView.navigationDelegate = loader
        try await loader.loadHTML(embeddedHost, baseURL: URL(string: "https://instance-one.example/chat/ses_1")!, in: webView)
        let outcomes = try await webView.callAsyncJavaScript(
            """
            const call = (params) => window.avibeNative.call("voice.requestPermission", params).then(
              (result) => result.state,
              (error) => (error.code === "failed" ? error.message : error.code),
            );
            const badParams = await call({ extra: true });
            const subframe = await document.getElementById("child").contentWindow.webkit.messageHandlers.avibeNative
              .postMessage({ method: "voice.requestPermission", params: {} })
              .then((reply) => (reply.ok ? reply.result.state : reply.error.code));
            const cap = window.avibeNative.capabilities.voicePermissionRequest;
            const granted = await window.avibeNative.call("voice.requestPermission").then((r) => r.state);
            const again = await call({});
            return JSON.stringify([cap, badParams, subframe, granted, again]);
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        XCTAssertEqual(outcomes as? String, #"[1,"invalid_argument","forbidden","granted","granted"]"#)
        XCTAssertEqual(askCount, 1)
    }

    func testVoiceRequestPermissionRespectsStateForegroundAppLockAndCoalescing() async throws {
        // 1. Already granted or denied never prompts.
        var askCount = 0
        for terminal in [NativeVoicePermissionRequester.State.granted, .denied] {
            let requester = NativeVoicePermissionRequester(
                currentState: { terminal },
                isActive: { true },
                isCovered: { false },
                askSystem: { completion in
                    askCount += 1
                    completion(true)
                }
            )
            let answer = await withCheckedContinuation { continuation in
                requester.request { continuation.resume(returning: $0) }
            }
            XCTAssertEqual(answer, terminal)
        }
        XCTAssertEqual(askCount, 0)

        // 2. Inactive or App-Lock-covered returns `.prompt` without asking.
        var active = false
        let appLock = FakeVoiceAppLockBridge()
        appLock.isCovered = false
        let stateBox = { NativeVoicePermissionRequester.State.prompt }
        let gatedRequester = NativeVoicePermissionRequester(
            currentState: stateBox,
            isActive: { active },
            isCovered: { appLock.isCovered },
            askSystem: { completion in
                askCount += 1
                completion(true)
            }
        )
        let webView = WKWebView(
            frame: .zero,
            configuration: NativeBridgeConfiguration.make(
                instanceOrigin: instance,
                setOuterScrollLocked: { _, _ in false },
                appLock: appLock,
                voicePermission: gatedRequester
            )
        )
        let loader = FixtureDocumentLoadProbe()
        webView.navigationDelegate = loader
        try await loader.loadHTML(
            #"<!doctype html><meta name="avibe-voice-consent" content="1"><title>t</title>"#,
            baseURL: instance.url,
            in: webView
        )
        let inactiveResult = try await webView.callAsyncJavaScript(
            #"return (await window.avibeNative.call("voice.requestPermission")).state;"#,
            arguments: [:], in: nil, contentWorld: .page
        )
        XCTAssertEqual(inactiveResult as? String, "prompt")

        active = true
        appLock.isCovered = true
        let lockedResult = try await webView.callAsyncJavaScript(
            #"return (await window.avibeNative.call("voice.requestPermission")).state;"#,
            arguments: [:], in: nil, contentWorld: .page
        )
        XCTAssertEqual(lockedResult as? String, "prompt")
        XCTAssertEqual(askCount, 0)

        // 3. Concurrent calls coalesce onto one question even after the App goes `.inactive`
        //    and App Lock covers the snapshot while the system alert is presented.
        for finalState in [NativeVoicePermissionRequester.State.granted, .denied] {
            // 3a. Deterministic direct coalescing proof: second call joins while
            //     `isActive == false` and `isCovered == true`, neither resolves until
            //     the single system completion fires.
            var directState: NativeVoicePermissionRequester.State = .prompt
            var directActive = true
            var directCovered = false
            var directPrompts = 0
            var directCompletion: (@Sendable (Bool) -> Void)?
            let directCoalescer = NativeVoicePermissionRequester(
                currentState: { directState },
                isActive: { directActive },
                isCovered: { directCovered },
                askSystem: { completion in
                    directPrompts += 1
                    directActive = false
                    directCovered = true
                    directCompletion = completion
                }
            )
            var firstAnswer: NativeVoicePermissionRequester.State?
            var secondAnswer: NativeVoicePermissionRequester.State?
            directCoalescer.request { firstAnswer = $0 }
            XCTAssertEqual(directPrompts, 1)
            XCTAssertFalse(directActive)
            XCTAssertTrue(directCovered)
            directCoalescer.request { secondAnswer = $0 }
            XCTAssertEqual(directPrompts, 1, "second call during .inactive/.covered prompt must coalesce")
            XCTAssertNil(firstAnswer)
            XCTAssertNil(secondAnswer)
            directState = finalState
            directCompletion?(finalState == .granted)
            for _ in 0..<50 where firstAnswer == nil || secondAnswer == nil {
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            XCTAssertEqual(firstAnswer, finalState)
            XCTAssertEqual(secondAnswer, finalState)

            // 3b. End-to-end WKWebView bridge proof with concurrent JS calls.
            var current: NativeVoicePermissionRequester.State = .prompt
            var isAppActive = true
            let lock = FakeVoiceAppLockBridge()
            lock.isCovered = false
            var prompts = 0
            var pendingCompletion: (@Sendable (Bool) -> Void)?
            let coalescer = NativeVoicePermissionRequester(
                currentState: { current },
                isActive: { isAppActive },
                isCovered: { lock.isCovered },
                askSystem: { completion in
                    prompts += 1
                    isAppActive = false
                    lock.isCovered = true
                    pendingCompletion = completion
                }
            )
            let concurrentView = WKWebView(
                frame: .zero,
                configuration: NativeBridgeConfiguration.make(
                    instanceOrigin: instance,
                    setOuterScrollLocked: { _, _ in false },
                    appLock: lock,
                    voicePermission: coalescer
                )
            )
            let concurrentLoader = FixtureDocumentLoadProbe()
            concurrentView.navigationDelegate = concurrentLoader
            try await concurrentLoader.loadHTML(
                #"<!doctype html><meta name="avibe-voice-consent" content="1"><title>t</title>"#,
                baseURL: instance.url,
                in: concurrentView
            )

            _ = try await concurrentView.callAsyncJavaScript(
                """
                window.__firstReq = window.avibeNative.call("voice.requestPermission");
                return "started";
                """,
                arguments: [:], in: nil, contentWorld: .page
            )
            for _ in 0..<50 where pendingCompletion == nil {
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            XCTAssertEqual(prompts, 1)
            XCTAssertFalse(isAppActive)
            XCTAssertTrue(lock.isCovered)

            let resolveTask = Task { @MainActor in
                try await Task.sleep(nanoseconds: 300_000_000)
                XCTAssertEqual(prompts, 1, "second bridge call during .inactive/.covered prompt must coalesce")
                current = finalState
                pendingCompletion?(finalState == .granted)
            }

            let joined = try await concurrentView.callAsyncJavaScript(
                """
                const second = window.avibeNative.call("voice.requestPermission");
                const [a, b] = await Promise.all([window.__firstReq, second]);
                return JSON.stringify([a.state, b.state]);
                """,
                arguments: [:], in: nil, contentWorld: .page
            )
            try await resolveTask.value
            XCTAssertEqual(prompts, 1)
            XCTAssertEqual(joined as? String, #"["\#(finalState.rawValue)","\#(finalState.rawValue)"]"#)
        }
    }

    func testDebugLockdownModeHookSetsWebpagePreferencesAndPreservesNativeBridge() async throws {
        #if DEBUG
        let suiteName = "bot.avibe.ios.tests.lockdown.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let defaultConfig = WKWebViewConfiguration()
        XCTAssertFalse(DebugLockdownMode.isEnabled(defaults: defaults))
        DebugLockdownMode.apply(to: defaultConfig, defaults: defaults)
        XCTAssertFalse(defaultConfig.defaultWebpagePreferences.isLockdownModeEnabled)

        defaults.set(1, forKey: "AvibeLockdownMode")
        XCTAssertTrue(DebugLockdownMode.isEnabled(defaults: defaults))
        let lockedConfig = NativeBridgeConfiguration.make(
            instanceOrigin: instance,
            setOuterScrollLocked: { _, _ in false }
        )
        DebugLockdownMode.apply(to: lockedConfig, defaults: defaults)
        XCTAssertTrue(lockedConfig.defaultWebpagePreferences.isLockdownModeEnabled)

        // Verify on the real simulator WebKit engine that Lockdown Mode removes
        // navigator.mediaDevices while window.avibeNative and voice.requestPermission stay intact.
        let webView = WKWebView(frame: .zero, configuration: lockedConfig)
        let loader = FixtureDocumentLoadProbe()
        webView.navigationDelegate = loader
        try await loader.loadHTML(
            #"<!doctype html><meta name="avibe-voice-consent" content="1"><title>t</title>"#,
            baseURL: instance.url,
            in: webView
        )
        let probe = try await webView.callAsyncJavaScript(
            """
            return JSON.stringify({
              mediaDevices: typeof navigator.mediaDevices !== "undefined",
              audioContext: typeof window.AudioContext !== "undefined" || typeof window.webkitAudioContext !== "undefined",
              locks: typeof navigator.locks !== "undefined",
              indexedDB: typeof window.indexedDB !== "undefined",
              mediaRecorder: typeof window.MediaRecorder !== "undefined",
              cryptoSubtle: Boolean(window.crypto && window.crypto.subtle),
              webSocket: typeof window.WebSocket !== "undefined",
              nativeCap: window.avibeNative ? window.avibeNative.capabilities.voicePermissionRequest : 0,
            });
            """,
            arguments: [:], in: nil, contentWorld: .page
        )
        let json = try XCTUnwrap(probe as? String)
        let dict = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any]
        )
        print(
            "[lockdown-apis] mediaDevices=\(dict["mediaDevices"] ?? "?") "
                + "audioContext=\(dict["audioContext"] ?? "?") "
                + "locks=\(dict["locks"] ?? "?") "
                + "indexedDB=\(dict["indexedDB"] ?? "?") "
                + "mediaRecorder=\(dict["mediaRecorder"] ?? "?") "
                + "cryptoSubtle=\(dict["cryptoSubtle"] ?? "?") "
                + "webSocket=\(dict["webSocket"] ?? "?") "
                + "nativeCap=\(dict["nativeCap"] ?? "?")"
        )
        XCTAssertEqual(dict["mediaDevices"] as? Bool, false)
        XCTAssertEqual(dict["nativeCap"] as? Int, 1)
        #endif
    }
}

@MainActor
private final class FakeVoiceAppLockBridge: AppLockBridging {
    var isCovered = false
    func status() -> [String: Any] { [:] }
    func setPolicy(_ policy: AppLockPolicy) async -> [String: Any] { ["ok": true] }
}

@MainActor
private final class FakeAudio: NativeHoldCaptureAudio {
    var permissionGranted = true
    var failure: Error?
    var calls: [String] = []
    var onPCM: (@MainActor (Data) -> Void)?
    var onPCMAt: (@MainActor (Data, Int?) -> Void)?
    var onEnd: (@MainActor (String) -> Void)?
    var onInterruption: (@MainActor (NativeHoldInterruptionReason) -> Void)?
    var onChange: (@MainActor (NativeHoldInputChange) -> Void)?
    var otherAudioPlaying = false
    var route = "Speaker"
    var routeIsBluetooth = false
    var inputPort: NativeHoldInputPort = .builtIn
    var startInputPort: NativeHoldInputPort = .builtIn
    var restartInputPort: NativeHoldInputPort? = nil
    var restartStartMs = 5
    var hapticsAllowance: NativeHoldHapticAllowance = .allowed
    var startHapticsAllowance: NativeHoldHapticAllowance = .allowed
    var armAllowBluetooth: [Bool] = []
    var beginAllowBluetooth: [Bool] = []
    var startAllowBluetooth: [Bool] = []
    var restartAllowBluetooth: [Bool] = []
    /// The input's start fails with this.
    var beginFailure: NativeHoldCapture.StartError?
    /// The interruption restart fails with this.
    var restartFailure: NativeHoldCapture.StartError?
    private(set) var settles = 0
    /// Also lists `settle` in `calls`, for the tests of its order.
    var listsSettle = false
    /// Answers to `arm`, `begin`, and `restart` wait for `answer()`.
    var holdsAnswers = false
    private var answers: [() -> Void] = []
    var pendingAnswers: Int { answers.count }

    /// Gives the waiting answers, oldest first.
    func answer() {
        let waiting = answers
        answers = []
        waiting.forEach { $0() }
    }

    private func respond(_ work: @escaping () -> Void) {
        if holdsAnswers { answers.append(work) } else { work() }
    }

    func ensureHapticsAllowed() -> NativeHoldHapticAllowance {
        hapticsAllowance
    }

    func arm(
        allowBluetooth: Bool,
        completion: @escaping @MainActor (Result<NativeHoldCapture.ArmTimings, NativeHoldCapture.StartError>) -> Void
    ) {
        calls.append("arm")
        armAllowBluetooth.append(allowBluetooth)
        respond { completion(.success(.init(categoryMs: 7, activateMs: 12, prepareMs: 3))) }
    }

    func begin(
        allowBluetooth: Bool,
        onPCM: @escaping @MainActor (Data, Int?) -> Void,
        onEnd: @escaping @MainActor (String) -> Void,
        onInterruption: @escaping @MainActor (NativeHoldInterruptionReason) -> Void,
        onChange: @escaping @MainActor (NativeHoldInputChange) -> Void,
        completion: @escaping @MainActor (Result<NativeHoldCapture.BeginTimings, NativeHoldCapture.StartError>) -> Void
    ) {
        let armed = calls.last == "arm"
        calls.append("begin")
        beginAllowBluetooth.append(allowBluetooth)
        self.onPCMAt = onPCM
        self.onPCM = { data in onPCM(data, nil) }
        self.onEnd = onEnd
        self.onInterruption = onInterruption
        self.onChange = onChange
        let failure = beginFailure
        let port = inputPort
        respond {
            if let failure {
                completion(.failure(failure))
                return
            }
            completion(.success(.init(
                armed: armed ? nil : .init(categoryMs: 7, activateMs: 12, prepareMs: 3),
                startMs: 5,
                inputPort: port
            )))
        }
    }

    func restartAfterInterruption(
        allowBluetooth: Bool,
        onPCM: @escaping @MainActor (Data, Int?) -> Void,
        onEnd: @escaping @MainActor (String) -> Void,
        onInterruption: @escaping @MainActor (NativeHoldInterruptionReason) -> Void,
        onChange: @escaping @MainActor (NativeHoldInputChange) -> Void,
        completion: @escaping @MainActor (Result<NativeHoldCapture.BeginTimings, NativeHoldCapture.StartError>) -> Void
    ) {
        calls.append("restart")
        restartAllowBluetooth.append(allowBluetooth)
        self.onPCMAt = onPCM
        self.onPCM = { data in onPCM(data, nil) }
        self.onEnd = onEnd
        self.onInterruption = onInterruption
        self.onChange = onChange
        let failure = restartFailure
        respond { [self] in
            if let failure {
                completion(.failure(failure))
                return
            }
            completion(.success(.init(
                armed: .init(categoryMs: 7, activateMs: 12, prepareMs: 3),
                startMs: restartStartMs,
                inputPort: restartInputPort ?? inputPort
            )))
        }
    }

    func disarm() {
        calls.append("disarm")
    }

    /// How often the input was told that the page took its take.
    private(set) var takens = 0

    func taken() {
        takens += 1
    }

    func settle() {
        settles += 1
        if listsSettle { calls.append("settle") }
    }

    func prepare() {
        calls.append("prepare")
    }

    func start(
        allowBluetooth: Bool,
        onPCM: @escaping @MainActor (Data, Int?) -> Void,
        onEnd: @escaping @MainActor (String) -> Void,
        onInterruption: @escaping @MainActor (NativeHoldInterruptionReason) -> Void,
        onChange: @escaping @MainActor (NativeHoldInputChange) -> Void
    ) throws -> NativeHoldCapture.Timings {
        if let failure { throw failure }
        calls.append("start")
        startAllowBluetooth.append(allowBluetooth)
        self.onPCMAt = onPCM
        self.onPCM = { data in onPCM(data, nil) }
        self.onEnd = onEnd
        self.onInterruption = onInterruption
        self.onChange = onChange
        return .init(
            activateMs: 12,
            engineMs: 34,
            categoryMs: 7,
            haptics: startHapticsAllowance,
            inputPort: startInputPort
        )
    }

    /// The input says it has stopped only when `finishStop()` is called.
    var holdsStop = false
    private var stops: [@MainActor () -> Void] = []

    func finishStop() {
        let waiting = stops
        stops = []
        waiting.forEach { $0() }
    }

    func stop(stopped: @escaping @MainActor () -> Void) {
        calls.append("stop")
        if holdsStop { stops.append(stopped) } else { stopped() }
    }
}

/// An input `NativeHoldEngineRecovery` starts again: what the session says
/// of it now, and whether its start fails.
private final class FakeRestartableInput: NativeHoldRestartableInput {
    var state: NativeHoldInputState?
    var failure: Error?
    private(set) var restarts = 0

    init(_ state: NativeHoldInputState?) {
        self.state = state
    }

    func current() -> NativeHoldInputState? { state }

    func restart() throws {
        if let failure { throw failure }
        restarts += 1
    }
}
