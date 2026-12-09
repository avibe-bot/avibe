import Foundation

/// Darwin offline English/Chinese + false-positive fixture verifying `open_conversation`,
/// `send_message`, `/chat/<id>` composer, and `agent_reply` predicate/mapping contracts against
/// the extracted `// BEGIN REHEARSAL INSTANCE PREDICATES` .. `// END REHEARSAL INSTANCE PREDICATES`
/// slice from `ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift`:
///
///   swiftc -O <extracted_predicates.swift> tests/fixtures/ios_rehearsal_bilingual_predicates.swift -o <bin>
///   <bin>
@main
struct RehearsalBilingualPredicatesFixture {
    private typealias P = RehearsalInstancePredicates

    private static func checkLabel(
        _ predicate: NSPredicate,
        label: String,
        placeholder: String = "",
        expected: Bool,
        context: String
    ) {
        let matched = predicate.evaluate(with: ["label": label, "placeholderValue": placeholder])
        precondition(
            matched == expected,
            "[\(context)] expected \(expected), got \(matched) for label=\(label) placeholder=\(placeholder)"
        )
    }

    static func main() {
        // 1. Center `+` labels (legacy "New"/"新建" + renamed "New chat"/"新建会话"), project-name
        //    exclusion via the exact center allowlist, dedicated-name direct allowlist
        //    ("New chat"/"新建会话" only, excluding legacy EN/ZH), and tight tab-bar geometry.
        precondition(P.newSessionCenterDedicatedNames == ["New chat", "新建会话"])
        for ok in ["New", "新建", "New chat", "新建会话"] {
            checkLabel(P.newSessionCenterLabel, label: ok, expected: true, context: "center-new")
        }
        for bad in ["New project", "新建项目", "新项目", "New session", "Close", "New ", "New chat "] {
            checkLabel(P.newSessionCenterLabel, label: bad, expected: false, context: "center-new-reject")
        }
        for ok in ["New chat", "新建会话"] {
            checkLabel(P.newSessionCenterDedicatedLabel, label: ok, expected: true, context: "center-dedicated")
        }
        for bad in ["New", "新建", "New project", "新建项目", "新项目", "New session", "Close", "New chat "] {
            checkLabel(P.newSessionCenterDedicatedLabel, label: bad, expected: false, context: "center-dedicated-reject")
        }
        // ProjectPicker `New` chip hovering 12pt above the bottom tab bar must be rejected.
        precondition(!P.isWithinTabVerticalBounds(candidateMidY: 720, inboxMinY: 732, inboxMaxY: 792))
        precondition(P.isWithinTabVerticalBounds(candidateMidY: 760, inboxMinY: 732, inboxMaxY: 792))
        precondition(!P.isCenterTabHorizontalPosition(candidateMidX: 45, inboxMidX: 45, barMinX: 0, barWidth: 390))
        precondition(P.isCenterTabHorizontalPosition(candidateMidX: 195, inboxMidX: 45, barMinX: 0, barWidth: 390))
        precondition(!P.isCenterTabHorizontalPosition(candidateMidX: 340, inboxMidX: 45, barMinX: 0, barWidth: 390))

        // 2. NewSessionSheet title + error banners (EN & ZH) + false positives
        for ok in ["New session", "新建会话"] {
            checkLabel(P.newSessionTitleLabel, label: ok, expected: true, context: "sheet-title")
        }
        for bad in ["Session", "会话", "New session 2", "Close"] {
            checkLabel(P.newSessionTitleLabel, label: bad, expected: false, context: "sheet-title-reject")
        }
        for ok in ["Couldn't load projects — close and reopen to retry.", "项目加载失败，关掉重开可重试。"] {
            checkLabel(P.newSessionLoadErrorLabel, label: ok, expected: true, context: "sheet-load-err")
        }
        for ok in ["Couldn't start the session. Please try again.", "会话创建失败，请重试。"] {
            checkLabel(P.newSessionCreateFailedLabel, label: ok, expected: true, context: "sheet-create-err")
        }
        checkLabel(P.newSessionCreateFailedLabel, label: "Couldn't start the session.", expected: false, context: "sheet-create-err-reject")
        for ok in ["No projects yet — add one before starting a chat", "还没有项目 — 先添加一个，再开始对话"] {
            checkLabel(P.noProjectForChatLabel, label: ok, expected: true, context: "no-project")
        }

        // 3. NewSessionSheet plain <textarea> (no aria-label -> empty label, matched via placeholderValue)
        for placeholder in ["Describe what you want the agent to do…", "描述你想让 agent 做什么…"] {
            checkLabel(P.newSessionComposer, label: "", placeholder: placeholder, expected: true, context: "sheet-textarea-placeholder")
            checkLabel(P.newSessionComposer, label: placeholder, placeholder: "", expected: true, context: "sheet-textarea-label")
        }
        for wrong in ["Type a message…", "输入消息…", "Type to queue while the agent works…", "Agent 处理中，输入将排队…", "Describe what you want"] {
            checkLabel(P.newSessionComposer, label: "", placeholder: wrong, expected: false, context: "sheet-textarea-reject")
            checkLabel(P.newSessionComposer, label: wrong, placeholder: "", expected: false, context: "sheet-textarea-label-reject")
        }

        // 4. Send button ("Send" / "发送") + false positives
        for ok in ["Send", "发送"] {
            checkLabel(P.sendButtonLabel, label: ok, expected: true, context: "send")
        }
        for bad in ["Send to queue", "排队发送", "Stop", "停止", "Close", "Sending", "发送中"] {
            checkLabel(P.sendButtonLabel, label: bad, expected: false, context: "send-reject")
        }

        // 5. Pre-send exact full draft value predicate (closed comparison, no readback)
        let draft = "Hello! Please reply with the code rehearsal-12345678."
        let draftPredicate = P.exactDraftValue(draft)
        precondition(draftPredicate.evaluate(with: ["value": draft]))
        precondition(!draftPredicate.evaluate(with: ["value": "Hello! Please reply with the code rehearsal-12345678"]))
        precondition(!draftPredicate.evaluate(with: ["value": draft + " "]))
        precondition(!draftPredicate.evaluate(with: ["value": ""]))
        precondition(!draftPredicate.evaluate(with: ["value": NSNull()]))
        precondition(!draftPredicate.evaluate(with: ["value": "描述你想让 agent 做什么…"]))

        // 6. /chat/<id> MentionEditor textbox (aria-label={placeholder} -> label populated, placeholderValue empty)
        let validChatLabels = [
            "Type a message…",
            "输入消息…",
            "Type to queue while the agent works…",
            "Agent 处理中，输入将排队…",
            "Message, or hold to talk",
            "输入消息，或按住说话",
            "Message Vibey…",
            "给奶酪包发消息…",
            "Message Vibey, or hold to talk",
            "给奶酪包发消息，或按住说话",
            "Vibey is on it — you can keep talking…",
            "奶酪包正在忙，有话可以接着说…",
        ]
        for ok in validChatLabels {
            checkLabel(P.chatComposer, label: ok, placeholder: "", expected: true, context: "chat-textbox-label")
            checkLabel(P.chatComposer, label: "", placeholder: ok, expected: true, context: "chat-textbox-placeholder")
        }
        let invalidChatLabels = [
            "Describe what you want the agent to do…",
            "描述你想让 agent 做什么…",
            "Message , or hold to talk",
            "给发消息，或按住说话",
            "Message …",
            "给发消息…",
            "Close",
        ]
        for bad in invalidChatLabels {
            checkLabel(P.chatComposer, label: bad, placeholder: "", expected: false, context: "chat-textbox-reject")
            checkLabel(P.chatComposer, label: "", placeholder: bad, expected: false, context: "chat-textbox-placeholder-reject")
        }

        // 7. Chat Back button ("Back" / "返回") + false positives
        for ok in ["Back", "返回"] {
            checkLabel(P.chatBackLabel, label: ok, expected: true, context: "chat-back")
        }
        for bad in ["Back to Inbox", "回到收件箱", "Back to providers", "Close"] {
            checkLabel(P.chatBackLabel, label: bad, expected: false, context: "chat-back-reject")
        }

        // 8. agent_reply timeout secondary-signal mapping + canonical bar/nav enum order parity
        precondition(RehearsalRecordFormatter.agentReplyTimeoutDetail(agentBubble: .false) == .noReply)
        precondition(RehearsalRecordFormatter.agentReplyTimeoutDetail(agentBubble: .true) == .noEcho)
        precondition(RehearsalRecordFormatter.agentReplyTimeoutDetail(agentBubble: .unknown) == .axUnread)
        precondition(RehearsalBarKind.allCases.map(\.rawValue) == P.barControls.map(\.token))
        precondition(RehearsalNavKind.allCases.map(\.rawValue) == P.navControls.map(\.token))

        // 9. Strict-issue location / raw-type / callsite / issues_before range & format normalization
        precondition(P.normalizeIssueLine(nil).rawValue == "absent")
        precondition(P.normalizeIssueLine(-5).rawValue == "absent")
        precondition(P.normalizeIssueLine(0).rawValue == "absent")
        precondition(P.normalizeIssueLine(1).rawValue == "1")
        precondition(P.normalizeIssueLine(42).rawValue == "42")
        precondition(P.normalizeIssueLine(99_999).rawValue == "99999")
        precondition(P.normalizeIssueLine(100_000).rawValue == "absent")

        precondition(RehearsalIssueRawType.allCases.count == 17)
        precondition(P.normalizeIssueRawType(nil).rawValue == "other")
        precondition(P.normalizeIssueRawType(-1).rawValue == "other")
        for code in 0...15 {
            precondition(P.normalizeIssueRawType(code).rawValue == "\(code)")
        }
        precondition(P.normalizeIssueRawType(16).rawValue == "other")
        precondition(P.normalizeIssueRawType(999).rawValue == "other")

        precondition(P.classifyIssueInTestFile(fileURL: nil) == .unknown)
        precondition(P.classifyIssueInTestFile(fileURL: URL(fileURLWithPath: "/tmp/ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift")) == .true)
        precondition(P.classifyIssueInTestFile(fileURL: URL(fileURLWithPath: "/tmp/ios/AvibeRealGateUITests/RealInstanceGateUITests.swift")) == .false)
        precondition(P.classifyIssueInTestFile(fileURL: URL(fileURLWithPath: "/")) == .unknown)
        precondition(P.classifyIssueInTestFile(fileURL: URL(fileURLWithPath: "/tmp/dir/")) == .unknown)
        precondition(P.classifyIssueInTestFile(fileURL: URL(string: "file://")) == .unknown)
        precondition(P.classifyIssueInTestFile(fileURL: URL(string: "https://example.com/ReviewRehearsalUITests.swift")) == .unknown)

        let recoverableCallsites: Set<RehearsalOpenIssueCallsite> = [
            .pageClassify, .awaiting, .loading, .composerQuery, .navQuery,
        ]
        for callsite in RehearsalOpenIssueCallsite.allCases {
            precondition(callsite.isRecoverableReadOnlySample == recoverableCallsites.contains(callsite))
        }

        precondition(RehearsalRecordFormatter.clampIssuesBefore(-1) == 0)
        precondition(RehearsalRecordFormatter.clampIssuesBefore(0) == 0)
        precondition(RehearsalRecordFormatter.clampIssuesBefore(1) == 1)
        precondition(RehearsalRecordFormatter.clampIssuesBefore(99) == 99)
        precondition(RehearsalRecordFormatter.clampIssuesBefore(150) == 99)

        // 10. Shared row-geometry selector (`selectRowGeometryCenterNew`, called directly by live
        //     `locateOpenConversationCenterNewButton`): offset iPad window, rows at different
        //     absolute `y` (no `[8/9, 1.0]` or `[0.4, 0.6]` band), 4-tab and 3-tab (`x≈0.625`)
        //     layouts, bilingual labels, ProjectPicker `New` exclusion + top-to-bottom/left-to-right
        //     `new1_frame`/`new2_frame` + same-poll WebView-wide `new_total`, missing/ambiguous/
        //     misordered/off-row/non-hittable/bad-frame `Capabilities` anchors, ambiguous/
        //     notHittable/noGeometryMatch, invalidWindow keeping readable `web_w/h` with `unknown`
        //     window/frames/`new_total` and zero anchor/button queries, single-pass
        //     `isButtonHittable`, and mid-round `shouldContinue` aborts.
        struct StubAnchor: Equatable {
            let rect: P.GeometryRect?
            let hittable: Bool

            init(_ rect: P.GeometryRect?, hittable: Bool = true) {
                self.rect = rect
                self.hittable = hittable
            }
        }
        struct StubButton: Equatable {
            let id: Int
            let rect: P.GeometryRect?
            let hittable: Bool
        }
        func runRowSelector(
            webFrame: P.GeometryRect?,
            windows: [P.GeometryRect?],
            inbox: [P.GeometryRect?],
            workbench: [P.GeometryRect?],
            capabilities: [StubAnchor] = [],
            newButtons: [StubButton]
        ) -> (
            result: P.RowGeometrySelectionResult<StubButton>,
            anchorsLoaded: Int,
            buttonsLoaded: Int,
            hittableCheckedIds: [Int]
        ) {
            var anchorsLoaded = 0
            var buttonsLoaded = 0
            var hittableCheckedIds: [Int] = []
            let result = P.selectRowGeometryCenterNew(
                loadWebFrame: { webFrame },
                loadWindows: { windows },
                windowFrame: { $0 },
                loadInboxAnchors: {
                    anchorsLoaded += 1
                    return inbox.map { StubAnchor($0) }
                },
                loadWorkbenchAnchors: {
                    anchorsLoaded += 1
                    return workbench.map { StubAnchor($0) }
                },
                loadCapabilitiesAnchors: {
                    anchorsLoaded += 1
                    return capabilities
                },
                isCapabilitiesHittable: { $0.hittable },
                anchorFrame: { $0.rect },
                loadNewButtons: {
                    buttonsLoaded += 1
                    return newButtons
                },
                buttonFrame: { $0.rect },
                isButtonHittable: { btn in
                    hittableCheckedIds.append(btn.id)
                    return btn.hittable
                }
            )
            return (result, anchorsLoaded, buttonsLoaded, hittableCheckedIds)
        }

        // Bilingual anchor predicates (EN + ZH)
        for ok in ["Inbox", "4 Inbox", "Inbox 99+", "收件箱", "4 收件箱", "收件箱 99+"] {
            checkLabel(P.inboxTabLabel, label: ok, expected: true, context: "row-inbox")
        }
        for ok in ["Workbench", "工作台"] {
            checkLabel(P.workbenchNavLabel, label: ok, expected: true, context: "row-workbench")
        }
        for ok in ["Capabilities", "能力"] {
            checkLabel(P.capabilitiesNavLabel, label: ok, expected: true, context: "row-capabilities")
        }

        // 10a. 4-tab layout on iPhone 18 Pro (440x956) with ProjectPicker `New` high above row +
        //      bottom-bar `New` between Workbench and Capabilities. Verify top-to-bottom sorting
        //      of `new1_frame` (ProjectPicker) and `new2_frame` (bottom-bar New), WebView-wide
        //      same-poll `newTotal == 2` (NOT filtered down to 1!), and at-most-once
        //      `isButtonHittable` per matched `New` button.
        let phone440 = P.GeometryRect(minX: 0, minY: 0, width: 440, height: 956)
        let inbox440 = P.GeometryRect(minX: 12, minY: 866, width: 70, height: 56) // midX=47 (11%), midY=894 (94%)
        let wb440 = P.GeometryRect(minX: 100, minY: 866, width: 70, height: 56) // midX=135 (31%), midY=894 (94%)
        let cap440 = P.GeometryRect(minX: 270, minY: 866, width: 70, height: 56) // midX=305 (69%), midY=894 (94%)
        let projNew440 = StubButton(id: 0, rect: P.GeometryRect(minX: 188, minY: 600, width: 64, height: 32), hittable: true)
        let barNew440 = StubButton(id: 1, rect: P.GeometryRect(minX: 196, minY: 874, width: 48, height: 48), hittable: true)
        let r4Tab = runRowSelector(
            webFrame: phone440,
            windows: [phone440],
            inbox: [inbox440],
            workbench: [wb440],
            capabilities: [StubAnchor(cap440)],
            newButtons: [barNew440, projNew440] // deliberately unsorted input order
        )
        if case .picked(let picked, let ic, let wc, let snap) = r4Tab.result {
            precondition(picked == barNew440 && ic == 1 && wc == 1)
            precondition(snap.windowW == .pt(440) && snap.windowH == .pt(956))
            precondition(snap.webW == .pt(440) && snap.webH == .pt(956))
            precondition(snap.inboxFrame == .rect(x: 11, y: 94, w: 70, h: 56), "\(snap.inboxFrame)")
            precondition(snap.workbenchFrame == .rect(x: 31, y: 94, w: 70, h: 56), "\(snap.workbenchFrame)")
            // Top-to-bottom sort: ProjectPicker (y=600 -> midY=616 -> 64%) is new1, bottom bar (94%) is new2!
            precondition(snap.new1Frame == .rect(x: 50, y: 64, w: 64, h: 32), "\(snap.new1Frame)")
            precondition(snap.new2Frame == .rect(x: 50, y: 94, w: 48, h: 48), "\(snap.new2Frame)")
            precondition(snap.newTotal == 2, "Expected WebView-wide newTotal=2, got \(String(describing: snap.newTotal))")
        } else {
            preconditionFailure("Expected .picked for 4-tab layout, got \(r4Tab.result)")
        }
        precondition(r4Tab.hittableCheckedIds == [1, 0], "Each matched New button must be checked once! got \(r4Tab.hittableCheckedIds)")

        // 10b. 3-tab layout (genuinely absent Capabilities!) where `New` sits right of Workbench
        //      at x≈0.625 AND at a DIFFERENT absolute y (y ≈ 0.55 of window height).
        let midRowInbox = P.GeometryRect(minX: 20, minY: 492, width: 70, height: 56) // midX=55, midY=520 (54%)
        let midRowWb = P.GeometryRect(minX: 130, minY: 492, width: 70, height: 56) // midX=165, midY=520 (54%)
        let midRowNew = StubButton(id: 2, rect: P.GeometryRect(minX: 251, minY: 496, width: 48, height: 48), hittable: true) // midX=275 (62.5%), midY=520 (54%)
        let r3TabMidY = runRowSelector(
            webFrame: phone440,
            windows: [phone440],
            inbox: [midRowInbox],
            workbench: [midRowWb],
            capabilities: [],
            newButtons: [midRowNew]
        )
        if case .picked(let picked, _, _, let snap) = r3TabMidY.result {
            precondition(picked == midRowNew)
            precondition(snap.new1Frame == .rect(x: 63, y: 54, w: 48, h: 48), "\(snap.new1Frame)")
            precondition(snap.new2Frame == .unknown)
            precondition(snap.newTotal == 1)
        } else {
            preconditionFailure("Expected .picked for 3-tab mid-Y layout, got \(r3TabMidY.result)")
        }

        // 10c. Nonzero-origin offset iPad window: origin=(320, 64), size=(440, 900); WebView inset
        //      by 20pt does NOT get double-added to window-relative x,y encoding!
        let ipadSplit = P.GeometryRect(minX: 320, minY: 64, width: 440, height: 900)
        let ipadWeb = P.GeometryRect(minX: 320, minY: 84, width: 440, height: 880)
        let ipadInbox = P.GeometryRect(minX: 320 + 12, minY: 64 + 780, width: 70, height: 56) // relMidX=47 (11%), relMidY=808 (90%)
        let ipadWb = P.GeometryRect(minX: 320 + 100, minY: 64 + 780, width: 70, height: 56) // relMidX=135 (31%), relMidY=808 (90%)
        let ipadCap = P.GeometryRect(minX: 320 + 270, minY: 64 + 780, width: 70, height: 56)
        let ipadNew = StubButton(id: 3, rect: P.GeometryRect(minX: 320 + 196, minY: 64 + 784, width: 48, height: 48), hittable: true) // relMidX=220 (50%), relMidY=808 (90%)
        let rIpad = runRowSelector(
            webFrame: ipadWeb,
            windows: [ipadSplit],
            inbox: [ipadInbox],
            workbench: [ipadWb],
            capabilities: [StubAnchor(ipadCap)],
            newButtons: [ipadNew]
        )
        if case .picked(let picked, _, _, let snap) = rIpad.result {
            precondition(picked == ipadNew)
            precondition(snap.windowW == .pt(440) && snap.windowH == .pt(900))
            precondition(snap.webW == .pt(440) && snap.webH == .pt(880))
            precondition(snap.inboxFrame == .rect(x: 11, y: 90, w: 70, h: 56), "\(snap.inboxFrame)")
            precondition(snap.workbenchFrame == .rect(x: 31, y: 90, w: 70, h: 56), "\(snap.workbenchFrame)")
            precondition(snap.new1Frame == .rect(x: 50, y: 90, w: 48, h: 48), "\(snap.new1Frame)")
            precondition(snap.newTotal == 1)
        } else {
            preconditionFailure("Expected .picked on offset iPad window, got \(rIpad.result)")
        }

        // 10d. Missing / ambiguous / misordered / off-row / non-hittable / bad-frame anchors MUST
        //      fail closed as `.anchorMissing` while preserving same-poll `newTotal` & frames.
        let rNoInbox = runRowSelector(webFrame: phone440, windows: [phone440], inbox: [], workbench: [wb440], newButtons: [barNew440])
        if case .anchorMissing(let ic, let wc, let snap) = rNoInbox.result {
            precondition(ic == 0 && wc == 1 && snap.inboxFrame == .unknown && snap.workbenchFrame != .unknown && snap.new1Frame != .unknown && snap.newTotal == 1)
        } else { preconditionFailure("Expected .anchorMissing for missing Inbox") }

        // Swapped left/right order (Workbench left of Inbox) -> anchorMissing
        let rSwapped = runRowSelector(webFrame: phone440, windows: [phone440], inbox: [wb440], workbench: [inbox440], newButtons: [barNew440])
        if case .anchorMissing = rSwapped.result {} else { preconditionFailure("Expected .anchorMissing for swapped Inbox/Workbench") }

        // Workbench vertical center offset == Inbox height (strict `<` fails!) -> anchorMissing
        let offRowWb = P.GeometryRect(minX: 100, minY: 866 - 56, width: 70, height: 56) // |midY diff| == 56 == inbox.height
        let rOffRowWb = runRowSelector(webFrame: phone440, windows: [phone440], inbox: [inbox440], workbench: [offRowWb], newButtons: [barNew440])
        if case .anchorMissing = rOffRowWb.result {} else { preconditionFailure("Expected .anchorMissing for off-row Workbench") }

        // Capabilities present but left of Workbench, off-row, non-hittable, bad frame, or
        // multiple (even if one is non-hittable!) -> MUST fail closed as `.anchorMissing` and
        // NEVER relax the upper bound to 3-tab mode!
        let badCapOrder = P.GeometryRect(minX: 80, minY: 866, width: 70, height: 56) // midX=115 < wb midX=135
        let rBadCapOrder = runRowSelector(webFrame: phone440, windows: [phone440], inbox: [inbox440], workbench: [wb440], capabilities: [StubAnchor(badCapOrder)], newButtons: [barNew440])
        if case .anchorMissing = rBadCapOrder.result {} else { preconditionFailure("Expected .anchorMissing for misordered Capabilities") }

        let rightOfCapNew = StubButton(id: 10, rect: P.GeometryRect(minX: 360, minY: 874, width: 48, height: 48), hittable: true)
        let rNonHitCap = runRowSelector(
            webFrame: phone440, windows: [phone440], inbox: [inbox440], workbench: [wb440],
            capabilities: [StubAnchor(cap440, hittable: false)],
            newButtons: [rightOfCapNew]
        )
        if case .anchorMissing(_, _, let snap) = rNonHitCap.result {
            precondition(snap.newTotal == 1)
        } else { preconditionFailure("Non-hittable Capabilities must fail closed as .anchorMissing, not relax to 3-tab! got \(rNonHitCap.result)") }

        let rBadCapFrame = runRowSelector(
            webFrame: phone440, windows: [phone440], inbox: [inbox440], workbench: [wb440],
            capabilities: [StubAnchor(nil, hittable: true)],
            newButtons: [rightOfCapNew]
        )
        if case .anchorMissing = rBadCapFrame.result {} else { preconditionFailure("Bad-frame Capabilities must fail closed as .anchorMissing, got \(rBadCapFrame.result)") }

        let rTwoCaps = runRowSelector(
            webFrame: phone440, windows: [phone440], inbox: [inbox440], workbench: [wb440],
            capabilities: [StubAnchor(cap440, hittable: true), StubAnchor(cap440, hittable: false)],
            newButtons: [barNew440]
        )
        if case .anchorMissing = rTwoCaps.result {} else { preconditionFailure("Expected .anchorMissing for ambiguous Capabilities") }

        // 10e. Row-geometry candidate rejections: Project New (wrong size / high row), New right of
        //      Capabilities, size <40 or >56 -> `.noGeometryMatch`, while `newTotal` still counts
        //      ALL WebView-wide hittable matched `New` buttons (including invalid-frame hittable
        //      ones, excluding non-hittable ones)!
        let smallNew = StubButton(id: 11, rect: P.GeometryRect(minX: 196, minY: 874, width: 39.9, height: 48), hittable: true)
        let largeNew = StubButton(id: 12, rect: P.GeometryRect(minX: 196, minY: 874, width: 56.1, height: 48), hittable: false)
        let badFrameHitNew = StubButton(id: 13, rect: nil, hittable: true)
        let rNoMatch = runRowSelector(
            webFrame: phone440,
            windows: [phone440],
            inbox: [inbox440],
            workbench: [wb440],
            capabilities: [StubAnchor(cap440)],
            newButtons: [projNew440, rightOfCapNew, smallNew, largeNew, badFrameHitNew]
        )
        if case .noGeometryMatch(let ic, let wc, let snap) = rNoMatch.result {
            precondition(ic == 1 && wc == 1)
            precondition(snap.newTotal == 4, "Expected WebView-wide hittable newTotal=4, got \(String(describing: snap.newTotal))")
        } else { preconditionFailure("Expected .noGeometryMatch, got \(rNoMatch.result)") }
        precondition(rNoMatch.hittableCheckedIds == [0, 10, 11, 12, 13])

        // 10f. Multiple qualifying hittable New buttons -> `.ambiguous(2)`; qualifying non-hittable -> `.notHittable(1)`.
        let barNew2 = StubButton(id: 20, rect: P.GeometryRect(minX: 202, minY: 876, width: 44, height: 44), hittable: true)
        let rAmbig = runRowSelector(
            webFrame: phone440, windows: [phone440], inbox: [inbox440], workbench: [wb440], capabilities: [StubAnchor(cap440)],
            newButtons: [barNew440, barNew2]
        )
        if case .ambiguous(let hc, _, _, let snap) = rAmbig.result {
            precondition(hc == 2 && snap.newTotal == 2)
        } else { preconditionFailure("Expected .ambiguous(2), got \(rAmbig.result)") }
        precondition(rAmbig.hittableCheckedIds == [1, 20])

        let nonHitNew = StubButton(id: 21, rect: P.GeometryRect(minX: 196, minY: 874, width: 48, height: 48), hittable: false)
        let rNotHit = runRowSelector(
            webFrame: phone440, windows: [phone440], inbox: [inbox440], workbench: [wb440], capabilities: [StubAnchor(cap440)],
            newButtons: [projNew440, nonHitNew]
        )
        if case .notHittable(let pc, _, _, let snap) = rNotHit.result {
            precondition(pc == 1 && snap.newTotal == 1, "ProjectPicker New is hittable (newTotal=1) while bar New is notHittable")
        } else { preconditionFailure("Expected .notHittable(1), got \(rNotHit.result)") }
        precondition(rNotHit.hittableCheckedIds == [0, 21])

        // 10g. Missing / invalid / multiple windows -> `.invalidWindow` with `window_w/h=unknown`,
        //      all 4 frames `unknown`, `newTotal=nil` (`new_total=unknown`), while independently
        //      preserving readable `web_w/h` AND NEVER calling anchor or button loaders!
        let rNoWin = runRowSelector(webFrame: phone440, windows: [], inbox: [inbox440], workbench: [wb440], newButtons: [barNew440])
        if case .invalidWindow(let snap) = rNoWin.result {
            precondition(snap.windowW == .unknown && snap.windowH == .unknown)
            precondition(snap.webW == .pt(440) && snap.webH == .pt(956))
            precondition(snap.inboxFrame == .unknown && snap.workbenchFrame == .unknown && snap.new1Frame == .unknown && snap.new2Frame == .unknown)
            precondition(snap.newTotal == nil)
        } else { preconditionFailure("Expected .invalidWindow for empty windows") }
        precondition(rNoWin.anchorsLoaded == 0 && rNoWin.buttonsLoaded == 0 && rNoWin.hittableCheckedIds.isEmpty)

        let rTwoWin = runRowSelector(webFrame: nil, windows: [phone440, ipadSplit], inbox: [inbox440], workbench: [wb440], newButtons: [barNew440])
        if case .invalidWindow(let snap) = rTwoWin.result {
            precondition(snap == .unknown && snap.newTotal == nil)
        } else { preconditionFailure("Expected .invalidWindow(.unknown) for 2 windows + nil web") }
        precondition(rTwoWin.anchorsLoaded == 0 && rTwoWin.buttonsLoaded == 0)

        // 10h. Mid-round `shouldContinue` aborts discard the round immediately without further queries.
        do {
            var keepGoing = true
            var anchorsCalled = 0
            var buttonsCalled = 0
            let rAbort: P.RowGeometrySelectionResult<StubButton> = P.selectRowGeometryCenterNew(
                shouldContinue: { keepGoing },
                loadWebFrame: { phone440 },
                loadWindows: { [phone440] },
                windowFrame: { rect in keepGoing = false; return rect },
                loadInboxAnchors: { anchorsCalled += 1; return [StubAnchor(inbox440)] },
                loadWorkbenchAnchors: { anchorsCalled += 1; return [StubAnchor(wb440)] },
                loadCapabilitiesAnchors: { anchorsCalled += 1; return [] },
                isCapabilitiesHittable: { $0.hittable },
                anchorFrame: { $0.rect },
                loadNewButtons: { buttonsCalled += 1; return [barNew440] },
                buttonFrame: { $0.rect },
                isButtonHittable: { $0.hittable }
            )
            precondition(rAbort == .aborted && anchorsCalled == 0 && buttonsCalled == 0)
        }
        do {
            var keepGoing = true
            var hittableCalls = 0
            let rAbortMidButtons: P.RowGeometrySelectionResult<StubButton> = P.selectRowGeometryCenterNew(
                shouldContinue: { keepGoing },
                loadWebFrame: { phone440 },
                loadWindows: { [phone440] },
                windowFrame: { $0 },
                loadInboxAnchors: { [StubAnchor(inbox440)] },
                loadWorkbenchAnchors: { [StubAnchor(wb440)] },
                loadCapabilitiesAnchors: { [StubAnchor(cap440)] },
                isCapabilitiesHittable: { $0.hittable },
                anchorFrame: { $0.rect },
                loadNewButtons: { [projNew440, barNew440] },
                buttonFrame: { $0.rect },
                isButtonHittable: { btn in
                    hittableCalls += 1
                    keepGoing = false
                    return btn.hittable
                }
            )
            precondition(rAbortMidButtons == .aborted && hittableCalls == 1)
        }

        // 10i. Dedicated-name direct selector (`selectUniqueDedicatedNewChatButton`, Path 0 of
        //      live `locateOpenConversationCenterNewButton`): scoped strictly to WebView buttons
        //      matching `newSessionCenterDedicatedLabel` (`"New chat"` / `"新建会话"`).
        struct StubWebElement: Equatable {
            enum Role { case button, staticText }
            let id: Int
            let role: Role
            let label: String
            let hittable: Bool
        }
        func runDedicatedDirect(_ elements: [StubWebElement]) -> (result: P.NameDirectSelectionResult<StubWebElement>, hittableChecks: [Int]) {
            var checks: [Int] = []
            let result = P.selectUniqueDedicatedNewChatButton(
                loadDedicatedButtons: {
                    elements.filter {
                        $0.role == .button && P.newSessionCenterDedicatedLabel.evaluate(with: ["label": $0.label])
                    }
                },
                isButtonHittable: { btn in
                    checks.append(btn.id)
                    return btn.hittable
                }
            )
            return (result, checks)
        }
        // Unique hittable EN "New chat" / ZH "新建会话" button succeeds (ignoring project-only buttons
        // and same-text "新建会话" sheet staticText headings).
        let enChatBtn = StubWebElement(id: 101, role: .button, label: "New chat", hittable: true)
        let zhChatBtn = StubWebElement(id: 102, role: .button, label: "新建会话", hittable: true)
        let enProjBtn = StubWebElement(id: 103, role: .button, label: "New project", hittable: true)
        let zhProjBtn = StubWebElement(id: 104, role: .button, label: "新建项目", hittable: true)
        let zhLegacyProjBtn = StubWebElement(id: 105, role: .button, label: "新项目", hittable: true)
        let zhSheetHeading = StubWebElement(id: 106, role: .staticText, label: "新建会话", hittable: true)
        let rDirectEn = runDedicatedDirect([enProjBtn, enChatBtn])
        precondition(rDirectEn.result == .picked(enChatBtn) && rDirectEn.hittableChecks == [101])
        let rDirectZh = runDedicatedDirect([zhProjBtn, zhLegacyProjBtn, zhSheetHeading, zhChatBtn])
        precondition(rDirectZh.result == .picked(zhChatBtn) && rDirectZh.hittableChecks == [102])
        // Sheet staticText alone ("新建会话") is NOT a button and must never match.
        let rHeadingOnly = runDedicatedDirect([zhSheetHeading])
        precondition(rHeadingOnly.result == .noUniqueHittableMatch && rHeadingOnly.hittableChecks.isEmpty)
        // Legacy "New" / "新建" buttons must NEVER take the dedicated name-direct path.
        let rLegacyEn = runDedicatedDirect([StubWebElement(id: 107, role: .button, label: "New", hittable: true)])
        precondition(rLegacyEn.result == .noUniqueHittableMatch && rLegacyEn.hittableChecks.isEmpty)
        let rLegacyZh = runDedicatedDirect([StubWebElement(id: 108, role: .button, label: "新建", hittable: true)])
        precondition(rLegacyZh.result == .noUniqueHittableMatch && rLegacyZh.hittableChecks.isEmpty)
        // Unique dedicated button that is NOT hittable must fail closed (falls through).
        let rUnreadyEn = runDedicatedDirect([StubWebElement(id: 109, role: .button, label: "New chat", hittable: false)])
        precondition(rUnreadyEn.result == .noUniqueHittableMatch && rUnreadyEn.hittableChecks == [109])
        let rUnreadyZh = runDedicatedDirect([StubWebElement(id: 110, role: .button, label: "新建会话", hittable: false)])
        precondition(rUnreadyZh.result == .noUniqueHittableMatch && rUnreadyZh.hittableChecks == [110])
        // Multiple matching buttons (even when the second is NOT hittable!) must fail uniqueness
        // without calling `isButtonHittable` on either.
        let rDupBothHit = runDedicatedDirect([enChatBtn, StubWebElement(id: 111, role: .button, label: "New chat", hittable: true)])
        precondition(rDupBothHit.result == .noUniqueHittableMatch && rDupBothHit.hittableChecks.isEmpty)
        let rDupSecondNonHit = runDedicatedDirect([zhChatBtn, StubWebElement(id: 112, role: .button, label: "新建会话", hittable: false)])
        precondition(rDupSecondNonHit.result == .noUniqueHittableMatch && rDupSecondNonHit.hittableChecks.isEmpty)
        // Mid-query `shouldContinue` aborts before/after button load and hittable check.
        do {
            var keepGoing = true
            var hittableCalls = 0
            let rAbortLoad: P.NameDirectSelectionResult<StubWebElement> = P.selectUniqueDedicatedNewChatButton(
                shouldContinue: { keepGoing },
                loadDedicatedButtons: { keepGoing = false; return [enChatBtn] },
                isButtonHittable: { _ in hittableCalls += 1; return true }
            )
            precondition(rAbortLoad == .aborted && hittableCalls == 0)
        }
        do {
            var keepGoing = true
            let rAbortHit: P.NameDirectSelectionResult<StubWebElement> = P.selectUniqueDedicatedNewChatButton(
                shouldContinue: { keepGoing },
                loadDedicatedButtons: { [enChatBtn] },
                isButtonHittable: { _ in keepGoing = false; return true }
            )
            precondition(rAbortHit == .aborted)
        }

        // 11. Dimension/frame encoding boundaries (0..999, no leading zeros, overflow/negative clamping,
        //     invalid/non-finite -> unknown), `open_conversation` diagnostic clamping, `landing_by`,
        //     and presence guard.
        precondition(P.encodeDiagDimension(nil) == .unknown)
        precondition(P.encodeDiagDimension(0) == .unknown)
        precondition(P.encodeDiagDimension(-5) == .unknown)
        precondition(P.encodeDiagDimension(.nan) == .unknown)
        precondition(P.encodeDiagDimension(.infinity) == .unknown)
        precondition(P.encodeDiagDimension(0.4).rawValue == "0")
        precondition(P.encodeDiagDimension(439.6).rawValue == "440")
        precondition(P.encodeDiagDimension(1500.0).rawValue == "999")
        precondition(P.encodeDiagDimension(1e300).rawValue == "999")

        // Negative relative position clamps to 0; far-beyond-window clamps to 999 without Int overflow.
        let leftOutside = P.GeometryRect(minX: -500, minY: -500, width: 48, height: 48)
        precondition(P.encodeDiagFrame(leftOutside, in: phone440).rawValue == "0,0,48,48")
        let farOutside = P.GeometryRect(minX: 1e10, minY: 1e10, width: 2000, height: 2000)
        precondition(P.encodeDiagFrame(farOutside, in: phone440).rawValue == "999,999,999,999")
        precondition(P.encodeDiagFrame(nil, in: phone440) == .unknown)
        precondition(P.encodeDiagFrame(inbox440, in: nil) == .unknown)
        precondition(RehearsalDiagDimension.pt(-10).rawValue == "0")
        precondition(RehearsalDiagDimension.pt(1200).rawValue == "999")
        precondition(RehearsalDiagFrame.rect(x: -1, y: 1000, w: 0, h: 999).rawValue == "0,999,0,999")

        precondition(RehearsalRecordFormatter.clampOpenConversationCount(-3) == 0)
        precondition(RehearsalRecordFormatter.clampOpenConversationCount(0) == 0)
        precondition(RehearsalRecordFormatter.clampOpenConversationCount(9) == 9)
        precondition(RehearsalRecordFormatter.clampOpenConversationCount(42) == 9)
        precondition(RehearsalOpenConversationLandingBy(openLanding: .workbenchMember) == .tabbar)
        precondition(RehearsalOpenConversationLandingBy(openLanding: .workbench) == .composer)
        precondition(RehearsalOpenConversationLandingBy(openLanding: .other) == .unknown)
        precondition(RehearsalOpenConversationLandingBy(openLanding: nil) == .unknown)

        let sampleDiag = RehearsalOpenConversationDiagnostic(
            navContainers: 12, inboxItems: 1, workbenchLinks: 1, newInBar: 1, newTotal: 15,
            lookupPath: .rowGeometry, centerTapped: true, sheetTitleSeen: true, sheetErrorSeen: false,
            noProjectSeen: false, lastUnmet: .sendElsewhere, plusTapReturned: .true,
            sheetReady: .false, backTappedFirst: false, landingBy: .composer,
            windowW: .pt(440), windowH: .pt(956), webW: .pt(440), webH: .pt(956),
            inboxFrame: .rect(x: 11, y: 94, w: 70, h: 56),
            workbenchFrame: .rect(x: 31, y: 94, w: 70, h: 56),
            new1Frame: .rect(x: 50, y: 64, w: 64, h: 32),
            new2Frame: .rect(x: 50, y: 94, w: 48, h: 48)
        )
        let failedLine = RehearsalRecordFormatter.formatRecord(
            step: .openConversation, result: .failed, ms: 16_800,
            detail: .newConversationUnavailable, openConversationDiagnostic: sampleDiag, issuesBefore: 1
        )
        precondition(failedLine.hasSuffix(
            " detail=new_conversation_unavailable nav_containers=9 inbox_items=1 workbench_links=1 new_in_bar=1 new_total=9 lookup_path=row_geometry center_tapped=true sheet_title_seen=true sheet_error_seen=false no_project_seen=false last_unmet=send_elsewhere plus_tap_returned=true sheet_ready=false back_tapped_first=false landing_by=composer window_w=440 window_h=956 web_w=440 web_h=956 inbox_frame=11,94,70,56 workbench_frame=31,94,70,56 new1_frame=50,64,64,32 new2_frame=50,94,48,48 issues_before=1"
        ), failedLine)
        let unknownNewTotalDiag = RehearsalOpenConversationDiagnostic(
            navContainers: 1, inboxItems: 1, workbenchLinks: 1, newInBar: 1, newTotal: nil,
            lookupPath: .semanticNav, centerTapped: true, sheetTitleSeen: false, sheetErrorSeen: false,
            noProjectSeen: false, lastUnmet: .sheetTitle, plusTapReturned: .true,
            sheetReady: .false, backTappedFirst: false, landingBy: .tabbar
        )
        let unknownLine = RehearsalRecordFormatter.formatRecord(
            step: .openConversation, result: .failed, ms: 500,
            detail: .newConversationUnavailable, openConversationDiagnostic: unknownNewTotalDiag, issuesBefore: nil
        )
        precondition(unknownLine.hasSuffix(
            " detail=new_conversation_unavailable nav_containers=1 inbox_items=1 workbench_links=1 new_in_bar=1 new_total=unknown lookup_path=semantic_nav center_tapped=true sheet_title_seen=false sheet_error_seen=false no_project_seen=false last_unmet=sheet_title plus_tap_returned=true sheet_ready=false back_tapped_first=false landing_by=tabbar window_w=unknown window_h=unknown web_w=unknown web_h=unknown inbox_frame=unknown workbench_frame=unknown new1_frame=unknown new2_frame=unknown"
        ), unknownLine)
        for (res, det) in [(RehearsalResult.passed, RehearsalDetail.ok), (.failed, .testIssue), (.skipped, .afterFailure)] {
            let line = RehearsalRecordFormatter.formatRecord(
                step: .openConversation, result: res, ms: 10,
                detail: det, openConversationDiagnostic: sampleDiag, issuesBefore: 1
            )
            precondition(!line.contains("nav_containers=") && !line.contains("window_w="), line)
        }

        print("bilingual-predicates=ok")
    }
}
