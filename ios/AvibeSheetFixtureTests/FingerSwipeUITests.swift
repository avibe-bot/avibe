import XCTest

/// Parameterized real-finger iOS Simulator gesture harness.
///
/// Reads its plan from `AVIBE_FINGER_PLAN_URL` (default `http://127.0.0.1:4190/__plan`),
/// runs real `XCUICoordinate` touches (`tap` and `press(forDuration:thenDragTo:withVelocity:thenHoldForDuration:)`)
/// in both Mobile Safari (`com.apple.mobilesafari`) and the fixture's `WKWebView`
/// (`allowsBackForwardNavigationGestures = true`), requests mid-hold & post-settle
/// framebuffer screenshots from the host controller (`simctl io screenshot`), and
/// records complete DOM pointer/touch/scroll/style telemetry per stroke.
final class FingerSwipeUITests: XCTestCase {
    private let session: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 30
        cfg.timeoutIntervalForResource = 40
        return URLSession(configuration: cfg)
    }()

    private var controlBase: String {
        ProcessInfo.processInfo.environment["AVIBE_FINGER_CONTROL_URL"] ?? "http://127.0.0.1:4190"
    }

    private struct Calibration {
        let method: String
        let offsetX: Double
        let offsetY: Double
        let scaleX: Double
        let scaleY: Double
    }

    private var lastGoodCalibrationBySurface: [String: Calibration] = [:]

    func testRunParameterizedFingerPlan() throws {
        continueAfterFailure = true
        XCUIDevice.shared.orientation = .portrait

        let planURL = ProcessInfo.processInfo.environment["AVIBE_FINGER_PLAN_URL"] ?? "\(controlBase)/__plan"
        let plan = try httpGetJSON(urlString: planURL)
        guard let groups = plan["groups"] as? [[String: Any]] else {
            XCTFail("Plan JSON missing groups array")
            return
        }

        print("[finger] loaded plan with \(groups.count) groups")

        for group in groups {
            let groupId = group["id"] as? String ?? "unknown"
            let version = group["version"] as? String ?? ""
            let surface = group["surface"] as? String ?? "wkwebview"
            let url = group["url"] as? String ?? ""
            let token = group["token"] as? String ?? ""
            let readySelector = group["readySelector"] as? String
            let resetMock = group["resetMock"] as? Bool ?? false
            let orientation = group["orientation"] as? String ?? ""
            let setupSteps = group["setup"] as? [[String: Any]] ?? []
            let strokes = group["strokes"] as? [[String: Any]] ?? []

            XCTContext.runActivity(named: "group:\(groupId)") { _ in
                print("[finger] === GROUP \(groupId) (\(surface)) orientation=\(orientation.isEmpty ? "default" : orientation) ===")
                if orientation == "landscape" {
                    XCUIDevice.shared.orientation = .landscapeLeft
                    Thread.sleep(forTimeInterval: 1.0)
                    lastGoodCalibrationBySurface.removeValue(forKey: surface)
                } else if orientation == "portrait" {
                    XCUIDevice.shared.orientation = .portrait
                    Thread.sleep(forTimeInterval: 0.6)
                    lastGoodCalibrationBySurface.removeValue(forKey: surface)
                }
                if resetMock && !version.isEmpty {
                    _ = try? httpPostJSON(path: "/__reset_mock", body: ["target": version])
                }

                let targetApp = openGroup(surface: surface, url: url, token: token)
                defer {
                    if surface == "wkwebview" {
                        targetApp.terminate()
                    }
                }

                let manualEntry = group["manualEntry"] as? Bool ?? false
                if manualEntry {
                    tapEntryLink(in: targetApp)
                }

                guard waitForPageReady(token: token, readySelector: readySelector, app: targetApp, surface: surface, timeout: 95) else {
                    print("[finger] ERROR group \(groupId) failed to become ready")
                    for stroke in strokes {
                        recordErrorResult(stroke: stroke, error: "Page failed to become ready")
                    }
                    return
                }

                var setupFailed: String? = nil
                for (idx, step) in setupSteps.enumerated() {
                    if let err = runSetupStep(step: step, token: token, app: targetApp, surface: surface) {
                        setupFailed = "setup[\(idx)] failed: \(err)"
                        print("[finger] ERROR \(groupId) \(setupFailed!)")
                        break
                    }
                }
                if let setupFailed {
                    for stroke in strokes {
                        recordErrorResult(stroke: stroke, error: setupFailed)
                    }
                    return
                }

                for stroke in strokes {
                    runStep(stroke: stroke, token: token, app: targetApp, surface: surface, groupReadySelector: readySelector, manualEntry: manualEntry)
                }
            }
        }
    }

    // MARK: - Surface launch & readiness

    private func openGroup(surface: String, url: String, token: String) -> XCUIApplication {
        if surface == "safari" {
            let safari = XCUIApplication(bundleIdentifier: "com.apple.mobilesafari")
            safari.activate()
            dismissSafariFirstRunIfNeeded(in: safari)
            for attempt in 1...3 {
                if let res = try? httpPostJSON(path: "/__openurl", body: ["url": url]),
                   (res["ok"] as? Bool) == true {
                    break
                }
                print("[finger] safari openurl attempt \(attempt) failed, retrying...")
                Thread.sleep(forTimeInterval: 2.0)
            }
            safari.activate()
            dismissSafariFirstRunIfNeeded(in: safari)
            return safari
        } else {
            let app = XCUIApplication()
            app.launchArguments = ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN"]
            app.launchEnvironment["AVIBE_FIXTURE_WEB_URL"] = url
            app.launchEnvironment["AVIBE_FIXTURE_CONTROL_URL"] = controlBase
            app.launchEnvironment["AVIBE_FIXTURE_ALLOW_BACK_FORWARD"] = "1"
            app.launch()
            return app
        }
    }

    private func tapEntryLink(in app: XCUIApplication) {
        let link = app.links["ENTER_FIXTURE"].firstMatch
        if link.waitForExistence(timeout: 15) {
            print("[finger] tapping ENTER_FIXTURE link for real user-gesture history entry")
            link.tap()
        } else {
            print("[finger] ENTER_FIXTURE link AX not found; tapping fallback (200, 180)")
            app.coordinate(withNormalizedOffset: .zero).withOffset(CGVector(dx: 200, dy: 180)).tap()
        }
    }

    private func dismissSafariFirstRunIfNeeded(in safari: XCUIApplication) {
        let labels = ["Continue", "Not Now", "Allow", "Dismiss", "继续", "以后再说", "允许"]
        for _ in 0..<2 {
            var tapped = false
            for label in labels {
                let btn = safari.buttons[label].firstMatch
                if btn.exists && btn.isHittable {
                    btn.tap()
                    tapped = true
                    Thread.sleep(forTimeInterval: 0.4)
                    break
                }
            }
            if !tapped { break }
        }
    }

    private func waitForPageReady(token: String, readySelector: String?, app: XCUIApplication, surface: String, timeout: TimeInterval) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if surface == "safari" {
                dismissSafariFirstRunIfNeeded(in: app)
            }
            if let ready = try? httpGetJSON(urlString: "\(controlBase)/__ready?token=\(urlEncode(token))"),
               (ready["ready"] as? Bool) == true {
                if let readySelector {
                    if let insp = try? queryPage(token: token, cmd: ["type": "inspect", "selector": readySelector]),
                       (insp["targetExists"] as? Bool) == true {
                        Thread.sleep(forTimeInterval: 0.5)
                        return true
                    }
                } else {
                    Thread.sleep(forTimeInterval: 0.5)
                    return true
                }
            }
            Thread.sleep(forTimeInterval: 0.35)
        }
        return false
    }

    // MARK: - Calibration (DOM CSS px -> XCUITest screen pt)

    private func calibrate(token: String, app: XCUIApplication, surface: String, insp: [String: Any]) -> Calibration {
        if let domAnchor = insp["calAnchorRect"] as? [String: Any],
           let domL = domAnchor["left"] as? Double,
           let domT = domAnchor["top"] as? Double,
           let domW = domAnchor["width"] as? Double, domW > 1 {
            let ax = app.webViews.descendants(matching: .any)
                .matching(NSPredicate(format: "label == %@", "FINGER_CAL_ANCHOR")).firstMatch
            if ax.waitForExistence(timeout: 2.5) {
                let f = ax.frame
                if f.width > 1 && f.height > 1 && f.minY >= 0 && f.minY < 900 {
                    let cal = Calibration(
                        method: "calAnchor",
                        offsetX: Double(f.minX) - domL,
                        offsetY: Double(f.minY) - domT,
                        scaleX: 1.0,
                        scaleY: 1.0
                    )
                    lastGoodCalibrationBySurface[surface] = cal
                    return cal
                }
            }
        }

        if let domTitle = insp["dialogTitleRect"] as? [String: Any],
           let titleText = insp["dialogTitleText"] as? String, !titleText.isEmpty,
           let domL = domTitle["left"] as? Double,
           let domT = domTitle["top"] as? Double {
            let ax = app.webViews.descendants(matching: .any)
                .matching(NSPredicate(format: "label == %@", titleText)).firstMatch
            if ax.waitForExistence(timeout: 2.0) {
                let f = ax.frame
                if f.width > 1 && f.height > 1 {
                    let cal = Calibration(
                        method: "dialogTitle",
                        offsetX: Double(f.minX) - domL,
                        offsetY: Double(f.minY) - domT,
                        scaleX: 1.0,
                        scaleY: 1.0
                    )
                    lastGoodCalibrationBySurface[surface] = cal
                    return cal
                }
            }
        }

        if let domLink = insp["firstLinkRect"] as? [String: Any],
           let linkText = insp["firstLinkText"] as? String, !linkText.isEmpty,
           let domL = domLink["left"] as? Double,
           let domT = domLink["top"] as? Double {
            let prefix = String(linkText.prefix(14))
            let ax = app.webViews.descendants(matching: .any)
                .matching(NSPredicate(format: "label CONTAINS %@", prefix)).firstMatch
            if ax.waitForExistence(timeout: 2.0) {
                let f = ax.frame
                if f.width > 1 && f.height > 1 {
                    let cal = Calibration(
                        method: "firstLink(\(prefix))",
                        offsetX: Double(f.minX) - domL,
                        offsetY: Double(f.minY) - domT,
                        scaleX: 1.0,
                        scaleY: 1.0
                    )
                    lastGoodCalibrationBySurface[surface] = cal
                    return cal
                }
            }
        }

        if let cached = lastGoodCalibrationBySurface[surface] {
            return Calibration(
                method: "cached(\(cached.method))",
                offsetX: cached.offsetX,
                offsetY: cached.offsetY,
                scaleX: cached.scaleX,
                scaleY: cached.scaleY
            )
        }

        // Self-calibrating touch probe on a non-interactive heading: measures exact (screen - dom) offset directly from touchstart!
        if let domTitle = insp["dialogTitleRect"] as? [String: Any],
           let domL = domTitle["left"] as? Double,
           let domT = domTitle["top"] as? Double,
           let domW = domTitle["width"] as? Double,
           let domH = domTitle["height"] as? Double,
           domW > 4, domH > 4 {
            let probeScreenX = domL + domW * 0.5
            let probeScreenY = domT + domH * 0.5 + 62.0
            _ = try? queryPage(token: token, cmd: ["type": "clear"])
            app.coordinate(withNormalizedOffset: .zero)
                .withOffset(CGVector(dx: probeScreenX, dy: probeScreenY))
                .tap()
            Thread.sleep(forTimeInterval: 0.2)
            if let afterProbe = try? queryPage(token: token, cmd: ["type": "inspect", "ensureInView": false]),
               let evs = afterProbe["events"] as? [[String: Any]],
               let downEv = evs.first(where: { ($0["type"] as? String) == "touchstart" || ($0["type"] as? String) == "pointerdown" }),
               let ax = downEv["x"] as? Double,
               let ay = downEv["y"] as? Double {
                let cal = Calibration(
                    method: "touchProbe",
                    offsetX: probeScreenX - ax,
                    offsetY: probeScreenY - ay,
                    scaleX: 1.0,
                    scaleY: 1.0
                )
                print("[finger] self-calibrated via touchProbe: offset=(\(cal.offsetX),\(cal.offsetY))")
                lastGoodCalibrationBySurface[surface] = cal
                return cal
            }
        }

        let wf = app.webViews.firstMatch.frame
        return Calibration(
            method: "webViewFrame",
            offsetX: Double(wf.minX),
            offsetY: Double(wf.minY),
            scaleX: 1.0,
            scaleY: 1.0
        )
    }

    private func screenPoint(domX: Double, domY: Double, cal: Calibration) -> CGVector {
        CGVector(dx: cal.offsetX + domX * cal.scaleX, dy: cal.offsetY + domY * cal.scaleY)
    }

    // MARK: - Setup steps

    private func runSetupStep(step: [String: Any], token: String, app: XCUIApplication, surface: String) -> String? {
        let action = step["action"] as? String ?? ""
        if action == "historyBack" {
            _ = try? queryPage(token: token, cmd: ["type": "historyBack"])
            if let waitSel = step["waitSelector"] as? String {
                let deadline = Date().addingTimeInterval(10)
                while Date() < deadline {
                    if let after = try? queryPage(token: token, cmd: ["type": "inspect", "selector": waitSel]),
                       (after["targetExists"] as? Bool) == true {
                        Thread.sleep(forTimeInterval: 0.4)
                        return nil
                    }
                    Thread.sleep(forTimeInterval: 0.25)
                }
                return "waitSelector \(waitSel) timed out after historyBack"
            }
            Thread.sleep(forTimeInterval: 0.6)
            return nil
        }
        var cmd: [String: Any] = ["type": "inspect", "ensureInView": true]
        if action == "tapTab", let tab = step["tab"] as? String {
            cmd["tabTarget"] = tab
            cmd["part"] = "center"
        } else if action == "tap", let selector = step["selector"] as? String {
            cmd["selector"] = selector
            cmd["part"] = step["part"] as? String ?? "center"
            if let idx = step["selectorIndex"] as? Int { cmd["selectorIndex"] = idx }
            if let tm = step["textMatch"] { cmd["textMatch"] = tm }
        } else {
            return "unknown setup action \(action)"
        }

        guard let insp = try? queryPage(token: token, cmd: cmd),
              (insp["targetExists"] as? Bool) == true,
              let pt = insp["point"] as? [String: Any],
              let x = pt["x"] as? Double,
              let y = pt["y"] as? Double else {
            return "setup target not found (\(cmd))"
        }

        let cal = calibrate(token: token, app: app, surface: surface, insp: insp)
        let coord = app.coordinate(withNormalizedOffset: .zero)
            .withOffset(screenPoint(domX: x, domY: y, cal: cal))
        print("[finger] setup \(action) tap dom=(\(x),\(y)) screen=(\(cal.offsetX + x),\(cal.offsetY + y)) cal=\(cal.method)")
        coord.tap()

        if let waitSel = step["waitSelector"] as? String {
            let deadline = Date().addingTimeInterval(10)
            while Date() < deadline {
                if let after = try? queryPage(token: token, cmd: ["type": "inspect", "selector": waitSel]),
                   (after["targetExists"] as? Bool) == true {
                    Thread.sleep(forTimeInterval: 0.4)
                    return nil
                }
                Thread.sleep(forTimeInterval: 0.25)
            }
            return "waitSelector \(waitSel) timed out after \(action)"
        }
        Thread.sleep(forTimeInterval: 0.5)
        return nil
    }

    // MARK: - Step execution (drag, tap, tapPoint)

    private func runStep(stroke: [String: Any], token: String, app: XCUIApplication, surface: String, groupReadySelector: String?, manualEntry: Bool = false) {
        let actionKind = stroke["action"] as? String ?? "drag"
        if actionKind == "tap" || actionKind == "tapPoint" || actionKind == "longPress" {
            runTapStep(stroke: stroke, actionKind: actionKind, token: token, app: app, surface: surface)
        } else {
            runDragStep(stroke: stroke, token: token, app: app, surface: surface, groupReadySelector: groupReadySelector, manualEntry: manualEntry)
        }
    }

    private func runTapStep(stroke: [String: Any], actionKind: String, token: String, app: XCUIApplication, surface: String) {
        let caseId = stroke["caseId"] as? String ?? "tap"
        let selector = stroke["selector"] as? String ?? ""
        let part = stroke["part"] as? String ?? "center"
        let captureAfter = stroke["captureAfter"] as? Bool ?? true
        let waitAfter = stroke["waitAfterSec"] as? Double ?? 0.85

        if (stroke["resetScrollTop"] as? Bool) == true {
            _ = try? queryPage(token: token, cmd: ["type": "scrollTop", "value": 0])
            Thread.sleep(forTimeInterval: 0.2)
        }

        var beforeCmd: [String: Any] = ["type": "inspect", "ensureInView": stroke["ensureInView"] as? Bool ?? false]
        if !selector.isEmpty {
            beforeCmd["selector"] = selector
            beforeCmd["part"] = part
        }
        if let idx = stroke["selectorIndex"] as? Int { beforeCmd["selectorIndex"] = idx }
        if let tm = stroke["textMatch"] { beforeCmd["textMatch"] = tm }
        if let cs = stroke["checkSliderSelector"] as? String { beforeCmd["checkSliderSelector"] = cs }

        var before: [String: Any] = [:]
        let waitTargetSec = stroke["waitTargetSec"] as? Double ?? 0.0
        let targetDeadline = Date().addingTimeInterval(waitTargetSec)
        repeat {
            if let resp = try? queryPage(token: token, cmd: beforeCmd) {
                before = resp
                if actionKind == "tapPoint" || (resp["targetExists"] as? Bool) == true {
                    break
                }
            }
            if Date() >= targetDeadline { break }
            Thread.sleep(forTimeInterval: 0.15)
        } while true
        guard !before.isEmpty else {
            recordErrorResult(stroke: stroke, error: "inspect before tap failed")
            return
        }

        let domX: Double
        let domY: Double
        if actionKind == "tapPoint" {
            domX = stroke["domX"] as? Double ?? 200.0
            domY = stroke["domY"] as? Double ?? 100.0
        } else {
            guard (before["targetExists"] as? Bool) == true,
                  let pt = before["point"] as? [String: Any],
                  let x = pt["x"] as? Double,
                  let y = pt["y"] as? Double else {
                recordErrorResult(stroke: stroke, error: "tap target not found: \(selector) \(stroke["textMatch"] ?? "")")
                return
            }
            domX = x
            domY = y
        }

        let scrollBefore = before["scrollTop"] as? Double ?? 0
        let fastTap = stroke["fastTap"] as? Bool ?? false
        let reuseCal = (stroke["reuseCal"] as? Bool ?? false) || fastTap
        let cal: Calibration
        if reuseCal, let cached = lastGoodCalibrationBySurface[surface] {
            cal = Calibration(
                method: "fastCached(\(cached.method))",
                offsetX: cached.offsetX,
                offsetY: cached.offsetY,
                scaleX: cached.scaleX,
                scaleY: cached.scaleY
            )
        } else {
            cal = calibrate(token: token, app: app, surface: surface, insp: before)
        }
        let clearResp = try? queryPage(token: token, cmd: ["type": "clear"])

        // When `fastTap` is set (e.g. tapping 「撤销」 inside a 6s animated toast in WKWebView),
        // synthesize the real screen touch via SpringBoard's root coordinate so XCUITest does not
        // block ~10s waiting for the WKWebView's CSS/FlipList animation quiescence.
        let tapOwner = fastTap ? XCUIApplication(bundleIdentifier: "com.apple.springboard") : app
        let coord = tapOwner.coordinate(withNormalizedOffset: .zero)
            .withOffset(screenPoint(domX: domX, domY: domY, cal: cal))
        let xcuiStartWallMs = Date().timeIntervalSince1970 * 1000.0
        if actionKind == "longPress" {
            let holdSec = stroke["holdDuration"] as? Double ?? 0.72
            print("[finger] LONG_PRESS \(caseId) hold=\(holdSec)s cal=\(cal.method)(+\(cal.offsetX),+\(cal.offsetY)) dom=(\(domX),\(domY))")
            coord.press(forDuration: holdSec)
        } else {
            print("[finger] TAP \(caseId) fast=\(fastTap) cal=\(cal.method)(+\(cal.offsetX),+\(cal.offsetY)) dom=(\(domX),\(domY))")
            coord.tap()
        }
        let xcuiEndWallMs = Date().timeIntervalSince1970 * 1000.0

        if let waitSel = stroke["waitSelector"] as? String {
            let deadline = Date().addingTimeInterval(6.0)
            while Date() < deadline {
                if let chk = try? queryPage(token: token, cmd: ["type": "inspect", "selector": waitSel]),
                   (chk["targetExists"] as? Bool) == true {
                    break
                }
                Thread.sleep(forTimeInterval: 0.25)
            }
        }
        Thread.sleep(forTimeInterval: waitAfter)

        if captureAfter {
            _ = try? httpPostJSON(path: "/__shot", body: ["name": "\(caseId)-after"])
        }

        var afterCmd: [String: Any] = ["type": "inspect", "ensureInView": false]
        if let inspectSel = (stroke["inspectAfterSelector"] as? String) ?? (selector.isEmpty ? nil : selector) {
            afterCmd["selector"] = inspectSel
        }
        if let cs = stroke["checkSliderSelector"] as? String { afterCmd["checkSliderSelector"] = cs }
        let after = (try? queryPage(token: token, cmd: afterCmd)) ?? [:]

        var result = buildResult(
            stroke: stroke,
            actionKind: actionKind,
            surface: surface,
            cal: cal,
            startDomX: domX,
            startDomY: domY,
            endDomX: domX,
            endDomY: domY,
            scrollBefore: scrollBefore,
            unreadBefore: before["rowUnread"] as? Bool,
            before: before,
            after: after
        )
        result["xcuiStartWallMs"] = xcuiStartWallMs
        result["xcuiEndWallMs"] = xcuiEndWallMs
        result["clearClock"] = clearResp ?? [:]
        _ = try? httpPostJSON(path: "/__result", body: result)

        if (stroke["autoDismissDialog"] as? Bool ?? false) && (after["dialogVisible"] as? Bool) == true {
            dismissModalIfOpen(token: token, app: app, surface: surface)
        }

        if (after["chatOpened"] as? Bool) == true && (stroke["autoBackOnChat"] as? Bool ?? false) {
            let returnSel = stroke["returnSelector"] as? String ?? "[data-inbox-session-id], a[data-topic]"
            _ = runSetupStep(
                step: ["action": "historyBack", "waitSelector": returnSel],
                token: token,
                app: app,
                surface: surface
            )
        }
    }

    private func runDragStep(stroke: [String: Any], token: String, app: XCUIApplication, surface: String, groupReadySelector: String? = nil, manualEntry: Bool = false, attempt: Int = 1) {
        let caseId = stroke["caseId"] as? String ?? "case"
        let selector = stroke["selector"] as? String ?? ""
        let part = stroke["part"] as? String ?? "center"
        let pressDuration = stroke["pressDuration"] as? Double ?? 0.05
        let holdDuration = stroke["holdDuration"] as? Double ?? 1.5
        let captureDuring = stroke["captureDuring"] as? Bool ?? true
        let captureAfter = stroke["captureAfter"] as? Bool ?? true
        let resetScrollTop = stroke["resetScrollTop"] as? Bool ?? false
        let waitAfter = stroke["waitAfterSec"] as? Double ?? 0.85
        let autoDismissDialog = stroke["autoDismissDialog"] as? Bool ?? false

        if autoDismissDialog {
            dismissModalIfOpen(token: token, app: app, surface: surface)
        }

        if let scrollVal = stroke["scrollTopValue"] as? Double {
            _ = try? queryPage(token: token, cmd: ["type": "scrollTop", "value": scrollVal])
            Thread.sleep(forTimeInterval: 0.25)
        } else if resetScrollTop {
            _ = try? queryPage(token: token, cmd: ["type": "scrollTop", "value": 0])
            Thread.sleep(forTimeInterval: 0.2)
        }

        var beforeCmd: [String: Any] = [
            "type": "inspect",
            "selector": selector,
            "part": part,
            "ensureInView": !resetScrollTop && stroke["scrollTopValue"] == nil && (stroke["ensureInView"] as? Bool ?? true),
        ]
        if let idx = stroke["selectorIndex"] as? Int { beforeCmd["selectorIndex"] = idx }
        if let cs = stroke["checkSliderSelector"] as? String { beforeCmd["checkSliderSelector"] = cs }

        guard let before = try? queryPage(token: token, cmd: beforeCmd) else {
            recordErrorResult(stroke: stroke, error: "inspect before stroke failed")
            return
        }

        let useEndHandle = stroke["startFromSelectionEndHandle"] as? Bool ?? false
        var startDomX: Double
        var startDomY: Double
        var rowW: Double = 340.0
        if useEndHandle {
            guard let selRange = before["selectionRange"] as? [String: Any],
                  let hPt = selRange["endHandleDom"] as? [String: Any],
                  let hx = hPt["x"] as? Double,
                  let hy = hPt["y"] as? Double else {
                recordErrorResult(stroke: stroke, error: "No active selection endHandleDom before handle drag")
                return
            }
            startDomX = hx + (stroke["handleOffsetX"] as? Double ?? 0.0)
            startDomY = hy + (stroke["handleOffsetY"] as? Double ?? 0.0)
        } else {
            guard (before["targetExists"] as? Bool) == true,
                  let rect = before["targetRect"] as? [String: Any],
                  let w = rect["width"] as? Double,
                  let pt = before["point"] as? [String: Any],
                  let rawStartDomX = pt["x"] as? Double,
                  let rawStartDomY = pt["y"] as? Double else {
                recordErrorResult(stroke: stroke, error: "target \(selector) missing before stroke")
                return
            }
            rowW = w
            startDomX = rawStartDomX
            startDomY = rawStartDomY
        }

        let viewportW = (before["viewport"] as? [String: Any])?["width"] as? Double ?? 402.0
        let viewportH = (before["viewport"] as? [String: Any])?["height"] as? Double ?? 800.0
        let scrollBefore = before["scrollTop"] as? Double ?? 0

        // Optional exact distance from right edge of the viewport (e.g. 5, 15, 25, 40 px).
        if let rightInset = stroke["startRightInsetPx"] as? Double {
            startDomX = viewportW - rightInset
        }

        let reuseCal = stroke["reuseCal"] as? Bool ?? false
        let cal: Calibration
        if reuseCal, let cached = lastGoodCalibrationBySurface[surface] {
            cal = Calibration(
                method: "fastCached(\(cached.method))",
                offsetX: cached.offsetX,
                offsetY: cached.offsetY,
                scaleX: cached.scaleX,
                scaleY: cached.scaleY
            )
        } else {
            cal = calibrate(token: token, app: app, surface: surface, insp: before)
        }

        // Optional exact screen X coordinate from the physical left edge (e.g. x = 2, 6, 10, ..., 60 px).
        if let screenX = stroke["startScreenXPx"] as? Double {
            startDomX = screenX - cal.offsetX
        }

        var endDomX: Double
        var endDomY: Double
        if let endSel = stroke["endSelector"] as? String {
            var endCmd: [String: Any] = [
                "type": "inspect",
                "selector": endSel,
                "part": stroke["endPart"] as? String ?? "center",
                "ensureInView": false,
            ]
            if let eIdx = stroke["endSelectorIndex"] as? Int { endCmd["selectorIndex"] = eIdx }
            if let endInsp = try? queryPage(token: token, cmd: endCmd),
               let ePt = endInsp["point"] as? [String: Any],
               let ex = ePt["x"] as? Double,
               let ey = ePt["y"] as? Double {
                endDomX = (stroke["keepStartX"] as? Bool ?? true) ? startDomX : ex
                endDomY = ey + (stroke["endOffsetY"] as? Double ?? 0)
            } else {
                recordErrorResult(stroke: stroke, error: "endSelector \(endSel) missing")
                return
            }
        } else {
            let rawDx: Double
            if let dxFrac = stroke["dxFrac"] as? Double {
                rawDx = rowW * dxFrac
            } else {
                rawDx = stroke["dxPx"] as? Double ?? 0
            }
            let rawDy = stroke["dyPx"] as? Double ?? 0
            endDomX = min(max(startDomX + rawDx, 16.0), viewportW - 16.0)
            endDomY = min(max(startDomY + rawDy, 60.0), viewportH - 36.0)
        }

        let startVec = screenPoint(domX: startDomX, domY: startDomY, cal: cal)
        let endVec = screenPoint(domX: endDomX, domY: endDomY, cal: cal)

        let dragDist = hypot(endDomX - startDomX, endDomY - startDomY)
        let velocity: XCUIGestureVelocity
        let estSpeedPtPerSec: Double
        if let vNum = stroke["velocityPxPerSec"] as? Double, vNum > 0 {
            velocity = XCUIGestureVelocity(rawValue: CGFloat(vNum))
            estSpeedPtPerSec = vNum
        } else {
            let velocityStr = stroke["velocity"] as? String ?? "slow"
            switch velocityStr {
            case "fast":
                velocity = .fast
                estSpeedPtPerSec = 900.0
            case "default":
                velocity = .default
                estSpeedPtPerSec = 500.0
            default:
                velocity = .slow
                estSpeedPtPerSec = 200.0
            }
        }

        // Optional momentum pre-flick to catch a list while it is still rolling.
        let useSpringboard = stroke["useSpringboard"] as? Bool ?? false
        if let preFlick = stroke["preFlick"] as? [String: Any] {
            let flickDy = preFlick["dyPx"] as? Double ?? 260.0
            let flickVel = preFlick["velocityPxPerSec"] as? Double ?? 2200.0
            let delayAfterMs = preFlick["delayAfterMs"] as? Double ?? 40.0
            let sb = XCUIApplication(bundleIdentifier: "com.apple.springboard")
            let fStart = sb.coordinate(withNormalizedOffset: .zero)
                .withOffset(screenPoint(domX: viewportW * 0.5, domY: 320.0, cal: cal))
            let fEnd = sb.coordinate(withNormalizedOffset: .zero)
                .withOffset(screenPoint(domX: viewportW * 0.5, domY: 320.0 + flickDy, cal: cal))
            fStart.press(
                forDuration: 0.01,
                thenDragTo: fEnd,
                withVelocity: XCUIGestureVelocity(rawValue: CGFloat(flickVel)),
                thenHoldForDuration: 0.0
            )
            if delayAfterMs > 0 {
                Thread.sleep(forTimeInterval: delayAfterMs / 1000.0)
            }
        }

        let clearResp = try? queryPage(token: token, cmd: ["type": "clear"])

        let duringDelayMs = Int((pressDuration + (dragDist / estSpeedPtPerSec) + min(holdDuration * 0.45, 0.70)) * 1000.0)
        if captureDuring {
            _ = try? httpPostJSON(path: "/__arm_during", body: [
                "caseId": caseId,
                "token": token,
                "delayMs": duringDelayMs,
            ])
        }

        print("[finger] DRAG \(caseId) cal=\(cal.method)(+\(cal.offsetX),+\(cal.offsetY)) dom=(\(startDomX),\(startDomY))->(\(endDomX),\(endDomY)) v=\(Int(estSpeedPtPerSec)) press=\(pressDuration)s hold=\(holdDuration)s")

        let dragOwner = useSpringboard ? XCUIApplication(bundleIdentifier: "com.apple.springboard") : app
        let startCoord = dragOwner.coordinate(withNormalizedOffset: .zero).withOffset(startVec)
        let endCoord = dragOwner.coordinate(withNormalizedOffset: .zero).withOffset(endVec)
        let xcuiStartWallMs = Date().timeIntervalSince1970 * 1000.0
        startCoord.press(
            forDuration: pressDuration,
            thenDragTo: endCoord,
            withVelocity: velocity,
            thenHoldForDuration: holdDuration
        )
        let xcuiEndWallMs = Date().timeIntervalSince1970 * 1000.0

        Thread.sleep(forTimeInterval: waitAfter)

        if captureAfter {
            _ = try? httpPostJSON(path: "/__shot", body: ["name": "\(caseId)-after"])
        }

        var afterCmd: [String: Any] = [
            "type": "inspect",
            "selector": (stroke["inspectAfterSelector"] as? String) ?? selector,
            "part": part,
            "ensureInView": false,
        ]
        if let idx = stroke["selectorIndex"] as? Int { afterCmd["selectorIndex"] = idx }
        if let cs = stroke["checkSliderSelector"] as? String { afterCmd["checkSliderSelector"] = cs }
        let after = (try? queryPage(token: token, cmd: afterCmd)) ?? [:]

        // If a cold simulator CPU stall delayed m1 past 480ms and popped the long-press action sheet,
        // dismiss it cleanly and retry this stroke once so a single runner hiccup never poisons the series.
        if autoDismissDialog && (after["dialogVisible"] as? Bool) == true {
            print("[finger] spurious long-press dialog opened during \(caseId) (attempt \(attempt)); dismissing...")
            dismissModalIfOpen(token: token, app: app, surface: surface)
            if attempt < 2 {
                runDragStep(stroke: stroke, token: token, app: app, surface: surface, groupReadySelector: groupReadySelector, manualEntry: manualEntry, attempt: attempt + 1)
                return
            }
        }

        var result = buildResult(
            stroke: stroke,
            actionKind: "drag",
            surface: surface,
            cal: cal,
            startDomX: startDomX,
            startDomY: startDomY,
            endDomX: endDomX,
            endDomY: endDomY,
            scrollBefore: scrollBefore,
            unreadBefore: before["rowUnread"] as? Bool,
            before: before,
            after: after
        )
        result["xcuiStartWallMs"] = xcuiStartWallMs
        result["xcuiEndWallMs"] = xcuiEndWallMs
        result["clearClock"] = clearResp ?? [:]
        _ = try? httpPostJSON(path: "/__result", body: result)

        if (after["backNavigated"] as? Bool) == true {
            print("[finger] \(caseId) triggered Back navigation; resuming forward to target page...")
            _ = try? httpPostJSON(path: "/__resume_from_back", body: ["token": token])
            if manualEntry {
                Thread.sleep(forTimeInterval: 0.4)
                tapEntryLink(in: app)
            }
            _ = waitForPageReady(token: token, readySelector: groupReadySelector, app: app, surface: surface, timeout: 30)
        } else if (after["chatOpened"] as? Bool) == true && (stroke["autoBackOnChat"] as? Bool ?? false) {
            let returnSel = stroke["returnSelector"] as? String ?? "[data-inbox-session-id], a[data-topic]"
            _ = runSetupStep(
                step: ["action": "historyBack", "waitSelector": returnSel],
                token: token,
                app: app,
                surface: surface
            )
        }
    }

    private func dismissModalIfOpen(token: String, app: XCUIApplication, surface: String) {
        guard let chk = try? queryPage(token: token, cmd: ["type": "inspect", "ensureInView": false]),
              (chk["dialogVisible"] as? Bool) == true else {
            return
        }
        let cal = lastGoodCalibrationBySurface[surface] ?? calibrate(token: token, app: app, surface: surface, insp: chk)
        let scrimCoord = app.coordinate(withNormalizedOffset: .zero)
            .withOffset(screenPoint(domX: 200.0, domY: 110.0, cal: cal))
        scrimCoord.tap()
        Thread.sleep(forTimeInterval: 0.45)
    }

    private func buildResult(
        stroke: [String: Any],
        actionKind: String,
        surface: String,
        cal: Calibration,
        startDomX: Double,
        startDomY: Double,
        endDomX: Double,
        endDomY: Double,
        scrollBefore: Double,
        unreadBefore: Bool?,
        before: [String: Any],
        after: [String: Any]
    ) -> [String: Any] {
        let caseId = stroke["caseId"] as? String ?? "case"
        let events = after["events"] as? [[String: Any]] ?? []
        let maxAbsTx = after["maxAbsTx"] as? Double ?? 0
        let sliderTxAfter = after["sliderTx"] as? Double ?? 0
        let scrollAfter = after["scrollTop"] as? Double ?? scrollBefore
        let scrollDelta = scrollAfter - scrollBefore
        let rowExistsAfter = after["targetExists"] as? Bool ?? false
        let chatOpened = after["chatOpened"] as? Bool ?? false
        let backNavigated = after["backNavigated"] as? Bool ?? false
        let forwardNavigated = after["forwardNavigated"] as? Bool ?? false
        let duringCap = after["duringCapture"] as? [String: Any]
        let duringLive = duringCap?["liveBeforeShot"] as? [String: Any]

        // Strict target-hit verification: fail loudly if actual touchstart/pointerdown landed off the planned target!
        // Skip for preFlick catch-while-rolling strokes where target row is moving under momentum.
        var hitMismatch: String? = nil
        if !forwardNavigated && !backNavigated && actionKind != "tapPoint" && stroke["preFlick"] == nil && (stroke["skipHitCheck"] as? Bool ?? false) == false {
            let downEv = events.first(where: { ($0["type"] as? String) == "touchstart" || ($0["type"] as? String) == "pointerdown" })
            if let ax = downEv?["x"] as? Double, let ay = downEv?["y"] as? Double {
                let dxErr = abs(ax - startDomX)
                let dyErr = abs(ay - startDomY)
                if dxErr > 10.0 || dyErr > 10.0 {
                    hitMismatch = String(format: "planned=(%.1f,%.1f) actual=(%.1f,%.1f) delta=(%.1f,%.1f)", startDomX, startDomY, ax, ay, ax - startDomX, ay - startDomY)
                    print("[finger] HIT MISMATCH \(caseId): \(hitMismatch!)")
                    XCTFail("HIT MISMATCH on \(caseId): \(hitMismatch!)")
                }
            }
        }

        var outcomeParts: [String] = []
        if let hitMismatch {
            outcomeParts.append("MISSED_TARGET(\(hitMismatch))")
        }
        if forwardNavigated {
            outcomeParts.append("FORWARD_NAV")
        } else if backNavigated {
            outcomeParts.append("BACK_NAV")
        } else if actionKind != "drag" {
            outcomeParts.append(rowExistsAfter ? "tapped(present)" : "tapped(gone)")
        } else if abs(sliderTxAfter) >= 40 {
            outcomeParts.append("stayed-open(\(sliderTxAfter))")
        } else if abs(maxAbsTx) >= 8 && abs(sliderTxAfter) < 2 {
            outcomeParts.append("followed+sprang-back")
        } else if abs(maxAbsTx) >= 8 {
            outcomeParts.append("moved(\(sliderTxAfter))")
        } else {
            outcomeParts.append("still")
        }

        let computedAtDown = after["computedAtDown"] as? [String: Any]
        let flipStyle = computedAtDown?["flip"] as? [String: Any]
        let computedTouchAction = (flipStyle?["touchAction"] as? String) ?? (before["flipTouchAction"] as? String) ?? ""

        return [
            "caseId": caseId,
            "bucket": stroke["bucket"] ?? "",
            "angleDeg": stroke["angleDeg"] as Any,
            "speedLabel": stroke["speedLabel"] ?? "",
            "version": stroke["version"] ?? "",
            "surface": surface,
            "actionKind": actionKind,
            "label": stroke["label"] ?? "",
            "selector": stroke["selector"] ?? "",
            "calibration": ["method": cal.method, "offsetX": cal.offsetX, "offsetY": cal.offsetY],
            "plannedDomStart": ["x": startDomX, "y": startDomY],
            "plannedDomEnd": ["x": endDomX, "y": endDomY],
            "pathname": after["pathname"] ?? "",
            "hash": after["hash"] ?? "",
            "rowExistsAfter": rowExistsAfter,
            "unreadBefore": unreadBefore as Any,
            "unreadAfter": after["rowUnread"] as Any,
            "rowIndexBefore": before["rowIndex"] as Any,
            "rowIndex": after["rowIndex"] as Any,
            "rowBadgeText": after["rowBadgeText"] ?? "",
            "swipeSideModeBefore": before["swipeSideMode"] as Any,
            "swipeSideLabelBefore": before["swipeSideLabel"] ?? "",
            "swipeSideLabel": after["swipeSideLabel"] ?? "",
            "maxAbsTx": maxAbsTx,
            "sliderTxAfter": sliderTxAfter,
            "checkSliderTx": after["checkSliderTx"] as Any,
            "duringLive": duringLive as Any,
            "outcome": outcomeParts.joined(separator: "+"),
            "chatOpened": chatOpened,
            "backNavigated": backNavigated,
            "forwardNavigated": forwardNavigated,
            "scrollBefore": scrollBefore,
            "scrollAfter": scrollAfter,
            "scrollDelta": scrollDelta,
            "touchStartScrollTop": after["touchStartScrollTop"] as Any,
            "scrollHeight": after["scrollHeight"] ?? 0,
            "clientHeight": after["clientHeight"] ?? 0,
            "firstFiveTouchMoves": after["firstFiveTouchMoves"] ?? [],
            "catalogScrollTop": after["catalogScrollTop"] as Any,
            "dialogVisible": after["dialogVisible"] ?? false,
            "dialogOpenCount": after["dialogOpenCount"] ?? 0,
            "dialogText": after["dialogText"] ?? "",
            "dialogActionLabels": after["dialogActionLabels"] ?? [],
            "activeElementDesc": after["activeElementDesc"] as Any,
            "selectionText": after["selectionText"] ?? "",
            "maxSelectionLen": after["maxSelectionLen"] ?? 0,
            "maxSelectionText": after["maxSelectionText"] ?? "",
            "draftQuoteText": after["draftQuoteText"] ?? "",
            "selectionRangeBefore": before["selectionRange"] as Any,
            "selectionRangeAfter": after["selectionRange"] as Any,
            "selectionToolbarVisible": after["selectionToolbarVisible"] ?? false,
            "selectionToolbarElId": after["selectionToolbarElId"] as Any,
            "selectionToolbarRect": after["selectionToolbarRect"] as Any,
            "selectionToolbarTimeline": after["selectionToolbarTimeline"] ?? [],
            "selectionChanges": after["selectionChanges"] ?? [],
            "perfTimeOrigin": after["perfTimeOrigin"] as Any,
            "nativeTouchEvents": after["nativeTouchEvents"] ?? [],
            "underTodoBubbleId": before["underTodoBubbleId"] as Any,
            "underKeepBubbleId": before["underKeepBubbleId"] as Any,
            "underQuoteBubbleId": before["underQuoteBubbleId"] as Any,
            "messageBarVisible": after["messageBarVisible"] ?? false,
            "messageBarEverOpened": after["messageBarEverOpened"] ?? false,
            "messageBarOpenedDelayMs": after["messageBarOpenedDelayMs"] as Any,
            "navState": after["navState"] as Any,
            "edgePanEvents": after["edgePanEvents"] ?? [],
            "viewport": after["viewport"] ?? [:],
            "targetRectBefore": before["targetRect"] ?? [:],
            "sheetTranslateY": after["sheetTranslateY"] ?? 0,
            "toastText": after["toastText"] ?? "",
            "undoButtonVisible": after["undoButtonVisible"] ?? false,
            "windowDragging": after["windowDragging"] ?? false,
            "dragOverlayCount": after["dragOverlayCount"] ?? 0,
            "catalogOrder": after["catalogOrder"] ?? [],
            "routeOrder": after["routeOrder"] ?? [],
            "orderOrder": after["orderOrder"] ?? [],
            "projectOrder": after["projectOrder"] ?? [],
            "hitMismatch": hitMismatch as Any,
            "swipeActionBtns": after["swipeActionBtns"] ?? [],
            "computedTouchAction": computedTouchAction,
            "computedAtDown": computedAtDown ?? [:],
            "events": events,
        ]
    }

    private func recordErrorResult(stroke: [String: Any], error: String) {
        let result: [String: Any] = [
            "caseId": stroke["caseId"] ?? "unknown",
            "version": stroke["version"] ?? "",
            "surface": stroke["surface"] ?? "",
            "label": stroke["label"] ?? "",
            "maxAbsTx": 0,
            "outcome": "ERROR",
            "chatOpened": false,
            "forwardNavigated": false,
            "backNavigated": false,
            "scrollDelta": 0,
            "error": error,
            "events": [],
        ]
        _ = try? httpPostJSON(path: "/__result", body: result)
    }

    // MARK: - HTTP helpers

    private func queryPage(token: String, cmd: [String: Any]) throws -> [String: Any] {
        try httpPostJSON(path: "/__query", body: ["token": token, "cmd": cmd])
    }

    private func httpGetJSON(urlString: String) throws -> [String: Any] {
        guard let url = URL(string: urlString) else {
            throw NSError(domain: "FingerSwipe", code: 1, userInfo: [NSLocalizedDescriptionKey: "Bad URL \(urlString)"])
        }
        var request = URLRequest(url: url)
        request.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        return try performSyncJSON(request: request)
    }

    private func httpPostJSON(path: String, body: [String: Any]) throws -> [String: Any] {
        guard let url = URL(string: "\(controlBase)\(path)") else {
            throw NSError(domain: "FingerSwipe", code: 2, userInfo: [NSLocalizedDescriptionKey: "Bad path \(path)"])
        }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: body)
        return try performSyncJSON(request: request)
    }

    private func performSyncJSON(request: URLRequest) throws -> [String: Any] {
        var req = request
        req.setValue("close", forHTTPHeaderField: "Connection")
        var lastErr: Error? = nil
        for attempt in 1...2 {
            let sem = DispatchSemaphore(value: 0)
            var outData: Data?
            var outErr: Error?
            session.dataTask(with: req) { data, _, err in
                outData = data
                outErr = err
                sem.signal()
            }.resume()
            _ = sem.wait(timeout: .now() + 35)
            if let outErr {
                lastErr = outErr
                if attempt < 2 {
                    Thread.sleep(forTimeInterval: 0.2)
                    continue
                }
                throw outErr
            }
            guard let data = outData,
                  let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                throw NSError(domain: "FingerSwipe", code: 3, userInfo: [NSLocalizedDescriptionKey: "Invalid JSON response"])
            }
            return obj
        }
        throw lastErr ?? NSError(domain: "FingerSwipe", code: 4, userInfo: [NSLocalizedDescriptionKey: "Request failed"])
    }

    private func urlEncode(_ s: String) -> String {
        s.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? s
    }
}
