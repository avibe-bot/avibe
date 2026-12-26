import Foundation
import XCTest

final class PasskeyProbeUITests: XCTestCase {
    private var port: String = "18765"
    private let safari = XCUIApplication(bundleIdentifier: "com.apple.mobilesafari")
    private let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
    private let passwords = XCUIApplication(bundleIdentifier: "com.apple.Passwords")

    override func setUp() {
        super.setUp()
        continueAfterFailure = true
        if let envPort = ProcessInfo.processInfo.environment["PROBE_PORT"], !envPort.isEmpty {
            port = envPort
        }
    }

    // MARK: - Host HTTP Helpers

    private func hostRequest(_ method: String, path: String, body: Data? = nil, contentType: String = "text/plain; charset=utf-8") -> (Int, Data) {
        guard let url = URL(string: "http://127.0.0.1:\(port)\(path)") else {
            return (0, Data())
        }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.timeoutInterval = 50
        if let body = body {
            req.httpBody = body
            req.setValue(contentType, forHTTPHeaderField: "Content-Type")
        }
        let sem = DispatchSemaphore(value: 0)
        var status = 0
        var respData = Data()
        URLSession.shared.dataTask(with: req) { data, response, _ in
            if let http = response as? HTTPURLResponse {
                status = http.statusCode
            }
            if let data = data {
                respData = data
            }
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + 55)
        return (status, respData)
    }

    private func log(_ msg: String) {
        print("[probe-ui] \(msg)")
        _ = hostRequest("POST", path: "/api/log", body: Data(msg.utf8))
    }

    private func saveKV(_ dict: [String: String]) {
        guard let data = try? JSONSerialization.data(withJSONObject: dict) else { return }
        _ = hostRequest("POST", path: "/api/kv", body: data, contentType: "application/json")
    }

    private func loadKV() -> [String: String] {
        let (code, data) = hostRequest("GET", path: "/api/kv")
        guard code == 200,
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return [:]
        }
        var out: [String: String] = [:]
        for (k, v) in obj {
            if let s = v as? String {
                out[k] = s
            }
        }
        return out
    }

    private func screenshot(_ name: String) {
        let encoded = name.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? name
        _ = hostRequest("POST", path: "/api/sim/screenshot?name=\(encoded)")
    }

    private func openURL(_ urlString: String) {
        var allowed = CharacterSet.urlQueryAllowed
        allowed.remove(charactersIn: "&=?#+")
        let encoded = urlString.addingPercentEncoding(withAllowedCharacters: allowed) ?? urlString
        for attempt in 1...3 {
            let (code, _) = hostRequest("POST", path: "/api/sim/open?url=\(encoded)")
            log("openURL attempt=\(attempt) status=\(code) url=\(urlString.components(separatedBy: "#").first ?? urlString)")
            if code == 200 {
                return
            }
            sleep(2)
        }
    }

    private func triggerBiometricsMatch() {
        let (code, data) = hostRequest("POST", path: "/api/sim/biometrics/match")
        let txt = String(data: data, encoding: .utf8) ?? ""
        log("biometricsMatch status=\(code) body=\(txt)")
    }

    private func fetchReport(seq: Int) -> [String: Any]? {
        let (code, data) = hostRequest("GET", path: "/api/report?seq=\(seq)")
        guard code == 200,
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let found = obj["found"] as? Bool, found,
              let report = obj["report"] as? [String: Any] else {
            return nil
        }
        return report
    }

    // MARK: - AX & Screen Helpers

    private func collectTexts(from app: XCUIApplication, includeCells: Bool = false, limit: Int = 55) -> [String] {
        var items: [String] = []
        var seen = Set<String>()
        func add(_ kind: String, _ raw: String) {
            let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                .replacingOccurrences(of: "\n", with: " | ")
            guard !trimmed.isEmpty, items.count < limit else { return }
            let clipped = String(trimmed.prefix(160))
            let entry = "\(kind):\(clipped)"
            if !seen.contains(entry) {
                seen.insert(entry)
                items.append(entry)
            }
        }
        for el in app.alerts.allElementsBoundByIndex.prefix(5) where el.exists {
            add("alert", el.label)
        }
        for el in app.sheets.allElementsBoundByIndex.prefix(5) where el.exists {
            add("sheet", el.label)
        }
        for el in app.navigationBars.allElementsBoundByIndex.prefix(5) where el.exists {
            add("nav", el.identifier.isEmpty ? el.label : el.identifier)
        }
        if includeCells {
            for el in app.cells.allElementsBoundByIndex.prefix(25) where el.exists {
                if !el.label.isEmpty {
                    add("cell", el.label)
                }
            }
        }
        for el in app.staticTexts.allElementsBoundByIndex.prefix(35) where el.exists {
            add("text", el.label)
        }
        for el in app.buttons.allElementsBoundByIndex.prefix(35) where el.exists {
            add("btn", el.label)
        }
        return items
    }

    private func dumpScreen(_ tag: String, includePasswords: Bool = false, saveShot: Bool = true) -> [String] {
        if saveShot {
            screenshot(tag)
        }
        let sbTexts = collectTexts(from: springboard)
        log("DUMP[\(tag)] springboard(\(sbTexts.count)): \(sbTexts.joined(separator: " ; "))")

        var all = sbTexts
        if safari.state == .runningForeground {
            let sfTexts = collectTexts(from: safari)
            log("DUMP[\(tag)] safari(\(sfTexts.count)): \(sfTexts.joined(separator: " ; "))")
            all.append(contentsOf: sfTexts)
        }
        if includePasswords && passwords.state == .runningForeground {
            let pwTexts = collectTexts(from: passwords, includeCells: true)
            log("DUMP[\(tag)] passwords(\(pwTexts.count)): \(pwTexts.joined(separator: " ; "))")
            all.append(contentsOf: pwTexts)
        }
        for bid in ["com.apple.CoreAuthUI", "com.apple.AuthenticationServicesUI"] {
            let extra = XCUIApplication(bundleIdentifier: bid)
            if extra.state == .runningForeground {
                let texts = collectTexts(from: extra)
                log("DUMP[\(tag)] \(bid)(\(texts.count)): \(texts.joined(separator: " ; "))")
                all.append(contentsOf: texts)
            }
        }
        return all
    }

    private func findRunButton() -> XCUIElement? {
        let directBtn = safari.buttons["RUN_PROBE"].firstMatch
        if directBtn.exists && directBtn.isHittable {
            return directBtn
        }
        let webAny = safari.webViews.descendants(matching: .any)
            .matching(NSPredicate(format: "label == %@", "RUN_PROBE")).firstMatch
        if webAny.exists && webAny.isHittable {
            return webAny
        }
        if directBtn.exists {
            return directBtn
        }
        if webAny.exists {
            return webAny
        }
        return nil
    }

    private func tapRunButton(url: String, timeout: TimeInterval, prefix: String) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        var handledWelcome = false
        var retriedOpen = false
        var readySeenAt: Date? = nil
        while Date() < deadline {
            if let btn = findRunButton() {
                log("tapping RUN_PROBE (AX) for \(prefix)")
                btn.tap()
                return true
            }
            let readyText = safari.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "STATUS=READY")).firstMatch
            if readyText.exists {
                if readySeenAt == nil {
                    readySeenAt = Date()
                } else if Date().timeIntervalSince(readySeenAt!) > 4.0 {
                    let frame = readyText.frame
                    if frame.height > 0 && frame.minY > 90 {
                        let tapY = max(120, frame.minY - 50)
                        log("tapping RUN_PROBE (coord fallback x=\(Int(safari.frame.midX)) y=\(Int(tapY))) for \(prefix)")
                        safari.coordinate(withNormalizedOffset: CGVector(dx: 0, dy: 0))
                            .withOffset(CGVector(dx: safari.frame.midX, dy: tapY))
                            .tap()
                        return true
                    }
                }
            } else if !retriedOpen && Date() > deadline.addingTimeInterval(-(timeout - 8.0)) {
                retriedOpen = true
                log("re-issuing openURL because page not loaded yet for \(prefix)")
                openURL(url)
            }
            if !handledWelcome && Date() > deadline.addingTimeInterval(-(timeout - 6.0)) {
                handledWelcome = true
                _ = dumpScreen("\(prefix)-wait-safari")
                for label in ["Continue", "Not Now", "Close", "Dismiss"] {
                    let b = safari.buttons[label].firstMatch
                    if b.exists && b.isHittable {
                        log("dismissing safari prompt button=\(label)")
                        b.tap()
                        sleep(1)
                        break
                    }
                }
            }
            RunLoop.current.run(until: Date().addingTimeInterval(0.5))
        }
        return false
    }

    private func tapFirstButton(named candidates: [String], in apps: [XCUIApplication]) -> String? {
        for app in apps {
            for label in candidates {
                let btn = app.buttons[label].firstMatch
                if btn.exists && btn.isHittable {
                    btn.tap()
                    return label
                }
                let pred = app.descendants(matching: .button)
                    .matching(NSPredicate(format: "label ==[c] %@", label)).firstMatch
                if pred.exists && pred.isHittable {
                    pred.tap()
                    return label
                }
            }
        }
        return nil
    }

    private func waitReport(seq: Int, timeout: TimeInterval) -> [String: Any]? {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if let rep = fetchReport(seq: seq) {
                return rep
            }
            RunLoop.current.run(until: Date().addingTimeInterval(0.5))
        }
        return nil
    }

    private func authApps() -> [XCUIApplication] {
        var apps: [XCUIApplication] = [springboard]
        for bid in ["com.apple.AuthenticationServicesUI", "com.apple.CoreAuthUI"] {
            let extra = XCUIApplication(bundleIdentifier: bid)
            if extra.state == .runningForeground {
                apps.append(extra)
            }
        }
        apps.append(safari)
        return apps
    }

    private func runSingleStep(url: String, seq: Int, prefix: String, pickName: String? = nil, saveShots: Bool = false) -> [String: Any]? {
        openURL(url)
        safari.activate()
        guard tapRunButton(url: url, timeout: 45, prefix: prefix) else {
            _ = dumpScreen("\(prefix)-no-run-btn", saveShot: true)
            log("ERROR \(prefix): RUN_PROBE button not found")
            return nil
        }

        sleep(2)
        if let rep = fetchReport(seq: seq) {
            return rep
        }

        if saveShots {
            _ = dumpScreen("\(prefix)-sheet-initial", saveShot: true)
        }

        // Fast-path check for missing-passkey / QR sheet before tapping Continue
        let appsInitial = authApps()
        let hasNoPasskeyText = appsInitial.contains { app in
            app.staticTexts.matching(
                NSPredicate(format: "label CONTAINS[c] %@ OR label CONTAINS[c] %@", "any passkeys saved", "no passkeys")
            ).firstMatch.exists
        }
        if hasNoPasskeyText {
            log("NO_PASSKEY_SHEET prefix=\(prefix)")
            if let closed = tapFirstButton(named: ["close", "Cancel"], in: appsInitial) {
                log("dismissed no-passkey sheet button=\(closed) prefix=\(prefix)")
                if let rep = waitReport(seq: seq, timeout: 6) {
                    return rep
                }
            }
            return fetchReport(seq: seq)
        }

        // Wait up to 6s for a primary sheet button to appear and become hittable
        let primaryButtons = [
            "Add Passkey",
            "Use Passkey",
            "Continue",
            "Sign In",
            "Sign in",
            "Save Passkey",
            "Save",
            "Use Face ID",
        ]
        var pressedPrimary = false
        for waitTick in 1...4 {
            let apps = authApps()
            if let pick = pickName {
                var picked = false
                for app in apps {
                    let row = app.descendants(matching: .any)
                        .matching(NSPredicate(format: "label CONTAINS[c] %@", pick)).firstMatch
                    if row.exists && row.isHittable && !app.buttons["Use Passkey"].firstMatch.exists {
                        row.tap()
                        picked = true
                        pressedPrimary = true
                        log("tapped V4 picker item=\(pick) waitTick=\(waitTick) prefix=\(prefix)")
                        sleep(1)
                        triggerBiometricsMatch()
                        if let rep = waitReport(seq: seq, timeout: 4) {
                            return rep
                        }
                        break
                    }
                }
                if picked {
                    break
                }
            }
            if tapFirstButton(named: primaryButtons, in: apps) != nil {
                pressedPrimary = true
                log("tapped sheet button on waitTick=\(waitTick) prefix=\(prefix)")
                sleep(1)
                triggerBiometricsMatch()
                if let rep = waitReport(seq: seq, timeout: 4) {
                    return rep
                }
                triggerBiometricsMatch()
                if let rep = waitReport(seq: seq, timeout: 3) {
                    return rep
                }
                // Retry once more if sheet is still open
                if let tapped2 = tapFirstButton(named: primaryButtons, in: authApps()) {
                    log("tapped sheet button retry=\(tapped2) prefix=\(prefix)")
                    sleep(1)
                    triggerBiometricsMatch()
                    if let rep = waitReport(seq: seq, timeout: 5) {
                        return rep
                    }
                }
                break
            }
            if let rep = fetchReport(seq: seq) {
                return rep
            }
            sleep(1)
        }

        if !pressedPrimary {
            let texts = dumpScreen("\(prefix)-no-primary", saveShot: true)
            let joinedLower = texts.joined(separator: " ").lowercased()
            log("NO_PRIMARY_BTN prefix=\(prefix) sheet_hint=\(joinedLower.prefix(180))")
            triggerBiometricsMatch()
            if let rep = waitReport(seq: seq, timeout: 3) {
                return rep
            }
            let apps = authApps()
            if let dismissed = tapFirstButton(named: ["close", "Cancel", "OK"], in: apps) {
                log("dismissed non-matching sheet button=\(dismissed) prefix=\(prefix)")
                if let rep = waitReport(seq: seq, timeout: 5) {
                    return rep
                }
            }
        }

        _ = dumpScreen("\(prefix)-timeout", saveShot: true)
        return fetchReport(seq: seq)
    }

    private func runVariantMatrix(credId: String, userName: String, label: String, seq: inout Int, oldFp: String) {
        log("MATRIX_START label=\(label) oldFp=\(oldFp)")
        for variant in ["v0", "v1", "v2", "v3", "v4", "v5"] {
            let hashPart = variant == "v4" ? "" : "#id=\(credId)"
            let url = "http://localhost:\(port)/?mode=get&variant=\(variant)&case=\(label)-\(variant)&seq=\(seq)\(hashPart)"
            let rep = runSingleStep(url: url, seq: seq, prefix: "\(label)-\(variant)", pickName: variant == "v4" ? userName : nil, saveShots: true)
            let ok = (rep?["ok"] as? Bool) ?? false
            let fp = (rep?["fp"] as? String) ?? "NONE"
            let fp2 = (rep?["fp2"] as? String) ?? ""
            let uv = (rep?["uv"] as? Bool) ?? false
            let idTag = (rep?["idTag"] as? String) ?? "NONE"
            let errName = (rep?["errName"] as? String) ?? "none"
            let cmp = !ok ? "error" : (fp == oldFp ? "old" : "different")
            log("MATRIX label=\(label) variant=\(variant) ok=\(ok) fp=\(fp) fp2=\(fp2) uv=\(uv) idTag=\(idTag) cmp=\(cmp) errName=\(errName)")
            seq += 1
        }
    }

    // MARK: - Passwords App Helpers

    private func openPasswordsApp(tag: String, saveShot: Bool = false) {
        passwords.launch()
        sleep(1)
        for _ in 0..<4 {
            if let dismissed = tapFirstButton(named: ["Don’t Allow", "Allow", "Not Now"], in: [springboard]) {
                log("passwords springboard alert tapped=\(dismissed)")
                sleep(1)
            }
            let contBtn = passwords.buttons["Continue"].firstMatch
            if contBtn.exists && contBtn.isHittable {
                log("passwords onboarding tapped=Continue")
                contBtn.tap()
                sleep(1)
                continue
            }
            // If Passkeys tile is already hittable, Passwords is unlocked
            let passkeysTile = passwords.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Passkeys")).firstMatch
            if passkeysTile.exists && passkeysTile.isHittable {
                break
            }
            let unlockBtn = passwords.buttons["Unlock"].firstMatch
            if unlockBtn.exists && unlockBtn.isHittable {
                unlockBtn.tap()
                sleep(1)
            }
            triggerBiometricsMatch()
            sleep(1)
        }
        if saveShot {
            _ = dumpScreen(tag, includePasswords: true, saveShot: true)
        }
    }

    private func navigatePasswordsToRoot() {
        for _ in 0..<4 {
            let passkeysTile = passwords.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Passkeys")).firstMatch
            let deletedTile = passwords.buttons.matching(NSPredicate(format: "label BEGINSWITH %@ OR label BEGINSWITH %@", "Deleted", "Recently Deleted")).firstMatch
            if passkeysTile.exists && deletedTile.exists {
                return
            }
            if let back = tapFirstButton(named: ["Passwords", "Back", "Passkeys", "Recently Deleted", "All", "Cancel", "Done"], in: [passwords]) {
                log("passwords nav back tapped=\(back)")
                sleep(1)
            } else {
                break
            }
        }
    }

    private func tapMatchingElement(in app: XCUIApplication, predicate: NSPredicate) -> Bool {
        let el = app.descendants(matching: .any).matching(predicate).firstMatch
        if el.exists && el.isHittable {
            el.tap()
            return true
        }
        if el.exists {
            el.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
            return true
        }
        return false
    }

    private func openPasskeysList(filterUser: String, tag: String, saveShot: Bool = false) -> [XCUIElement] {
        navigatePasswordsToRoot()
        let tappedTile = tapMatchingElement(
            in: passwords,
            predicate: NSPredicate(format: "label == %@ OR label BEGINSWITH %@", "Passkeys", "Passkeys")
        ) || tapMatchingElement(
            in: passwords,
            predicate: NSPredicate(format: "label == %@ OR label BEGINSWITH %@", "All", "All")
        )
        log("openPasskeysList filter=\(filterUser) tappedTile=\(tappedTile)")
        sleep(2)
        if saveShot {
            _ = dumpScreen(tag, includePasswords: true, saveShot: true)
        }

        let needle = filterUser.lowercased()
        let cells = passwords.cells.allElementsBoundByIndex.filter { cell in
            cell.exists && cell.label.lowercased().contains(needle)
        }
        if !cells.isEmpty {
            return cells
        }
        return passwords.buttons.allElementsBoundByIndex.filter { btn in
            btn.exists && btn.label.lowercased().contains(needle)
        }
    }

    private func deleteCurrentEntry(prefix: String) -> Bool {
        if let editBtn = tapFirstButton(named: ["Edit"], in: [passwords]) {
            log("passwords tapped=\(editBtn) prefix=\(prefix)")
            sleep(1)
        }
        if tapFirstButton(named: ["Delete Passkey", "Delete"], in: [passwords]) == nil {
            passwords.swipeUp()
            sleep(1)
            guard tapFirstButton(named: ["Delete Passkey", "Delete"], in: [passwords]) != nil else {
                _ = dumpScreen("\(prefix)-no-del-btn", includePasswords: true, saveShot: true)
                return false
            }
        }
        sleep(1)
        if let conf = tapFirstButton(named: ["Delete Passkey", "Delete"], in: [passwords, springboard]) {
            log("passwords confirmed delete=\(conf) prefix=\(prefix)")
            sleep(2)
            return true
        }
        return false
    }

    private func recoverFromRecentlyDeleted(filterUser: String, prefix: String) -> Bool {
        navigatePasswordsToRoot()
        let tappedDeleted = tapMatchingElement(
            in: passwords,
            predicate: NSPredicate(format: "label BEGINSWITH %@ OR label BEGINSWITH %@", "Deleted", "Recently Deleted")
        )
        guard tappedDeleted else { return false }
        sleep(2)
        let entryTapped = tapMatchingElement(
            in: passwords,
            predicate: NSPredicate(format: "label CONTAINS[c] %@", filterUser)
        )
        guard entryTapped else { return false }
        sleep(2)
        if let rec = tapFirstButton(named: ["Recover", "Recover Passkey"], in: [passwords, springboard]) {
            log("recovered from Recently Deleted filter=\(filterUser) btn=\(rec) prefix=\(prefix)")
            sleep(2)
            _ = tapFirstButton(named: ["Recover", "Recover Passkey"], in: [passwords, springboard])
            sleep(1)
            return true
        }
        return false
    }

    private func purgeRecentlyDeleted(filterUser: String, prefix: String, saveShot: Bool = false) -> Bool {
        navigatePasswordsToRoot()
        let tappedDeleted = tapMatchingElement(
            in: passwords,
            predicate: NSPredicate(format: "label BEGINSWITH %@ OR label BEGINSWITH %@", "Deleted", "Recently Deleted")
        )
        log("purgeRecentlyDeleted filter=\(filterUser) tappedTile=\(tappedDeleted)")
        sleep(2)
        if saveShot {
            _ = dumpScreen("\(prefix)-deleted-list", includePasswords: true, saveShot: true)
        }

        let entryTapped = tapMatchingElement(
            in: passwords,
            predicate: NSPredicate(format: "label CONTAINS[c] %@", filterUser)
        )
        guard entryTapped else {
            log("purgeRecentlyDeleted no entry matching \(filterUser)")
            return false
        }
        sleep(2)
        if let del = tapFirstButton(named: ["Delete", "Delete Forever", "Delete Passkey"], in: [passwords]) {
            log("purge entry tapped=\(del) filter=\(filterUser)")
            sleep(1)
            if let conf = tapFirstButton(named: ["Delete", "Delete Forever", "Delete Passkey"], in: [passwords, springboard]) {
                log("purge entry confirmed=\(conf) filter=\(filterUser)")
                sleep(2)
                _ = dumpScreen("\(prefix)-after-purge", includePasswords: true, saveShot: saveShot)
                return true
            }
        }
        return false
    }

    /// Deletes Key 2 (the random-id key) while guaranteeing Key 1 (the short fixed-id key) survives.
    /// Verifies by actually calling get() on both keys; if the list order happened to delete Key 1,
    /// recovers Key 1 from Recently Deleted and deletes the other row instead.
    private func deleteKey2KeepingKey1(
        userName: String,
        id1: String,
        id2: String,
        fp1Expected: String,
        prefix: String,
        seq: inout Int
    ) -> (key1Ok: Bool, key1Fp: String, key2Ok: Bool) {
        for tryIdx in [1, 0] {
            openPasswordsApp(tag: "\(prefix)-pw-try\(tryIdx)")
            let rows = openPasskeysList(filterUser: userName, tag: "\(prefix)-list-try\(tryIdx)")
            log("DELETE_KEY2 prefix=\(prefix) user=\(userName) rows=\(rows.count) trying_index=\(tryIdx)")
            guard rows.count >= 2 else {
                log("DELETE_KEY2_ERROR expected 2 rows for \(userName), got \(rows.count)")
                break
            }
            let idx = min(tryIdx, rows.count - 1)
            rows[idx].tap()
            sleep(2)
            let deleted = deleteCurrentEntry(prefix: "\(prefix)-del-try\(tryIdx)")
            log("DELETE_KEY2_STEP prefix=\(prefix) idx=\(idx) deleted=\(deleted)")

            let r1 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=\(prefix)-chk-k1&seq=\(seq)#id=\(id1)", seq: seq, prefix: "\(prefix)-chk-k1")
            seq += 1
            let r2 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=\(prefix)-chk-k2&seq=\(seq)#id=\(id2)", seq: seq, prefix: "\(prefix)-chk-k2")
            seq += 1
            let k1Ok = (r1?["ok"] as? Bool) ?? false
            let k1Fp = (r1?["fp"] as? String) ?? "NONE"
            let k2Ok = (r2?["ok"] as? Bool) ?? false
            log("DELETE_KEY2_VERIFY prefix=\(prefix) idx=\(idx) k1Ok=\(k1Ok) k1Fp=\(k1Fp) k1VsPre=\(k1Fp == fp1Expected ? "same" : "different") k2Ok=\(k2Ok)")

            if k1Ok && !k2Ok {
                return (true, k1Fp, false)
            }
            if !k1Ok && k2Ok && tryIdx == 1 {
                // We accidentally deleted Key 1; recover it from Recently Deleted and delete the other row!
                log("DELETE_KEY2_RECOVERING_KEY1 prefix=\(prefix)")
                openPasswordsApp(tag: "\(prefix)-pw-recover")
                _ = recoverFromRecentlyDeleted(filterUser: userName, prefix: "\(prefix)-rec")
                continue
            }
            return (k1Ok, k1Fp, k2Ok)
        }
        return (false, "NONE", false)
    }

    // MARK: - Helper to create + read twice

    private func createAndReadTwice(
        casePrefix: String,
        handle: String,
        handleMode: String,
        userName: String,
        displayName: String? = nil,
        seq: inout Int
    ) -> (id: String, tag: String, fp: String, stable: Bool)? {
        let disp = displayName ?? userName
        let cURL = "http://localhost:\(port)/?mode=create&case=\(casePrefix)-create&handle=\(handle)&handleMode=\(handleMode)&name=\(userName)&display=\(disp)&seq=\(seq)"
        guard let c = runSingleStep(url: cURL, seq: seq, prefix: "\(casePrefix)-create"),
              (c["ok"] as? Bool) == true,
              let cid = c["credIdB64Url"] as? String, !cid.isEmpty else {
            log("CREATE_FAILED case=\(casePrefix)")
            seq += 1
            return nil
        }
        seq += 1
        let tag = (c["idTag"] as? String) ?? "NONE"
        let rA = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=\(casePrefix)-pre-a&seq=\(seq)#id=\(cid)", seq: seq, prefix: "\(casePrefix)-pre-a")
        seq += 1
        let rB = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=\(casePrefix)-pre-b&seq=\(seq)#id=\(cid)", seq: seq, prefix: "\(casePrefix)-pre-b")
        seq += 1
        let fpA = (rA?["fp"] as? String) ?? "NONE"
        let fpB = (rB?["fp"] as? String) ?? "NONE"
        let stable = (fpA != "NONE" && fpA == fpB)
        log("PRE_STABILITY case=\(casePrefix) idTag=\(tag) fpA=\(fpA) fpB=\(fpB) stable=\(stable ? "same" : "different")")
        return (cid, tag, fpA, stable)
    }

    // MARK: - Upgrade Stage 1 (OLD OS)

    func testUpgradeStage1OldOS() {
        log("START testUpgradeStage1OldOS")
        var seq = 1
        var kv: [String: String] = [:]

        // Case A: single key, user.id = ASCII "fixed-id", user.name = "fixed-id"
        if let a = createAndReadTwice(casePrefix: "s1-A", handle: "fixed-id", handleMode: "ascii", userName: "fixed-id", seq: &seq) {
            kv["a_id"] = a.id
            kv["a_tag"] = a.tag
            kv["a_fp"] = a.fp
        }

        // Case B: two keys with SAME user.id = ASCII "fixed-b" (second replaces first)
        let b1URL = "http://localhost:\(port)/?mode=create&case=s1-B1-create&handle=fixed-b&handleMode=ascii&name=fixed-b&display=fixed-b&seq=\(seq)"
        if let b1 = runSingleStep(url: b1URL, seq: seq, prefix: "s1-B1-create"),
           (b1["ok"] as? Bool) == true,
           let b1Id = b1["credIdB64Url"] as? String {
            kv["b1_id"] = b1Id
            kv["b1_tag"] = (b1["idTag"] as? String) ?? "NONE"
        }
        seq += 1
        if let b2 = createAndReadTwice(casePrefix: "s1-B2", handle: "fixed-b", handleMode: "ascii", userName: "fixed-b", seq: &seq) {
            kv["b2_id"] = b2.id
            kv["b2_tag"] = b2.tag
            kv["b2_fp"] = b2.fp
        }

        // Case D2-in-trash: Key 1 ("fixed-d2t") + Key 2 (random32, same name "fixed-d2t"),
        // delete Key 2 on OLD OS and LEAVE IT IN RECENTLY DELETED across the upgrade!
        if let d2t1 = createAndReadTwice(casePrefix: "s1-D2T-k1", handle: "fixed-d2t", handleMode: "ascii", userName: "fixed-d2t", seq: &seq),
           let d2t2 = createAndReadTwice(casePrefix: "s1-D2T-k2", handle: "unused", handleMode: "random32", userName: "fixed-d2t", seq: &seq) {
            kv["d2t_k1_id"] = d2t1.id
            kv["d2t_k1_tag"] = d2t1.tag
            kv["d2t_k1_fp"] = d2t1.fp
            kv["d2t_k2_id"] = d2t2.id
            kv["d2t_k2_fp"] = d2t2.fp

            let delRes = deleteKey2KeepingKey1(userName: "fixed-d2t", id1: d2t1.id, id2: d2t2.id, fp1Expected: d2t1.fp, prefix: "s1-D2T", seq: &seq)
            kv["d2t_pre_del_k1_fp"] = delRes.key1Fp
            log("S1_D2T_DONE k2_in_recently_deleted=true k1_fp=\(delRes.key1Fp) vs_pre=\(delRes.key1Fp == d2t1.fp ? "same" : "different")")
        }

        // Case D2-nodel: Key 1 ("fixed-d2n") + Key 2 (random32, same name "fixed-d2n"),
        // NO deletion before upgrade.
        if let d2n1 = createAndReadTwice(casePrefix: "s1-D2N-k1", handle: "fixed-d2n", handleMode: "ascii", userName: "fixed-d2n", seq: &seq),
           let d2n2 = createAndReadTwice(casePrefix: "s1-D2N-k2", handle: "unused", handleMode: "random32", userName: "fixed-d2n", seq: &seq) {
            kv["d2n_k1_id"] = d2n1.id
            kv["d2n_k1_tag"] = d2n1.tag
            kv["d2n_k1_fp"] = d2n1.fp
            kv["d2n_k2_id"] = d2n2.id
            kv["d2n_k2_tag"] = d2n2.tag
            kv["d2n_k2_fp"] = d2n2.fp
            log("S1_D2N_DONE k1_fp=\(d2n1.fp) k2_fp=\(d2n2.fp)")
        }

        saveKV(kv)
        log("STAGE1_COMPLETE saved_keys=\(kv.count)")
    }

    // MARK: - Upgrade Stage 2 (NEW OS)

    func testUpgradeStage2NewOS() {
        log("START testUpgradeStage2NewOS")
        let kv = loadKV()
        log("STAGE2_LOADED kv_count=\(kv.count)")
        var seq = 100

        // 1. Case A after upgrade
        if let aId = kv["a_id"], let aOld = kv["a_fp"] {
            let r = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=s2-A-post&seq=\(seq)#id=\(aId)", seq: seq, prefix: "s2-A-post", saveShots: true)
            seq += 1
            let ok = (r?["ok"] as? Bool) ?? false
            let fp = (r?["fp"] as? String) ?? "NONE"
            let uv = (r?["uv"] as? Bool) ?? false
            let verdict = (ok && fp == aOld) ? "same" : "different"
            log("RESULT case=A pre=\(aOld) post=\(fp) ok=\(ok) uv=\(uv) verdict=\(verdict) err=\(r?["errName"] ?? "none")")
            if ok && fp != aOld {
                runVariantMatrix(credId: aId, userName: "fixed-id", label: "s2-A-changed", seq: &seq, oldFp: aOld)
            }
        }

        // 2. Case B after upgrade (read replacement key B2; also confirm B1 does not answer)
        if let b2Id = kv["b2_id"], let b2Old = kv["b2_fp"] {
            let r = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=s2-B2-post&seq=\(seq)#id=\(b2Id)", seq: seq, prefix: "s2-B2-post", saveShots: true)
            seq += 1
            let ok = (r?["ok"] as? Bool) ?? false
            let fp = (r?["fp"] as? String) ?? "NONE"
            let uv = (r?["uv"] as? Bool) ?? false
            let verdict = (ok && fp == b2Old) ? "same" : "different"
            log("RESULT case=B pre=\(b2Old) post=\(fp) ok=\(ok) uv=\(uv) verdict=\(verdict) err=\(r?["errName"] ?? "none")")
            if ok && fp != b2Old {
                runVariantMatrix(credId: b2Id, userName: "fixed-b", label: "s2-B-changed", seq: &seq, oldFp: b2Old)
            }
        }

        // 3. Case D2-purged (Key 2 deleted + purged on OLD OS) -> read Key 1 on NEW OS
        if let id1 = kv["d2p_k1_id"], let oldFp = kv["d2p_k1_fp"] {
            let r = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=s2-D2P-post&seq=\(seq)#id=\(id1)", seq: seq, prefix: "s2-D2P-post", saveShots: true)
            seq += 1
            let ok = (r?["ok"] as? Bool) ?? false
            let fp = (r?["fp"] as? String) ?? "NONE"
            let uv = (r?["uv"] as? Bool) ?? false
            let verdict = (ok && fp == oldFp) ? "same" : "different"
            log("RESULT case=D2-purged-before-upgrade pre=\(oldFp) post=\(fp) ok=\(ok) uv=\(uv) verdict=\(verdict) err=\(r?["errName"] ?? "none")")
            if ok && fp != oldFp {
                runVariantMatrix(credId: id1, userName: "fixed-d2p", label: "s2-D2P-changed", seq: &seq, oldFp: oldFp)
            }
        }

        // 4. Case D2-in-trash (Key 2 lying in Recently Deleted across upgrade) -> read Key 1, then purge on NEW OS, then read Key 1 again
        if let id1 = kv["d2t_k1_id"], let oldFp = kv["d2t_k1_fp"] {
            let r1 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=s2-D2T-post-prepurge&seq=\(seq)#id=\(id1)", seq: seq, prefix: "s2-D2T-post-prepurge", saveShots: true)
            seq += 1
            let ok1 = (r1?["ok"] as? Bool) ?? false
            let fp1 = (r1?["fp"] as? String) ?? "NONE"
            let uv1 = (r1?["uv"] as? Bool) ?? false
            log("RESULT case=D2-in-trash-after-upgrade pre=\(oldFp) post=\(fp1) ok=\(ok1) uv=\(uv1) verdict=\((ok1 && fp1 == oldFp) ? "same" : "different") err=\(r1?["errName"] ?? "none")")
            if ok1 && fp1 != oldFp {
                runVariantMatrix(credId: id1, userName: "fixed-d2t", label: "s2-D2T-prepurge-changed", seq: &seq, oldFp: oldFp)
            }

            openPasswordsApp(tag: "s2-D2T-pw-purge", saveShot: true)
            let purged = purgeRecentlyDeleted(filterUser: "fixed-d2t", prefix: "s2-D2T-purge", saveShot: true)
            let r2 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=s2-D2T-post-afterpurge&seq=\(seq)#id=\(id1)", seq: seq, prefix: "s2-D2T-post-afterpurge", saveShots: true)
            seq += 1
            let ok2 = (r2?["ok"] as? Bool) ?? false
            let fp2 = (r2?["fp"] as? String) ?? "NONE"
            let uv2 = (r2?["uv"] as? Bool) ?? false
            log("RESULT case=D2-in-trash-emptied-after-upgrade purged=\(purged) pre=\(oldFp) post=\(fp2) ok=\(ok2) uv=\(uv2) verdict=\((ok2 && fp2 == oldFp) ? "same" : "different") err=\(r2?["errName"] ?? "none")")
            if ok2 && fp2 != oldFp {
                runVariantMatrix(credId: id1, userName: "fixed-d2t", label: "s2-D2T-afterpurge-changed", seq: &seq, oldFp: oldFp)
            }
        }

        // 5. Case D2-nodel (both keys across upgrade without deletion, then delete Key 2 on NEW OS, then purge)
        if let id1 = kv["d2n_k1_id"], let oldFp1 = kv["d2n_k1_fp"],
           let id2 = kv["d2n_k2_id"], let oldFp2 = kv["d2n_k2_fp"] {
            let r1 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=s2-D2N-k1-post&seq=\(seq)#id=\(id1)", seq: seq, prefix: "s2-D2N-k1-post", saveShots: true)
            seq += 1
            let r2 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=s2-D2N-k2-post&seq=\(seq)#id=\(id2)", seq: seq, prefix: "s2-D2N-k2-post")
            seq += 1
            let ok1 = (r1?["ok"] as? Bool) ?? false
            let fp1 = (r1?["fp"] as? String) ?? "NONE"
            let ok2 = (r2?["ok"] as? Bool) ?? false
            let fp2 = (r2?["fp"] as? String) ?? "NONE"
            log("RESULT case=D2-nodel-after-upgrade k1_pre=\(oldFp1) k1_post=\(fp1) k1_verdict=\((ok1 && fp1 == oldFp1) ? "same" : "different") k2_pre=\(oldFp2) k2_post=\(fp2) k2_verdict=\((ok2 && fp2 == oldFp2) ? "same" : "different")")
            if ok1 && fp1 != oldFp1 {
                runVariantMatrix(credId: id1, userName: "fixed-d2n", label: "s2-D2N-k1-changed", seq: &seq, oldFp: oldFp1)
            }

            // Now delete Key 2 on NEW OS and read Key 1 again
            let delRes = deleteKey2KeepingKey1(userName: "fixed-d2n", id1: id1, id2: id2, fp1Expected: oldFp1, prefix: "s2-D2N-del", seq: &seq)
            log("RESULT case=D2-nodel-then-del-k2 k1_pre=\(oldFp1) k1_post=\(delRes.key1Fp) k1_ok=\(delRes.key1Ok) k2_ok=\(delRes.key2Ok) verdict=\((delRes.key1Ok && delRes.key1Fp == oldFp1) ? "same" : "different")")
            if delRes.key1Ok && delRes.key1Fp != oldFp1 {
                runVariantMatrix(credId: id1, userName: "fixed-d2n", label: "s2-D2N-del-changed", seq: &seq, oldFp: oldFp1)
            }
        }

        // 6. Reverse-direction D + D3 on NEW OS (also serves as Case C control: created after upgrade & read twice)
        if let d1 = createAndReadTwice(casePrefix: "s2-Drev-k1", handle: "fixed-drev", handleMode: "ascii", userName: "fixed-drev", seq: &seq) {
            log("RESULT case=C-control idTag=\(d1.tag) fp=\(d1.fp) stable=\(d1.stable ? "same" : "different")")
            if let d2 = createAndReadTwice(casePrefix: "s2-Drev-k2", handle: "unused", handleMode: "random32", userName: "fixed-drev", seq: &seq) {
                let delRes = deleteKey2KeepingKey1(userName: "fixed-drev", id1: d1.id, id2: d2.id, fp1Expected: d1.fp, prefix: "s2-Drev", seq: &seq)
                log("RESULT case=D-reverse-del-k2 k1_pre=\(d1.fp) k1_post=\(delRes.key1Fp) k1_ok=\(delRes.key1Ok) k2_ok=\(delRes.key2Ok) verdict=\((delRes.key1Ok && delRes.key1Fp == d1.fp) ? "same" : "different")")
                if delRes.key1Ok && delRes.key1Fp != d1.fp {
                    runVariantMatrix(credId: d1.id, userName: "fixed-drev", label: "s2-Drev-del-changed", seq: &seq, oldFp: d1.fp)
                }

                openPasswordsApp(tag: "s2-Drev-pw-purge")
                let purged = purgeRecentlyDeleted(filterUser: "fixed-drev", prefix: "s2-Drev-purge")
                let rPurge = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=s2-Drev-postpurge&seq=\(seq)#id=\(d1.id)", seq: seq, prefix: "s2-Drev-postpurge", saveShots: true)
                seq += 1
                let okP = (rPurge?["ok"] as? Bool) ?? false
                let fpP = (rPurge?["fp"] as? String) ?? "NONE"
                let uvP = (rPurge?["uv"] as? Bool) ?? false
                log("RESULT case=D3-reverse-purge-k2 purged=\(purged) k1_pre=\(d1.fp) k1_post=\(fpP) ok=\(okP) uv=\(uvP) verdict=\((okP && fpP == d1.fp) ? "same" : "different")")
                if okP && fpP != d1.fp {
                    runVariantMatrix(credId: d1.id, userName: "fixed-drev", label: "s2-D3rev-changed", seq: &seq, oldFp: d1.fp)
                }
            }
        }

        log("STAGE2_COMPLETE")
    }

    // MARK: - Final Cross-Major (26.5 -> 27.3) + Case D4

    func testStage1CrossMajor265() {
        log("START testStage1CrossMajor265")
        var seq = 1
        var kv: [String: String] = [:]

        // Case A: single key, user.id = ASCII "fixed-id", user.name = "fixed-id"
        if let a = createAndReadTwice(casePrefix: "cm-A", handle: "fixed-id", handleMode: "ascii", userName: "fixed-id", seq: &seq) {
            kv["a_id"] = a.id
            kv["a_tag"] = a.tag
            kv["a_fp"] = a.fp
        }

        // Case B: two keys with SAME user.id = ASCII "fixed-b" (second replaces first)
        let b1URL = "http://localhost:\(port)/?mode=create&case=cm-B1-create&handle=fixed-b&handleMode=ascii&name=fixed-b&display=fixed-b&seq=\(seq)"
        if let b1 = runSingleStep(url: b1URL, seq: seq, prefix: "cm-B1-create"),
           (b1["ok"] as? Bool) == true,
           let b1Id = b1["credIdB64Url"] as? String {
            kv["b1_id"] = b1Id
            kv["b1_tag"] = (b1["idTag"] as? String) ?? "NONE"
        }
        seq += 1
        if let b2 = createAndReadTwice(casePrefix: "cm-B2", handle: "fixed-b", handleMode: "ascii", userName: "fixed-b", seq: &seq) {
            kv["b2_id"] = b2.id
            kv["b2_tag"] = b2.tag
            kv["b2_fp"] = b2.fp
        }

        // Case D2-in-trash: Key 1 ("fixed-d2t") + Key 2 (random32, same name "fixed-d2t"),
        // delete Key 2 on iOS 26.x leaving it in Recently Deleted across upgrade to 27.3.
        if let d2t1 = createAndReadTwice(casePrefix: "cm-D2T-k1", handle: "fixed-d2t", handleMode: "ascii", userName: "fixed-d2t", seq: &seq),
           let d2t2 = createAndReadTwice(casePrefix: "cm-D2T-k2", handle: "unused", handleMode: "random32", userName: "fixed-d2t", seq: &seq) {
            kv["d2t_k1_id"] = d2t1.id
            kv["d2t_k1_tag"] = d2t1.tag
            kv["d2t_k1_fp"] = d2t1.fp
            kv["d2t_k2_id"] = d2t2.id
            kv["d2t_k2_fp"] = d2t2.fp
            let delRes = deleteKey2KeepingKey1(userName: "fixed-d2t", id1: d2t1.id, id2: d2t2.id, fp1Expected: d2t1.fp, prefix: "cm-D2T", seq: &seq)
            kv["d2t_pre_del_k1_fp"] = delRes.key1Fp
            log("CM_S1_D2T_DONE k1_fp=\(delRes.key1Fp) vs_pre=\(delRes.key1Fp == d2t1.fp ? "same" : "different")")
        }

        // Case D2-nodel: Key 1 ("fixed-d2n") + Key 2 (random32, same name "fixed-d2n"),
        // NO deletion before upgrade.
        if let d2n1 = createAndReadTwice(casePrefix: "cm-D2N-k1", handle: "fixed-d2n", handleMode: "ascii", userName: "fixed-d2n", seq: &seq),
           let d2n2 = createAndReadTwice(casePrefix: "cm-D2N-k2", handle: "unused", handleMode: "random32", userName: "fixed-d2n", seq: &seq) {
            kv["d2n_k1_id"] = d2n1.id
            kv["d2n_k1_tag"] = d2n1.tag
            kv["d2n_k1_fp"] = d2n1.fp
            kv["d2n_k2_id"] = d2n2.id
            kv["d2n_k2_tag"] = d2n2.tag
            kv["d2n_k2_fp"] = d2n2.fp
            log("CM_S1_D2N_DONE k1_fp=\(d2n1.fp) k2_fp=\(d2n2.fp)")
        }

        saveKV(kv)
        log("CM_STAGE1_COMPLETE saved_keys=\(kv.count)")
    }

    func testStage2CrossMajor273Only() {
        log("START testStage2CrossMajor273Only")
        let kv = loadKV()
        log("CM_STAGE2_LOADED kv_count=\(kv.count)")
        var seq = 200

        // 1. Case A across 26.x -> 27.3
        if let aId = kv["a_id"], let aOld = kv["a_fp"] {
            let r = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=cm-s2-A&seq=\(seq)#id=\(aId)", seq: seq, prefix: "cm-s2-A", saveShots: true)
            seq += 1
            let ok = (r?["ok"] as? Bool) ?? false
            let fp = (r?["fp"] as? String) ?? "NONE"
            let uv = (r?["uv"] as? Bool) ?? false
            let errName = (r?["errName"] as? String) ?? "none"
            let verdict = !ok ? "not_found_or_error" : (fp == aOld ? "same" : "CHANGED")
            log("CM_RESULT case=A pre=\(aOld) post=\(fp) ok=\(ok) uv=\(uv) verdict=\(verdict) err=\(errName)")
            if ok && fp != aOld {
                runVariantMatrix(credId: aId, userName: "fixed-id", label: "cm-A-changed", seq: &seq, oldFp: aOld)
            }
        }

        // 2. Case B across 26.x -> 27.3
        if let b2Id = kv["b2_id"], let b2Old = kv["b2_fp"] {
            let r = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=cm-s2-B&seq=\(seq)#id=\(b2Id)", seq: seq, prefix: "cm-s2-B", saveShots: true)
            seq += 1
            let ok = (r?["ok"] as? Bool) ?? false
            let fp = (r?["fp"] as? String) ?? "NONE"
            let uv = (r?["uv"] as? Bool) ?? false
            let errName = (r?["errName"] as? String) ?? "none"
            let verdict = !ok ? "not_found_or_error" : (fp == b2Old ? "same" : "CHANGED")
            log("CM_RESULT case=B pre=\(b2Old) post=\(fp) ok=\(ok) uv=\(uv) verdict=\(verdict) err=\(errName)")
            if ok && fp != b2Old {
                runVariantMatrix(credId: b2Id, userName: "fixed-b", label: "cm-B-changed", seq: &seq, oldFp: b2Old)
            }
        }

        // 3. Case D2-in-trash across 26.x -> 27.3 (read before & after purging on 27.3)
        if let id1 = kv["d2t_k1_id"], let oldFp = kv["d2t_k1_fp"] {
            let r1 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=cm-s2-D2T-prepurge&seq=\(seq)#id=\(id1)", seq: seq, prefix: "cm-s2-D2T-prepurge", saveShots: true)
            seq += 1
            let ok1 = (r1?["ok"] as? Bool) ?? false
            let fp1 = (r1?["fp"] as? String) ?? "NONE"
            let uv1 = (r1?["uv"] as? Bool) ?? false
            let err1 = (r1?["errName"] as? String) ?? "none"
            let v1 = !ok1 ? "not_found_or_error" : (fp1 == oldFp ? "same" : "CHANGED")
            log("CM_RESULT case=D2-in-trash-after-upgrade pre=\(oldFp) post=\(fp1) ok=\(ok1) uv=\(uv1) verdict=\(v1) err=\(err1)")
            if ok1 && fp1 != oldFp {
                runVariantMatrix(credId: id1, userName: "fixed-d2t", label: "cm-D2T-prepurge-changed", seq: &seq, oldFp: oldFp)
            }

            if ok1 {
                openPasswordsApp(tag: "cm-s2-D2T-pw-purge", saveShot: true)
                let purged = purgeRecentlyDeleted(filterUser: "fixed-d2t", prefix: "cm-s2-D2T-purge", saveShot: true)
                let r2 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=cm-s2-D2T-afterpurge&seq=\(seq)#id=\(id1)", seq: seq, prefix: "cm-s2-D2T-afterpurge", saveShots: true)
                seq += 1
                let ok2 = (r2?["ok"] as? Bool) ?? false
                let fp2 = (r2?["fp"] as? String) ?? "NONE"
                let uv2 = (r2?["uv"] as? Bool) ?? false
                let err2 = (r2?["errName"] as? String) ?? "none"
                let v2 = !ok2 ? "not_found_or_error" : (fp2 == oldFp ? "same" : "CHANGED")
                log("CM_RESULT case=D2-in-trash-emptied-after-upgrade purged=\(purged) pre=\(oldFp) post=\(fp2) ok=\(ok2) uv=\(uv2) verdict=\(v2) err=\(err2)")
                if ok2 && fp2 != oldFp {
                    runVariantMatrix(credId: id1, userName: "fixed-d2t", label: "cm-D2T-afterpurge-changed", seq: &seq, oldFp: oldFp)
                }
            }
        }

        // 4. Case D2-nodel across 26.x -> 27.3
        if let id1 = kv["d2n_k1_id"], let oldFp1 = kv["d2n_k1_fp"],
           let id2 = kv["d2n_k2_id"], let oldFp2 = kv["d2n_k2_fp"] {
            let r1 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=cm-s2-D2N-k1&seq=\(seq)#id=\(id1)", seq: seq, prefix: "cm-s2-D2N-k1", saveShots: true)
            seq += 1
            let r2 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=cm-s2-D2N-k2&seq=\(seq)#id=\(id2)", seq: seq, prefix: "cm-s2-D2N-k2")
            seq += 1
            let ok1 = (r1?["ok"] as? Bool) ?? false
            let fp1 = (r1?["fp"] as? String) ?? "NONE"
            let ok2 = (r2?["ok"] as? Bool) ?? false
            let fp2 = (r2?["fp"] as? String) ?? "NONE"
            let v1 = !ok1 ? "not_found_or_error" : (fp1 == oldFp1 ? "same" : "CHANGED")
            let v2 = !ok2 ? "not_found_or_error" : (fp2 == oldFp2 ? "same" : "CHANGED")
            log("CM_RESULT case=D2-nodel-after-upgrade k1_pre=\(oldFp1) k1_post=\(fp1) k1_verdict=\(v1) k2_pre=\(oldFp2) k2_post=\(fp2) k2_verdict=\(v2)")
            if ok1 && fp1 != oldFp1 {
                runVariantMatrix(credId: id1, userName: "fixed-d2n", label: "cm-D2N-k1-changed", seq: &seq, oldFp: oldFp1)
            }
        }

        // 5. Case C control: create and read twice on iOS 27.3 after upgrade
        if let c = createAndReadTwice(casePrefix: "cm-s2-C", handle: "fixed-c", handleMode: "ascii", userName: "fixed-c", seq: &seq) {
            log("CM_RESULT case=C-control idTag=\(c.tag) fp=\(c.fp) stable=\(c.stable ? "same" : "different")")
        }

        log("CM_STAGE2_COMPLETE")
    }

    func testStage2CrossMajor273AndD4() {
        log("START testStage2CrossMajor273AndD4")
        let kv = loadKV()
        log("CM_STAGE2_LOADED kv_count=\(kv.count)")
        var seq = 200

        // 1. Case A across 26.5 -> 27.3
        if let aId = kv["a_id"], let aOld = kv["a_fp"] {
            let r = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=cm-s2-A&seq=\(seq)#id=\(aId)", seq: seq, prefix: "cm-s2-A", saveShots: true)
            seq += 1
            let ok = (r?["ok"] as? Bool) ?? false
            let fp = (r?["fp"] as? String) ?? "NONE"
            let uv = (r?["uv"] as? Bool) ?? false
            log("CM_RESULT case=A pre=\(aOld) post=\(fp) ok=\(ok) uv=\(uv) verdict=\((ok && fp == aOld) ? "same" : "different") err=\(r?["errName"] ?? "none")")
            if ok && fp != aOld {
                runVariantMatrix(credId: aId, userName: "fixed-id", label: "cm-A-changed", seq: &seq, oldFp: aOld)
            }
        }

        // 2. Case B across 26.5 -> 27.3
        if let b2Id = kv["b2_id"], let b2Old = kv["b2_fp"] {
            let r = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=cm-s2-B&seq=\(seq)#id=\(b2Id)", seq: seq, prefix: "cm-s2-B", saveShots: true)
            seq += 1
            let ok = (r?["ok"] as? Bool) ?? false
            let fp = (r?["fp"] as? String) ?? "NONE"
            let uv = (r?["uv"] as? Bool) ?? false
            log("CM_RESULT case=B pre=\(b2Old) post=\(fp) ok=\(ok) uv=\(uv) verdict=\((ok && fp == b2Old) ? "same" : "different") err=\(r?["errName"] ?? "none")")
            if ok && fp != b2Old {
                runVariantMatrix(credId: b2Id, userName: "fixed-b", label: "cm-B-changed", seq: &seq, oldFp: b2Old)
            }
        }

        // 3. Case D2-in-trash across 26.5 -> 27.3 (read before & after purging on 27.3)
        if let id1 = kv["d2t_k1_id"], let oldFp = kv["d2t_k1_fp"] {
            let r1 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=cm-s2-D2T-prepurge&seq=\(seq)#id=\(id1)", seq: seq, prefix: "cm-s2-D2T-prepurge", saveShots: true)
            seq += 1
            let ok1 = (r1?["ok"] as? Bool) ?? false
            let fp1 = (r1?["fp"] as? String) ?? "NONE"
            let uv1 = (r1?["uv"] as? Bool) ?? false
            log("CM_RESULT case=D2-in-trash-after-upgrade pre=\(oldFp) post=\(fp1) ok=\(ok1) uv=\(uv1) verdict=\((ok1 && fp1 == oldFp) ? "same" : "different") err=\(r1?["errName"] ?? "none")")
            if ok1 && fp1 != oldFp {
                runVariantMatrix(credId: id1, userName: "fixed-d2t", label: "cm-D2T-prepurge-changed", seq: &seq, oldFp: oldFp)
            }

            openPasswordsApp(tag: "cm-s2-D2T-pw-purge")
            let purged = purgeRecentlyDeleted(filterUser: "fixed-d2t", prefix: "cm-s2-D2T-purge")
            let r2 = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=cm-s2-D2T-afterpurge&seq=\(seq)#id=\(id1)", seq: seq, prefix: "cm-s2-D2T-afterpurge", saveShots: true)
            seq += 1
            let ok2 = (r2?["ok"] as? Bool) ?? false
            let fp2 = (r2?["fp"] as? String) ?? "NONE"
            let uv2 = (r2?["uv"] as? Bool) ?? false
            log("CM_RESULT case=D2-in-trash-emptied-after-upgrade purged=\(purged) pre=\(oldFp) post=\(fp2) ok=\(ok2) uv=\(uv2) verdict=\((ok2 && fp2 == oldFp) ? "same" : "different") err=\(r2?["errName"] ?? "none")")
            if ok2 && fp2 != oldFp {
                runVariantMatrix(credId: id1, userName: "fixed-d2t", label: "cm-D2T-afterpurge-changed", seq: &seq, oldFp: oldFp)
            }
        }

        // 4. Case D4 (on iOS 27.3): share ONLY displayName="Avibe Vault"; user.id and user.name differ
        if let d4k1 = createAndReadTwice(casePrefix: "d4-k1", handle: "fixed-d4a", handleMode: "ascii", userName: "user-d4a", displayName: "Avibe+Vault", seq: &seq),
           let d4k2 = createAndReadTwice(casePrefix: "d4-k2", handle: "unused", handleMode: "random32", userName: "user-d4b", displayName: "Avibe+Vault", seq: &seq) {
            // Inspect Passwords app before deleting anything
            openPasswordsApp(tag: "d4-pw-home")
            let rowsA = openPasskeysList(filterUser: "user-d4a", tag: "d4-pw-list", saveShot: true)
            let rowsB = openPasskeysList(filterUser: "user-d4b", tag: "d4-pw-list-b")
            log("D4_PW_BEFORE_DEL rows_d4a=\(rowsA.count) rows_d4b=\(rowsB.count)")

            // Read both before deletion
            let r1Both = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=d4-k1-both&seq=\(seq)#id=\(d4k1.id)", seq: seq, prefix: "d4-k1-both")
            seq += 1
            let r2Both = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=d4-k2-both&seq=\(seq)#id=\(d4k2.id)", seq: seq, prefix: "d4-k2-both")
            seq += 1
            let fp1Both = (r1Both?["fp"] as? String) ?? "NONE"
            let fp2Both = (r2Both?["fp"] as? String) ?? "NONE"
            log("D4_BOTH_BEFORE_DEL k1_fp=\(fp1Both) k1_vs_pre=\(fp1Both == d4k1.fp ? "same" : "different") k2_fp=\(fp2Both)")

            // Delete Key 2 (user-d4b) keeping Key 1 (user-d4a)
            openPasswordsApp(tag: "d4-pw-del")
            let delRows = openPasskeysList(filterUser: "user-d4b", tag: "d4-pw-list-del")
            var deletedB = false
            if !delRows.isEmpty {
                delRows[0].tap()
                sleep(2)
                deletedB = deleteCurrentEntry(prefix: "d4-del-k2")
            }
            let r1Del = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=d4-k1-after-del&seq=\(seq)#id=\(d4k1.id)", seq: seq, prefix: "d4-k1-after-del")
            seq += 1
            let r2Del = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=d4-k2-after-del&seq=\(seq)#id=\(d4k2.id)", seq: seq, prefix: "d4-k2-after-del")
            seq += 1
            let fp1Del = (r1Del?["fp"] as? String) ?? "NONE"
            let k1DelOk = (r1Del?["ok"] as? Bool) ?? false
            let k2DelOk = (r2Del?["ok"] as? Bool) ?? false
            log("CM_RESULT case=D4-del-k2 deletedB=\(deletedB) k1_pre=\(d4k1.fp) k1_post=\(fp1Del) k1_ok=\(k1DelOk) k2_ok=\(k2DelOk) verdict=\((k1DelOk && fp1Del == d4k1.fp) ? "same" : "different")")
            if k1DelOk && fp1Del != d4k1.fp {
                runVariantMatrix(credId: d4k1.id, userName: "user-d4a", label: "d4-del-changed", seq: &seq, oldFp: d4k1.fp)
            }

            // Purge Key 2 from Recently Deleted and read Key 1 again
            openPasswordsApp(tag: "d4-pw-purge")
            let purgedB = purgeRecentlyDeleted(filterUser: "user-d4b", prefix: "d4-purge-k2")
            let r1Purge = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=d4-k1-after-purge&seq=\(seq)#id=\(d4k1.id)", seq: seq, prefix: "d4-k1-after-purge", saveShots: true)
            seq += 1
            let fp1Purge = (r1Purge?["fp"] as? String) ?? "NONE"
            let k1PurgeOk = (r1Purge?["ok"] as? Bool) ?? false
            let uvP = (r1Purge?["uv"] as? Bool) ?? false
            log("CM_RESULT case=D4-purge-k2 purged=\(purgedB) k1_pre=\(d4k1.fp) k1_post=\(fp1Purge) ok=\(k1PurgeOk) uv=\(uvP) verdict=\((k1PurgeOk && fp1Purge == d4k1.fp) ? "same" : "different")")
            if k1PurgeOk && fp1Purge != d4k1.fp {
                runVariantMatrix(credId: d4k1.id, userName: "user-d4a", label: "d4-purge-changed", seq: &seq, oldFp: d4k1.fp)
            }
        }

        log("CM_STAGE2_COMPLETE")
    }

    func testCaseD4Only() {
        log("START testCaseD4Only")
        var seq = 300

        // Case D4: two keys sharing ONLY displayName="Avibe Vault"; user.id and user.name differ
        guard let d4k1 = createAndReadTwice(casePrefix: "d4-k1", handle: "fixed-d4a", handleMode: "ascii", userName: "user-d4a", displayName: "Avibe+Vault", seq: &seq),
              let d4k2 = createAndReadTwice(casePrefix: "d4-k2", handle: "unused", handleMode: "random32", userName: "user-d4b", displayName: "Avibe+Vault", seq: &seq) else {
            log("D4_ABORT create_failed")
            return
        }

        // Inspect Passwords app BEFORE deleting anything
        openPasswordsApp(tag: "d4-01-pw-home", saveShot: true)
        let rowsAll = openPasskeysList(filterUser: "localhost", tag: "d4-02-pw-list", saveShot: true)
        let rowsA = rowsAll.filter { $0.label.lowercased().contains("user-d4a") }
        let rowsB = rowsAll.filter { $0.label.lowercased().contains("user-d4b") }
        log("D4_PW_BEFORE_DEL total_localhost=\(rowsAll.count) rows_d4a=\(rowsA.count) rows_d4b=\(rowsB.count)")
        for (idx, r) in rowsAll.enumerated() {
            log("D4_PW_ITEM[\(idx)] label=\(r.label)")
        }

        // Read both before deletion
        let r1Both = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=d4-k1-both&seq=\(seq)#id=\(d4k1.id)", seq: seq, prefix: "d4-03-k1-both")
        seq += 1
        let r2Both = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=d4-k2-both&seq=\(seq)#id=\(d4k2.id)", seq: seq, prefix: "d4-04-k2-both")
        seq += 1
        let fp1Both = (r1Both?["fp"] as? String) ?? "NONE"
        let fp2Both = (r2Both?["fp"] as? String) ?? "NONE"
        log("D4_BOTH_BEFORE_DEL k1_fp=\(fp1Both) k1_vs_pre=\(fp1Both == d4k1.fp ? "same" : "different") k2_fp=\(fp2Both)")

        // Delete Key 2 (user-d4b) keeping Key 1 (user-d4a)
        openPasswordsApp(tag: "d4-05-pw-del")
        let delRows = openPasskeysList(filterUser: "user-d4b", tag: "d4-06-pw-list-del")
        var deletedB = false
        if !delRows.isEmpty {
            delRows[0].tap()
            sleep(2)
            _ = dumpScreen("d4-07-pw-entry-d4b", includePasswords: true, saveShot: true)
            deletedB = deleteCurrentEntry(prefix: "d4-08-del-k2")
        }
        let r1Del = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=d4-k1-after-del&seq=\(seq)#id=\(d4k1.id)", seq: seq, prefix: "d4-09-k1-after-del")
        seq += 1
        let r2Del = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=d4-k2-after-del&seq=\(seq)#id=\(d4k2.id)", seq: seq, prefix: "d4-10-k2-after-del")
        seq += 1
        let fp1Del = (r1Del?["fp"] as? String) ?? "NONE"
        let k1DelOk = (r1Del?["ok"] as? Bool) ?? false
        let k2DelOk = (r2Del?["ok"] as? Bool) ?? false
        log("D4_RESULT stage=del-k2 deletedB=\(deletedB) k1_pre=\(d4k1.fp) k1_post=\(fp1Del) k1_ok=\(k1DelOk) k2_ok=\(k2DelOk) verdict=\((k1DelOk && fp1Del == d4k1.fp) ? "same" : "different")")
        if k1DelOk && fp1Del != d4k1.fp {
            runVariantMatrix(credId: d4k1.id, userName: "user-d4a", label: "d4-del-changed", seq: &seq, oldFp: d4k1.fp)
        }

        // Purge Key 2 from Recently Deleted and read Key 1 again
        openPasswordsApp(tag: "d4-11-pw-purge")
        let purgedB = purgeRecentlyDeleted(filterUser: "user-d4b", prefix: "d4-12-purge-k2", saveShot: true)
        let r1Purge = runSingleStep(url: "http://localhost:\(port)/?mode=get&case=d4-k1-after-purge&seq=\(seq)#id=\(d4k1.id)", seq: seq, prefix: "d4-13-k1-after-purge", saveShots: true)
        seq += 1
        let fp1Purge = (r1Purge?["fp"] as? String) ?? "NONE"
        let k1PurgeOk = (r1Purge?["ok"] as? Bool) ?? false
        let uvP = (r1Purge?["uv"] as? Bool) ?? false
        log("D4_RESULT stage=purge-k2 purged=\(purgedB) k1_pre=\(d4k1.fp) k1_post=\(fp1Purge) ok=\(k1PurgeOk) uv=\(uvP) verdict=\((k1PurgeOk && fp1Purge == d4k1.fp) ? "same" : "different")")
        if k1PurgeOk && fp1Purge != d4k1.fp {
            runVariantMatrix(credId: d4k1.id, userName: "user-d4a", label: "d4-purge-changed", seq: &seq, oldFp: d4k1.fp)
        }

        log("D4_COMPLETE")
    }
}
