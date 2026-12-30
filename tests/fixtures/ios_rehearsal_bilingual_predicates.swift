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
        precondition(P.newSessionCenterDedicatedNames == ["New chat", "新建会话", "New topic", "新建话题"])
        for ok in ["New", "新建", "New chat", "新建会话", "New topic", "新建话题"] {
            checkLabel(P.newSessionCenterLabel, label: ok, expected: true, context: "center-new")
        }
        for bad in ["New project", "新建项目", "新项目", "New session", "Close", "New ", "New chat "] {
            checkLabel(P.newSessionCenterLabel, label: bad, expected: false, context: "center-new-reject")
        }
        for ok in ["New chat", "新建会话", "New topic", "新建话题"] {
            checkLabel(P.newSessionCenterDedicatedLabel, label: ok, expected: true, context: "center-dedicated")
        }
        for bad in ["New", "新建", "New project", "新建项目", "新项目", "New session", "Close", "New chat "] {
            checkLabel(P.newSessionCenterDedicatedLabel, label: bad, expected: false, context: "center-dedicated-reject")
        }
        for ok in ["New", "新建"] {
            checkLabel(P.newSessionCenterLegacyLabel, label: ok, expected: true, context: "center-legacy")
        }
        for bad in ["New chat", "新建会话", "New project", "新建项目", "新项目", "New session", "Close"] {
            checkLabel(P.newSessionCenterLegacyLabel, label: bad, expected: false, context: "center-legacy-reject")
        }
        // ProjectPicker `New` chip hovering 12pt above the bottom tab bar must be rejected.
        precondition(!P.isWithinTabVerticalBounds(candidateMidY: 720, inboxMinY: 732, inboxMaxY: 792))
        precondition(P.isWithinTabVerticalBounds(candidateMidY: 760, inboxMinY: 732, inboxMaxY: 792))
        precondition(!P.isCenterTabHorizontalPosition(candidateMidX: 45, inboxMidX: 45, barMinX: 0, barWidth: 390))
        precondition(P.isCenterTabHorizontalPosition(candidateMidX: 195, inboxMidX: 45, barMinX: 0, barWidth: 390))
        precondition(!P.isCenterTabHorizontalPosition(candidateMidX: 340, inboxMidX: 45, barMinX: 0, barWidth: 390))

        // 2. NewSessionSheet title + error banners (EN & ZH) + false positives
        for ok in ["New topic", "新建话题"] {
            checkLabel(P.newSessionTitleLabel, label: ok, expected: true, context: "sheet-title")
        }
        for bad in ["Session", "会话", "New session 2", "Close"] {
            checkLabel(P.newSessionTitleLabel, label: bad, expected: false, context: "sheet-title-reject")
        }
        for ok in ["Couldn't load projects — close and reopen to retry.", "项目加载失败，关掉重开可重试。"] {
            checkLabel(P.newSessionLoadErrorLabel, label: ok, expected: true, context: "sheet-load-err")
        }
        for ok in ["Couldn't start the topic. Please try again.", "话题创建失败，请重试。"] {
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

        // 10. Shared `#5146` row-geometry selector (`selectRowGeometryCenterNew`, called directly
        //     by live `locateOpenConversationCenterNewButton`): WebView-first reference (never
        //     querying `app.windows` when WebView frame is valid), unique-window fallback only when
        //     WebView frame is invalid (enumerating ALL windows for exact `window_count` /
        //     `window_valid_count`), counts preserved even when both references fail
        //     (`.invalidWindow` with all frames `unknown`), no hard `40...56pt` size gate, offset
        //     window normalization, 4-tab and 3-tab mid-Y layouts, ProjectPicker `New` exclusion,
        //     non-hittable/bad-frame/ambiguous `Capabilities` fail-closed as `.anchorMissing`,
        //     `ambiguous`/`notHittable`/`noGeometryMatch`, and mid-round `shouldContinue` aborts.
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
            navCount: Int = 0,
            webFrame: P.GeometryRect?,
            windows: [P.GeometryRect?],
            inbox: [P.GeometryRect?],
            workbench: [P.GeometryRect?],
            capabilities: [StubAnchor] = [],
            newButtons: [StubButton]
        ) -> (
            result: P.RowGeometrySelectionResult<StubButton>,
            windowsLoaded: Int,
            anchorsLoaded: Int,
            buttonsLoaded: Int,
            hittableCheckedIds: [Int]
        ) {
            var windowsLoaded = 0
            var anchorsLoaded = 0
            var buttonsLoaded = 0
            var hittableCheckedIds: [Int] = []
            let result = P.selectRowGeometryCenterNew(
                loadNavContainerCount: { navCount },
                loadWebFrame: { webFrame },
                loadWindows: {
                    windowsLoaded += 1
                    return windows
                },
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
            return (result, windowsLoaded, anchorsLoaded, buttonsLoaded, hittableCheckedIds)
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

        // 10a. WebView-first reference on iPhone 18 Pro (440x956) even when `windows` is empty or
        //      multiple (like #14!): MUST NOT query `loadWindows` (`windowsLoaded == 0`), reports
        //      `windowCount=nil`, `windowValidCount=nil`, `windowW/H=unknown`, `webW/H=440/956`,
        //      excludes ProjectPicker `New` above row, sorts `new1_frame`/`new2_frame` top-to-bottom,
        //      and records WebView-wide `newTotal == 2` in a single `isButtonHittable` pass.
        let phone440 = P.GeometryRect(minX: 0, minY: 0, width: 440, height: 956)
        let inbox440 = P.GeometryRect(minX: 12, minY: 866, width: 70, height: 56) // midX=47 (11%), midY=894 (94%)
        let wb440 = P.GeometryRect(minX: 100, minY: 866, width: 70, height: 56) // midX=135 (31%), midY=894 (94%)
        let cap440 = P.GeometryRect(minX: 270, minY: 866, width: 70, height: 56) // midX=305 (69%), midY=894 (94%)
        let projNew440 = StubButton(id: 0, rect: P.GeometryRect(minX: 188, minY: 600, width: 64, height: 32), hittable: true)
        let barNew440 = StubButton(id: 1, rect: P.GeometryRect(minX: 196, minY: 874, width: 48, height: 48), hittable: true)
        let r4Tab = runRowSelector(
            navCount: 0,
            webFrame: phone440,
            windows: [], // empty windows would have failed #14; WebView-first must NOT even query it!
            inbox: [inbox440],
            workbench: [wb440],
            capabilities: [StubAnchor(cap440)],
            newButtons: [barNew440, projNew440] // deliberately unsorted input order
        )
        if case .picked(let picked, let nc, let ic, let wc, let snap) = r4Tab.result {
            precondition(picked == barNew440 && nc == 0 && ic == 1 && wc == 1)
            precondition(snap.windowCount == nil && snap.windowValidCount == nil)
            precondition(snap.windowW == .unknown && snap.windowH == .unknown)
            precondition(snap.webW == .pt(440) && snap.webH == .pt(956))
            precondition(snap.inboxFrame == .rect(x: 11, y: 94, w: 70, h: 56), "\(snap.inboxFrame)")
            precondition(snap.workbenchFrame == .rect(x: 31, y: 94, w: 70, h: 56), "\(snap.workbenchFrame)")
            precondition(snap.new1Frame == .rect(x: 50, y: 64, w: 64, h: 32), "\(snap.new1Frame)")
            precondition(snap.new2Frame == .rect(x: 50, y: 94, w: 48, h: 48), "\(snap.new2Frame)")
            precondition(snap.newTotal == 2)
        } else {
            preconditionFailure("Expected .picked for WebView-first 4-tab layout, got \(r4Tab.result)")
        }
        precondition(r4Tab.windowsLoaded == 0, "Valid WebView must never query app.windows!")
        precondition(r4Tab.hittableCheckedIds == [1, 0])

        // 10b. No hard `40...56pt` size gate: a unique row-aligned button with width/height outside
        //      40...56pt (e.g. 36x36 or 62x62) MUST STILL be picked; 3-tab mid-Y without
        //      Capabilities also works!
        let smallValidRowNew = StubButton(id: 1001, rect: P.GeometryRect(minX: 202, minY: 880, width: 36, height: 36), hittable: true)
        let rNoSizeGate = runRowSelector(
            webFrame: phone440,
            windows: [],
            inbox: [inbox440],
            workbench: [wb440],
            capabilities: [StubAnchor(cap440)],
            newButtons: [projNew440, smallValidRowNew]
        )
        if case .picked(let picked, _, _, _, let snap) = rNoSizeGate.result {
            precondition(picked == smallValidRowNew && snap.newTotal == 2)
        } else { preconditionFailure("Row-aligned button outside 40...56pt must NOT be rejected, got \(rNoSizeGate.result)") }

        let midRowInbox = P.GeometryRect(minX: 20, minY: 492, width: 70, height: 56) // midX=55, midY=520 (54%)
        let midRowWb = P.GeometryRect(minX: 130, minY: 492, width: 70, height: 56) // midX=165, midY=520 (54%)
        let midRowNew = StubButton(id: 2, rect: P.GeometryRect(minX: 251, minY: 496, width: 48, height: 48), hittable: true) // midX=275 (62.5%), midY=520 (54%)
        let r3TabMidY = runRowSelector(
            webFrame: phone440,
            windows: [],
            inbox: [midRowInbox],
            workbench: [midRowWb],
            capabilities: [],
            newButtons: [midRowNew]
        )
        if case .picked(let picked, _, _, _, let snap) = r3TabMidY.result {
            precondition(picked == midRowNew)
            precondition(snap.new1Frame == .rect(x: 63, y: 54, w: 48, h: 48), "\(snap.new1Frame)")
            precondition(snap.new2Frame == .unknown && snap.newTotal == 1)
        } else {
            preconditionFailure("Expected .picked for 3-tab mid-Y layout, got \(r3TabMidY.result)")
        }

        // 10c. Unique-valid-window fallback when `webFrame == nil`: enumerates ALL windows (including
        //      an invalid zero-size window alongside the unique valid offset iPad window), records
        //      `windowCount == 2`, `windowValidCount == 1`, `webW/H == .unknown`, `windowW/H == 440/900`,
        //      and normalizes all frames against the fallback window (no scroll offset added!).
        let ipadSplit = P.GeometryRect(minX: 320, minY: 64, width: 440, height: 900)
        let zeroWindow = P.GeometryRect(minX: 0, minY: 0, width: 0, height: 0)
        let ipadInbox = P.GeometryRect(minX: 320 + 12, minY: 64 + 780, width: 70, height: 56) // relMidX=47 (11%), relMidY=808 (90%)
        let ipadWb = P.GeometryRect(minX: 320 + 100, minY: 64 + 780, width: 70, height: 56) // relMidX=135 (31%), relMidY=808 (90%)
        let ipadCap = P.GeometryRect(minX: 320 + 270, minY: 64 + 780, width: 70, height: 56)
        let ipadNew = StubButton(id: 3, rect: P.GeometryRect(minX: 320 + 196, minY: 64 + 784, width: 48, height: 48), hittable: true) // relMidX=220 (50%), relMidY=808 (90%)
        let rWinFallback = runRowSelector(
            webFrame: nil,
            windows: [zeroWindow, ipadSplit],
            inbox: [ipadInbox],
            workbench: [ipadWb],
            capabilities: [StubAnchor(ipadCap)],
            newButtons: [ipadNew]
        )
        if case .picked(let picked, _, _, _, let snap) = rWinFallback.result {
            precondition(picked == ipadNew)
            precondition(snap.windowCount == 2 && snap.windowValidCount == 1)
            precondition(snap.windowW == .pt(440) && snap.windowH == .pt(900))
            precondition(snap.webW == .unknown && snap.webH == .unknown)
            precondition(snap.inboxFrame == .rect(x: 11, y: 90, w: 70, h: 56), "\(snap.inboxFrame)")
            precondition(snap.workbenchFrame == .rect(x: 31, y: 90, w: 70, h: 56), "\(snap.workbenchFrame)")
            precondition(snap.new1Frame == .rect(x: 50, y: 90, w: 48, h: 48), "\(snap.new1Frame)")
            precondition(snap.newTotal == 1)
        } else {
            preconditionFailure("Expected .picked on unique-window fallback, got \(rWinFallback.result)")
        }
        precondition(rWinFallback.windowsLoaded == 1)

        // 10d. Missing / ambiguous / misordered / off-row / non-hittable / bad-frame anchors MUST
        //      fail closed as `.anchorMissing` while preserving same-poll `newTotal` & frames.
        let rNoInbox = runRowSelector(webFrame: phone440, windows: [], inbox: [], workbench: [wb440], newButtons: [barNew440])
        if case .anchorMissing(_, let ic, let wc, let snap) = rNoInbox.result {
            precondition(ic == 0 && wc == 1 && snap.inboxFrame == .unknown && snap.workbenchFrame != .unknown && snap.new1Frame != .unknown && snap.newTotal == 1)
        } else { preconditionFailure("Expected .anchorMissing for missing Inbox") }

        let rSwapped = runRowSelector(webFrame: phone440, windows: [], inbox: [wb440], workbench: [inbox440], newButtons: [barNew440])
        if case .anchorMissing = rSwapped.result {} else { preconditionFailure("Expected .anchorMissing for swapped Inbox/Workbench") }

        let offRowWb = P.GeometryRect(minX: 100, minY: 866 - 56, width: 70, height: 56) // |midY diff| == 56 == inbox.height
        let rOffRowWb = runRowSelector(webFrame: phone440, windows: [], inbox: [inbox440], workbench: [offRowWb], newButtons: [barNew440])
        if case .anchorMissing = rOffRowWb.result {} else { preconditionFailure("Expected .anchorMissing for off-row Workbench") }

        let badCapOrder = P.GeometryRect(minX: 80, minY: 866, width: 70, height: 56)
        let rBadCapOrder = runRowSelector(webFrame: phone440, windows: [], inbox: [inbox440], workbench: [wb440], capabilities: [StubAnchor(badCapOrder)], newButtons: [barNew440])
        if case .anchorMissing = rBadCapOrder.result {} else { preconditionFailure("Expected .anchorMissing for misordered Capabilities") }

        let rightOfCapNew = StubButton(id: 10, rect: P.GeometryRect(minX: 360, minY: 874, width: 48, height: 48), hittable: true)
        let rNonHitCap = runRowSelector(
            webFrame: phone440, windows: [], inbox: [inbox440], workbench: [wb440],
            capabilities: [StubAnchor(cap440, hittable: false)],
            newButtons: [rightOfCapNew]
        )
        if case .anchorMissing(_, _, _, let snap) = rNonHitCap.result {
            precondition(snap.newTotal == 1)
        } else { preconditionFailure("Non-hittable Capabilities must fail closed as .anchorMissing, got \(rNonHitCap.result)") }

        let rBadCapFrame = runRowSelector(
            webFrame: phone440, windows: [], inbox: [inbox440], workbench: [wb440],
            capabilities: [StubAnchor(nil, hittable: true)],
            newButtons: [rightOfCapNew]
        )
        if case .anchorMissing = rBadCapFrame.result {} else { preconditionFailure("Bad-frame Capabilities must fail closed as .anchorMissing") }

        let rTwoCaps = runRowSelector(
            webFrame: phone440, windows: [], inbox: [inbox440], workbench: [wb440],
            capabilities: [StubAnchor(cap440, hittable: true), StubAnchor(cap440, hittable: false)],
            newButtons: [barNew440]
        )
        if case .anchorMissing = rTwoCaps.result {} else { preconditionFailure("Expected .anchorMissing for ambiguous Capabilities") }

        // 10e. Row-geometry candidate rejections: Project New (above row), New right of
        //      Capabilities, New left of Workbench, invalid-frame New -> `.noGeometryMatch`, while
        //      `newTotal` counts ALL WebView-wide hittable legacy `New` buttons!
        let leftOfWbNew = StubButton(id: 11, rect: P.GeometryRect(minX: 80, minY: 874, width: 48, height: 48), hittable: true)
        let offRowNonHit = StubButton(id: 12, rect: P.GeometryRect(minX: 196, minY: 700, width: 48, height: 48), hittable: false)
        let badFrameHitNew = StubButton(id: 13, rect: nil, hittable: true)
        let rNoMatch = runRowSelector(
            webFrame: phone440,
            windows: [],
            inbox: [inbox440],
            workbench: [wb440],
            capabilities: [StubAnchor(cap440)],
            newButtons: [projNew440, rightOfCapNew, leftOfWbNew, offRowNonHit, badFrameHitNew]
        )
        if case .noGeometryMatch(_, let ic, let wc, let snap) = rNoMatch.result {
            precondition(ic == 1 && wc == 1 && snap.newTotal == 4)
        } else { preconditionFailure("Expected .noGeometryMatch, got \(rNoMatch.result)") }
        precondition(rNoMatch.hittableCheckedIds == [0, 10, 11, 12, 13])

        // 10f. Multiple qualifying hittable New buttons -> `.ambiguous(2)` (never collapsed by
        //      secondary heuristics!); qualifying non-hittable -> `.notHittable(1)`.
        let barNew2 = StubButton(id: 20, rect: P.GeometryRect(minX: 202, minY: 876, width: 44, height: 44), hittable: true)
        let rAmbig = runRowSelector(
            webFrame: phone440, windows: [], inbox: [inbox440], workbench: [wb440], capabilities: [StubAnchor(cap440)],
            newButtons: [barNew440, barNew2]
        )
        if case .ambiguous(let hc, _, _, _, let snap) = rAmbig.result {
            precondition(hc == 2 && snap.newTotal == 2)
        } else { preconditionFailure("Expected .ambiguous(2), got \(rAmbig.result)") }

        let nonHitNew = StubButton(id: 21, rect: P.GeometryRect(minX: 196, minY: 874, width: 48, height: 48), hittable: false)
        let rNotHit = runRowSelector(
            webFrame: phone440, windows: [], inbox: [inbox440], workbench: [wb440], capabilities: [StubAnchor(cap440)],
            newButtons: [projNew440, nonHitNew]
        )
        if case .notHittable(let pc, _, _, _, let snap) = rNotHit.result {
            precondition(pc == 1 && snap.newTotal == 1)
        } else { preconditionFailure("Expected .notHittable(1), got \(rNotHit.result)") }

        // 10g. Both WebView frame AND unique window invalid -> `.invalidWindow` preserving ALL
        //      already-read counts (`nav`, `inbox`, `workbench`, `newTotal`), reporting exact
        //      `windowCount` / `windowValidCount` (both 0 valid and >1 valid without short-circuit),
        //      and keeping all 4 frames `.unknown` (never fabricating normalized frames!).
        let rBothInvalidZero = runRowSelector(
            navCount: 1,
            webFrame: nil,
            windows: [zeroWindow],
            inbox: [inbox440],
            workbench: [wb440],
            newButtons: [projNew440, barNew440]
        )
        if case .invalidWindow(let nc, let ic, let wc, let snap) = rBothInvalidZero.result {
            precondition(nc == 1 && ic == 1 && wc == 1 && snap.newTotal == 2)
            precondition(snap.windowCount == 1 && snap.windowValidCount == 0)
            precondition(snap.windowW == .unknown && snap.windowH == .unknown && snap.webW == .unknown && snap.webH == .unknown)
            precondition(snap.inboxFrame == .unknown && snap.workbenchFrame == .unknown && snap.new1Frame == .unknown && snap.new2Frame == .unknown)
        } else { preconditionFailure("Expected .invalidWindow for nil web + 0 valid windows, got \(rBothInvalidZero.result)") }

        let rBothInvalidMulti = runRowSelector(
            navCount: 0,
            webFrame: zeroWindow,
            windows: [phone440, zeroWindow, ipadSplit],
            inbox: [inbox440],
            workbench: [wb440],
            newButtons: [barNew440]
        )
        if case .invalidWindow(let nc, let ic, let wc, let snap) = rBothInvalidMulti.result {
            precondition(nc == 0 && ic == 1 && wc == 1 && snap.newTotal == 1)
            precondition(snap.windowCount == 3 && snap.windowValidCount == 2)
            precondition(snap.inboxFrame == .unknown && snap.new1Frame == .unknown)
        } else { preconditionFailure("Expected .invalidWindow for invalid web + 2 valid windows, got \(rBothInvalidMulti.result)") }

        // 10h. Mid-round `shouldContinue` aborts discard the round immediately without further queries.
        do {
            var keepGoing = true
            var buttonsCalled = 0
            let rAbort: P.RowGeometrySelectionResult<StubButton> = P.selectRowGeometryCenterNew(
                shouldContinue: { keepGoing },
                loadNavContainerCount: { keepGoing = false; return 0 },
                loadWebFrame: { phone440 },
                loadWindows: { [phone440] },
                windowFrame: { $0 },
                loadInboxAnchors: { [StubAnchor(inbox440)] },
                loadWorkbenchAnchors: { [StubAnchor(wb440)] },
                loadCapabilitiesAnchors: { [] },
                isCapabilitiesHittable: { $0.hittable },
                anchorFrame: { $0.rect },
                loadNewButtons: { buttonsCalled += 1; return [barNew440] },
                buttonFrame: { $0.rect },
                isButtonHittable: { $0.hittable }
            )
            precondition(rAbort == .aborted && buttonsCalled == 0)
        }
        do {
            var keepGoing = true
            var hittableCalls = 0
            let rAbortMidButtons: P.RowGeometrySelectionResult<StubButton> = P.selectRowGeometryCenterNew(
                shouldContinue: { keepGoing },
                loadNavContainerCount: { 0 },
                loadWebFrame: { phone440 },
                loadWindows: { [] },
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
        //      matching `newSessionCenterDedicatedLabel` (`"New chat"` / `"新建会话"`). Only
        //      `.absent` may proceed to legacy `row_geometry`; non-hittable or duplicate modern
        //      dedicated buttons fail closed as `.notHittable` / `.ambiguous`!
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
        // Sheet staticText alone ("新建会话") and legacy "New"/"新建" buttons yield `.absent` (never direct!).
        let rHeadingOnly = runDedicatedDirect([zhSheetHeading])
        precondition(rHeadingOnly.result == .absent && rHeadingOnly.hittableChecks.isEmpty)
        let rLegacyEn = runDedicatedDirect([StubWebElement(id: 107, role: .button, label: "New", hittable: true)])
        precondition(rLegacyEn.result == .absent && rLegacyEn.hittableChecks.isEmpty)
        let rLegacyZh = runDedicatedDirect([StubWebElement(id: 108, role: .button, label: "新建", hittable: true)])
        precondition(rLegacyZh.result == .absent && rLegacyZh.hittableChecks.isEmpty)
        // Unique dedicated button that is NOT hittable fails closed as `.notHittable` (no legacy fallback!).
        let rUnreadyEn = runDedicatedDirect([StubWebElement(id: 109, role: .button, label: "New chat", hittable: false)])
        precondition(rUnreadyEn.result == .notHittable && rUnreadyEn.hittableChecks == [109])
        let rUnreadyZh = runDedicatedDirect([StubWebElement(id: 110, role: .button, label: "新建会话", hittable: false)])
        precondition(rUnreadyZh.result == .notHittable && rUnreadyZh.hittableChecks == [110])
        // Multiple matching buttons (even when the second is NOT hittable!) fail closed as
        // `.ambiguous` without calling `isButtonHittable` on either.
        let rDupBothHit = runDedicatedDirect([enChatBtn, StubWebElement(id: 111, role: .button, label: "New chat", hittable: true)])
        precondition(rDupBothHit.result == .ambiguous(matchCount: 2) && rDupBothHit.hittableChecks.isEmpty)
        let rDupSecondNonHit = runDedicatedDirect([zhChatBtn, StubWebElement(id: 112, role: .button, label: "新建会话", hittable: false)])
        precondition(rDupSecondNonHit.result == .ambiguous(matchCount: 2) && rDupSecondNonHit.hittableChecks.isEmpty)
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

        // 10j. Bounded third-path `coordinate` normalized Y calculation (`58pt` above WebView bottom
        //      from `MobileChrome.tsx` + `index.css` + `RootView.swift`) and safety guard matrix.
        let dy956 = P.mobileTabBarCenterNormalizedY(webHeight: 956)!
        precondition(abs(dy956 * 956.0 - 898.0) < 0.001 && dy956 > 0.914 && dy956 < 0.965, "dy956=\(dy956)")
        let dy852 = P.mobileTabBarCenterNormalizedY(webHeight: 852)!
        precondition(abs(dy852 * 852.0 - 794.0) < 0.001, "dy852=\(dy852)")
        let dy667 = P.mobileTabBarCenterNormalizedY(webHeight: 667)!
        precondition(dy667 * 667.0 >= 607.0 && dy667 * 667.0 <= 655.0, "dy667=\(dy667)")
        precondition(P.mobileTabBarCenterNormalizedY(webHeight: 119.9) == nil)
        precondition(P.mobileTabBarCenterNormalizedY(webHeight: 0) == nil)
        precondition(P.mobileTabBarCenterNormalizedY(webHeight: .nan) == nil)
        precondition(P.mobileTabBarCenterNormalizedY(webHeight: .infinity) == nil)

        func runCoordGuard(
            prior: Bool = true,
            shouldContinue: () -> Bool = { true },
            webReady: Bool = true,
            webFrame: P.GeometryRect? = phone440,
            blocked: Bool = false,
            sheetPresent: Bool = false,
            mainBot: Bool = false,
            workbench: Bool = true
        ) -> P.CoordinateTapGuardDecision {
            P.evaluateCoordinateTapGuard(
                priorLandingIsWorkbench: prior,
                shouldContinue: shouldContinue,
                isWebReady: { webReady },
                loadWebFrame: { webFrame },
                isBlockedOrAuthScreen: { blocked },
                hasExistingSheetOrDialog: { sheetPresent },
                hasMainBotCenterButton: { mainBot },
                hasWorkbenchEvidence: { workbench }
            )
        }
        precondition(runCoordGuard() == .tap(normalizedY: dy956))
        precondition(runCoordGuard(prior: false) == .doNotTap)
        precondition(runCoordGuard(webFrame: nil) == .webFrameInvalid)
        precondition(runCoordGuard(webFrame: P.GeometryRect(minX: 0, minY: 0, width: 440, height: 100)) == .webFrameInvalid)
        precondition(runCoordGuard(webReady: false) == .doNotTap)
        precondition(runCoordGuard(blocked: true) == .doNotTap)
        precondition(runCoordGuard(sheetPresent: true) == .doNotTap)
        precondition(runCoordGuard(mainBot: true) == .doNotTap)
        precondition(runCoordGuard(workbench: false) == .doNotTap)
        precondition(runCoordGuard(shouldContinue: { false }) == .aborted)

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
            windowCount: 1, windowValidCount: 1,
            windowW: .pt(440), windowH: .pt(956), webW: .unknown, webH: .unknown,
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
            " detail=new_conversation_unavailable entry=plus_sheet nav_containers=9 inbox_items=1 workbench_links=1 new_in_bar=1 new_total=9 lookup_path=row_geometry center_tapped=true sheet_title_seen=true sheet_error_seen=false no_project_seen=false last_unmet=send_elsewhere plus_tap_returned=true sheet_ready=false back_tapped_first=false landing_by=composer window_count=1 window_valid_count=1 window_w=440 window_h=956 web_w=unknown web_h=unknown inbox_frame=11,94,70,56 workbench_frame=31,94,70,56 new1_frame=50,64,64,32 new2_frame=50,94,48,48 issues_before=1"
        ), failedLine)
        let coordNotOpenedDiag = RehearsalOpenConversationDiagnostic(
            navContainers: nil, inboxItems: nil, workbenchLinks: nil, newInBar: nil, newTotal: nil,
            lookupPath: .coordinate, centerTapped: true, sheetTitleSeen: false, sheetErrorSeen: false,
            noProjectSeen: false, lastUnmet: .sheetNotOpened, plusTapReturned: .true,
            sheetReady: .false, backTappedFirst: false, landingBy: .tabbar
        )
        let coordNotOpenedLine = RehearsalRecordFormatter.formatRecord(
            step: .openConversation, result: .failed, ms: 500,
            detail: .newConversationUnavailable, openConversationDiagnostic: coordNotOpenedDiag, issuesBefore: nil
        )
        precondition(coordNotOpenedLine.hasSuffix(
            " detail=new_conversation_unavailable entry=plus_sheet nav_containers=unknown inbox_items=unknown workbench_links=unknown new_in_bar=unknown new_total=unknown lookup_path=coordinate center_tapped=true sheet_title_seen=false sheet_error_seen=false no_project_seen=false last_unmet=sheet_not_opened plus_tap_returned=true sheet_ready=false back_tapped_first=false landing_by=tabbar window_count=unknown window_valid_count=unknown window_w=unknown window_h=unknown web_w=unknown web_h=unknown inbox_frame=unknown workbench_frame=unknown new1_frame=unknown new2_frame=unknown"
        ), coordNotOpenedLine)
        let homePassLine = RehearsalRecordFormatter.formatRecord(
            step: .openConversation, result: .passed, ms: 120,
            detail: .ok, openConversationEntry: .homeComposer, openConversationDiagnostic: sampleDiag, issuesBefore: 1
        )
        precondition(homePassLine == "[rehearsal] step=open_conversation result=passed ms=120 detail=ok entry=home_composer issues_before=1", homePassLine)
        let plusPassLine = RehearsalRecordFormatter.formatRecord(
            step: .openConversation, result: .passed, ms: 900,
            detail: .ok, openConversationEntry: .plusSheet, openConversationDiagnostic: sampleDiag, issuesBefore: nil
        )
        precondition(plusPassLine == "[rehearsal] step=open_conversation result=passed ms=900 detail=ok entry=plus_sheet", plusPassLine)
        let homeFailDiag = RehearsalOpenConversationDiagnostic(
            entry: .homeComposer,
            navContainers: nil, inboxItems: nil, workbenchLinks: nil, newInBar: nil, newTotal: nil,
            lookupPath: .none, centerTapped: false, sheetTitleSeen: false, sheetErrorSeen: false,
            noProjectSeen: false, lastUnmet: .composerNotReady, plusTapReturned: .unknown,
            sheetReady: .unknown, backTappedFirst: false, landingBy: .composer
        )
        let homeFailLine = RehearsalRecordFormatter.formatRecord(
            step: .openConversation, result: .failed, ms: 15_000,
            detail: .newConversationUnavailable, openConversationDiagnostic: homeFailDiag, issuesBefore: nil
        )
        precondition(homeFailLine.hasSuffix(
            " detail=new_conversation_unavailable entry=home_composer nav_containers=unknown inbox_items=unknown workbench_links=unknown new_in_bar=unknown new_total=unknown lookup_path=none center_tapped=false sheet_title_seen=false sheet_error_seen=false no_project_seen=false last_unmet=composer_not_ready plus_tap_returned=unknown sheet_ready=unknown back_tapped_first=false landing_by=composer window_count=unknown window_valid_count=unknown window_w=unknown window_h=unknown web_w=unknown web_h=unknown inbox_frame=unknown workbench_frame=unknown new1_frame=unknown new2_frame=unknown"
        ), homeFailLine)
        for (res, det) in [(RehearsalResult.failed, RehearsalDetail.testIssue), (.skipped, .afterFailure)] {
            let line = RehearsalRecordFormatter.formatRecord(
                step: .openConversation, result: res, ms: 10,
                detail: det, openConversationEntry: .homeComposer, openConversationDiagnostic: sampleDiag, issuesBefore: 1
            )
            precondition(!line.contains("entry=") && !line.contains("nav_containers=") && !line.contains("window_w="), line)
        }

        // 12. Closed issue diagnostics: `issue_raw_value` (`0...9999` / `none`), run-wide
        //     `RehearsalRunFirstIssueLatch` first-only semantics, `classifyPostTapNav` positive-only
        //     tri-state + short-circuiting, and exact formatter wire slots (without `issue_text`).
        precondition(P.normalizeIssueRawValue(0) == .value(0) && P.normalizeIssueRawValue(0).rawValue == "0")
        precondition(P.normalizeIssueRawValue(15) == .value(15) && P.normalizeIssueRawType(15).rawValue == "15")
        precondition(P.normalizeIssueRawValue(16) == .value(16) && P.normalizeIssueRawType(16).rawValue == "other")
        precondition(P.normalizeIssueRawValue(9_999) == .value(9_999) && P.normalizeIssueRawValue(9_999).rawValue == "9999")
        precondition(P.normalizeIssueRawValue(-1) == .absent && P.normalizeIssueRawValue(-1).rawValue == "none")
        precondition(P.normalizeIssueRawValue(10_000) == .absent && P.normalizeIssueRawValue(10_000).rawValue == "none")
        precondition(P.normalizeIssueRawValue(nil) == .absent && P.normalizeIssueRawValue(nil).rawValue == "none")
        precondition(RehearsalIssueRawValue.value(-5).rawValue == "none")
        precondition(RehearsalIssueRawValue.value(10_000).rawValue == "none")

        // `issue_severity` (`0...9` / `unknown`) & `issue_is_failure` (`true`/`false`/`unknown`).
        precondition(P.normalizeIssueSeverity(0) == .level(0) && P.normalizeIssueSeverity(0).rawValue == "0")
        precondition(P.normalizeIssueSeverity(1) == .level(1) && P.normalizeIssueSeverity(1).rawValue == "1")
        precondition(P.normalizeIssueSeverity(9) == .level(9) && P.normalizeIssueSeverity(9).rawValue == "9")
        precondition(P.normalizeIssueSeverity(-1) == .unknown && P.normalizeIssueSeverity(-1).rawValue == "unknown")
        precondition(P.normalizeIssueSeverity(10) == .unknown && P.normalizeIssueSeverity(10).rawValue == "unknown")
        precondition(P.normalizeIssueSeverity(nil) == .unknown && P.normalizeIssueSeverity(nil).rawValue == "unknown")
        precondition(RehearsalIssueSeverity.level(-1).rawValue == "unknown")
        precondition(RehearsalIssueSeverity.level(10).rawValue == "unknown")
        precondition(P.normalizeIssueIsFailure(true) == .true && P.normalizeIssueIsFailure(true).rawValue == "true")
        precondition(P.normalizeIssueIsFailure(false) == .false && P.normalizeIssueIsFailure(false).rawValue == "false")
        precondition(P.normalizeIssueIsFailure(nil) == .unknown && P.normalizeIssueIsFailure(nil).rawValue == "unknown")

        var latch = RehearsalRunFirstIssueLatch()
        precondition(latch.first == nil)
        let firstRec = RehearsalRunFirstIssueRecord(
            step: .signinPassword,
            phase: .stepBody,
            type: .system,
            issueClass: .snapshotTimeout,
            rawType: .code(2),
            rawValue: .value(2),
            severity: .level(9),
            isFailure: .false
        )
        let secondRec = RehearsalRunFirstIssueRecord(
            step: .openInstance,
            phase: .landingProbe,
            type: .unknownType,
            issueClass: .unrecognized,
            rawType: .other,
            rawValue: .value(16)
        )
        precondition(firstRec.severity == .level(9) && firstRec.isFailure == .false)
        precondition(secondRec.severity == .unknown && secondRec.isFailure == .unknown)
        latch.recordIfFirst(firstRec)
        latch.recordIfFirst(secondRec)
        precondition(latch.first == firstRec, "Run-wide first issue latch must never be overwritten")
        latch.reset()
        precondition(latch.first == nil)
        latch.recordIfFirst(secondRec)
        precondition(latch.first == secondRec)

        // Absent WebView: native open/recovery/loading marker alone proves `.leftList` without
        // querying web markers/list; absent WebView with no native marker yields `.unknown`.
        var absentWebMarkersQueried = false
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { true },
            webExists: { false },
            hasWebLeftListMarker: { absentWebMarkersQueried = true; return false },
            isWelcomeScreen: { absentWebMarkersQueried = true; return false },
            isInstanceListScreen: { absentWebMarkersQueried = true; return true }
        ) == .leftList && !absentWebMarkersQueried)
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { false },
            webExists: { false },
            hasWebLeftListMarker: { true },
            isWelcomeScreen: { false },
            isInstanceListScreen: { true }
        ) == .unknown)

        // Present WebView with unambiguous left-list markers (native or web) and NO list/welcome
        // evidence -> `.leftList`.
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { true },
            webExists: { true },
            hasWebLeftListMarker: { false },
            isWelcomeScreen: { false },
            isInstanceListScreen: { false }
        ) == .leftList)
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { false },
            webExists: { true },
            hasWebLeftListMarker: { true },
            isWelcomeScreen: { false },
            isInstanceListScreen: { false }
        ) == .leftList)

        // Conflicting transitional snapshots (both left-list AND still-list/welcome signals)
        // MUST fail closed to `.unknown` instead of short-circuiting to `.leftList`.
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { true },
            webExists: { true },
            hasWebLeftListMarker: { false },
            isWelcomeScreen: { false },
            isInstanceListScreen: { true }
        ) == .unknown)
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { true },
            webExists: { true },
            hasWebLeftListMarker: { false },
            isWelcomeScreen: { true },
            isInstanceListScreen: { false }
        ) == .unknown)
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { false },
            webExists: { true },
            hasWebLeftListMarker: { true },
            isWelcomeScreen: { false },
            isInstanceListScreen: { true }
        ) == .unknown)
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { false },
            webExists: { true },
            hasWebLeftListMarker: { true },
            isWelcomeScreen: { true },
            isInstanceListScreen: { false }
        ) == .unknown)

        // Welcome screen, pure still-list, and unreadable/empty WebView.
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { false },
            webExists: { true },
            hasWebLeftListMarker: { false },
            isWelcomeScreen: { true },
            isInstanceListScreen: { true }
        ) == .unknown)
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { false },
            webExists: { true },
            hasWebLeftListMarker: { false },
            isWelcomeScreen: { false },
            isInstanceListScreen: { true }
        ) == .stillList)
        precondition(P.classifyPostTapNav(
            shouldContinue: { true },
            hasNativeOpenOrRecoveryMarker: { false },
            webExists: { true },
            hasWebLeftListMarker: { false },
            isWelcomeScreen: { false },
            isInstanceListScreen: { false }
        ) == .unknown)
        do {
            var active = true
            var listQueried = false
            let abortedNav = P.classifyPostTapNav(
                shouldContinue: { active },
                hasNativeOpenOrRecoveryMarker: { active = false; return true },
                webExists: { listQueried = true; return true },
                hasWebLeftListMarker: { false },
                isWelcomeScreen: { false },
                isInstanceListScreen: { listQueried = true; return true }
            )
            precondition(abortedNav == .unknown && !listQueried)
        }

        let openStrictObs = RehearsalOpenInstanceObservation(
            issuePhase: .tap,
            issueType: .unknownType,
            issueClass: .unrecognized,
            issueLine: .line(2033),
            issueInTestFile: .true,
            issueRawType: .other,
            issueRawValue: .value(16),
            issueSeverity: .level(9),
            issueIsFailure: .false,
            issueCallsite: .rowTap,
            issueFirstStep: .openInstance,
            issueFirstPhase: .tap,
            axIssues: 0,
            consentTapped: false,
            consentOutcome: .notShown,
            rowTapReturned: true,
            postTapNav: .stillList,
            landingReads: nil,
            landing: .welcomeOrList,
            accountSignedIn: .true,
            observation: .valid,
            fingerprint: nil
        )
        let openStrictLine = RehearsalRecordFormatter.formatRecord(
            step: .openInstance, result: .failed, ms: 42, detail: .testIssue, observation: openStrictObs
        )
        precondition(openStrictLine.contains(
            " issue_raw_type=other issue_raw_value=16 issue_severity=9 issue_is_failure=false issue_callsite=row_tap issue_first_step=open_instance issue_first_phase=tap ax_issues=0 consent_tapped=false consent_outcome=not_shown row_tap_returned=true post_tap_nav=still_list landing=welcome_or_list"
        ), openStrictLine)
        precondition(!openStrictLine.contains("issue_text"), openStrictLine)

        let promotedObs = RehearsalOpenInstanceObservation(
            issuePhase: .none, issueType: .none, issueClass: nil, axIssues: 1,
            consentTapped: false, consentOutcome: .notShown, rowTapReturned: true, postTapNav: .stillList,
            landingReads: nil, landing: .welcomeOrList, accountSignedIn: .true, observation: .valid, fingerprint: nil
        ).promotedForLateTestIssue(
            issueType: .unknownType, issueClass: .unrecognized, issueLine: .absent,
            issueInTestFile: .unknown, issueRawType: .other, issueRawValue: .value(9_999),
            issueCallsite: .other, issueFirstStep: .openInstance, issueFirstPhase: .stepFinalize
        )
        precondition(promotedObs.rowTapReturned == true && promotedObs.postTapNav == .stillList)
        precondition(promotedObs.issueRawValue == .value(9_999))
        precondition(promotedObs.issueSeverity == .unknown && promotedObs.issueIsFailure == .unknown)
        precondition(promotedObs.issueFirstStep == .openInstance && promotedObs.issueFirstPhase == .stepFinalize)
        let promotedLine = RehearsalRecordFormatter.formatRecord(
            step: .openInstance, result: .failed, ms: 42, detail: .testIssue, observation: promotedObs
        )
        precondition(promotedLine.contains(" issue_raw_value=9999 issue_severity=unknown issue_is_failure=unknown issue_callsite=other "), promotedLine)

        let agentStrictDiag = RehearsalStepIssueDiagnostic(
            issueType: .unknownType, issueClass: .unrecognized, issueRawType: .other,
            issueRawValue: .value(16), issueSeverity: .level(9), issueIsFailure: .false,
            firstStep: .openInstance, firstPhase: .landingProbe
        )
        let agentStrictLine = RehearsalRecordFormatter.formatRecord(
            step: .agentReply, result: .failed, ms: 10, detail: .testIssue,
            stepIssue: agentStrictDiag, agentBubble: .unknown, issuesBefore: 1
        )
        precondition(agentStrictLine == "[rehearsal] step=agent_reply result=failed ms=10 detail=test_issue issue_type=unknown_type issue_class=unrecognized issue_raw_type=other issue_raw_value=16 issue_severity=9 issue_is_failure=false issue_first_step=open_instance issue_first_phase=landing_probe agent_bubble=unknown issues_before=1", agentStrictLine)
        let defaultStepDiag = RehearsalStepIssueDiagnostic(
            issueType: .system, issueClass: .snapshotTimeout, issueRawType: .code(2),
            issueRawValue: .value(2), firstStep: .listInstance, firstPhase: .stepBody
        )
        let defaultStepLine = RehearsalRecordFormatter.formatRecord(
            step: .listInstance, result: .failed, ms: 10, detail: .testIssue, stepIssue: defaultStepDiag
        )
        precondition(defaultStepLine.contains(" issue_raw_value=2 issue_severity=unknown issue_is_failure=unknown issue_first_step=list_instance "), defaultStepLine)

        // 13. `send_message` `failed/no_bubble` closed diagnostics: gate priority (`create_failed >
        //     sheet_open > chat_back > composer_cleared > marker > ready`), prior-`unknown`
        //     fail-closed blocking, unlocated composer -> `unknown`, boundary recovery (`ready` ->
        //     `first_unmet=unknown`), `RehearsalSendTraceScheduler` clock-jump protection, count
        //     saturation at 9, wire format ordering, and presence guard.
        precondition(RehearsalRecordFormatter.clampSendMarkerCount(-2) == 0)
        precondition(RehearsalRecordFormatter.clampSendMarkerCount(0) == 0)
        precondition(RehearsalRecordFormatter.clampSendMarkerCount(9) == 9)
        precondition(RehearsalRecordFormatter.clampSendMarkerCount(25) == 9)

        // Positive `create_failed == .true` always wins even when all other fields are `.unknown`.
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .true, sheetVisible: .unknown, chatBack: .unknown, composerEmpty: .unknown, markerCount: nil
        ) == .createFailed)
        precondition(RehearsalSendMessageDiagnostic.classifyFirstUnmet(
            createFailed: .true, sheetVisible: .unknown, chatBack: .unknown, composerEmpty: .unknown, markerCount: nil
        ) == .createFailed)

        // Prior `.unknown` blocks blaming any later gate.
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .unknown, sheetVisible: .true, chatBack: .false, composerEmpty: .false, markerCount: 0
        ) == .unknown)
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .false, sheetVisible: .unknown, chatBack: .false, composerEmpty: .false, markerCount: 0
        ) == .unknown)
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .false, sheetVisible: .false, chatBack: .unknown, composerEmpty: .false, markerCount: 0
        ) == .unknown)
        // Unlocated composer (`.unknown`) must never become `composer_cleared` or skip to `marker`.
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .false, sheetVisible: .false, chatBack: .true, composerEmpty: .unknown, markerCount: 0
        ) == .unknown)
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .false, sheetVisible: .false, chatBack: .true, composerEmpty: .true, markerCount: nil
        ) == .unknown)

        // Strict priority order when earlier gates are proven satisfied.
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .false, sheetVisible: .true, chatBack: .false, composerEmpty: .false, markerCount: 0
        ) == .sheetOpen)
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .false, sheetVisible: .false, chatBack: .false, composerEmpty: .false, markerCount: 0
        ) == .chatBack)
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .false, sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0
        ) == .composerCleared)
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .false, sheetVisible: .false, chatBack: .true, composerEmpty: .true, markerCount: 0
        ) == .marker)
        // Boundary recovery: trace says `.ready`, failed snapshot `first_unmet` is `.unknown`.
        precondition(RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: .false, sheetVisible: .false, chatBack: .true, composerEmpty: .true, markerCount: 1
        ) == .ready)
        precondition(RehearsalSendMessageDiagnostic.classifyFirstUnmet(
            createFailed: .false, sheetVisible: .false, chatBack: .true, composerEmpty: .true, markerCount: 1
        ) == .unknown)

        // `RehearsalSendTraceScheduler`: strict-poll in-wait checkpoints (`[5, 7]`, `[15, 17]`)
        // require BOTH start and completion inside the bounded window; slow polls exceeding their
        // window leave that slot `.unknown` without mislabeling later polls; missed windows stay
        // `.unknown`; pending polls never record `.ready`; terminal `+30` window is `[30, 32]`.
        do {
            var sched = RehearsalSendTraceScheduler()
            precondition(sched.beginStrictPollCheckpoint(startElapsed: -1) == nil)
            precondition(sched.beginStrictPollCheckpoint(startElapsed: .nan) == nil)
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 4.9) == nil)
            let c5 = sched.beginStrictPollCheckpoint(startElapsed: 5.0)
            precondition(c5 == .t5)
            sched.finishPendingStrictPoll(c5, endElapsed: 5.4, firstUnmetGate: .sheetOpen)
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 6.5) == nil)
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 10.0) == nil)
            let c15 = sched.beginStrictPollCheckpoint(startElapsed: 15.0)
            precondition(c15 == .t15)
            sched.finishPendingStrictPoll(c15, endElapsed: 15.6, firstUnmetGate: .chatBack)
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 16.5) == nil)
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 20.0) == nil)
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 30.0) == nil)
            precondition(sched.canStartTimeoutBoundaryProbe(elapsed: 30.0))
            precondition(sched.canStartTimeoutBoundaryProbe(elapsed: 32.0))
            precondition(!sched.canStartTimeoutBoundaryProbe(elapsed: 29.9))
            precondition(!sched.canStartTimeoutBoundaryProbe(elapsed: 32.1))
            precondition(!sched.canStartTimeoutBoundaryProbe(elapsed: .nan))
            precondition(sched.gate5 == .sheetOpen && sched.gate15 == .chatBack)
        }
        do {
            var sched = RehearsalSendTraceScheduler()
            // Strict poll starts inside +5 (`5.2s`) but exceeds `[5, 7]` (ends at `15.5s`):
            // +5 MUST stay `.unknown` (not instantaneous evidence) and MUST NOT be relabeled as
            // +15; a subsequent clean poll starting at `15.8s` and ending at `16.2s` captures +15.
            let c5 = sched.beginStrictPollCheckpoint(startElapsed: 5.2)
            precondition(c5 == .t5)
            sched.finishPendingStrictPoll(c5, endElapsed: 15.5, firstUnmetGate: .sheetOpen)
            precondition(sched.gate5 == .unknown && sched.gate15 == .unknown)
            let c15 = sched.beginStrictPollCheckpoint(startElapsed: 15.8)
            precondition(c15 == .t15)
            sched.finishPendingStrictPoll(c15, endElapsed: 16.2, firstUnmetGate: .composerCleared)
            precondition(sched.gate5 == .unknown && sched.gate15 == .composerCleared)
        }
        do {
            var sched = RehearsalSendTraceScheduler()
            // Unlocated composer records `.unknown`; pending poll never accepts `.ready` as pass.
            let c5 = sched.beginStrictPollCheckpoint(startElapsed: 5.1)
            sched.finishPendingStrictPoll(c5, endElapsed: 5.2, firstUnmetGate: .unknown)
            let c15 = sched.beginStrictPollCheckpoint(startElapsed: 15.1)
            sched.finishPendingStrictPoll(c15, endElapsed: 15.2, firstUnmetGate: .ready)
            precondition(sched.gate5 == .unknown && sched.gate15 == .unknown)
        }
        do {
            var sched = RehearsalSendTraceScheduler()
            // Sync AX jumped past +5 window `[5, 7]` to `8.0s` -> +5 permanently missed,
            // then landed inside +15 window (`16.0s`..`16.5s`) -> only +15 fires.
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 8.0) == nil)
            let c15 = sched.beginStrictPollCheckpoint(startElapsed: 16.0)
            precondition(c15 == .t15)
            sched.finishPendingStrictPoll(c15, endElapsed: 16.5, firstUnmetGate: .marker)
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 17.0) == nil)
            precondition(sched.gate5 == .unknown && sched.gate15 == .marker)
        }
        do {
            var sched = RehearsalSendTraceScheduler()
            // Sync AX jumped past +5 and +15 windows (`18.0s > 17.0s`) -> both missed.
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 18.0) == nil)
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 25.0) == nil)
            precondition(sched.canStartTimeoutBoundaryProbe(elapsed: 30.5))
            precondition(sched.gate5 == .unknown && sched.gate15 == .unknown)
        }
        do {
            var sched = RehearsalSendTraceScheduler()
            // Sync AX jumped past +5, +15, and +30 (`35.0s > 32.0s`) -> all three missed.
            precondition(sched.beginStrictPollCheckpoint(startElapsed: 35.0) == nil)
            precondition(!sched.canStartTimeoutBoundaryProbe(elapsed: 35.0))
            precondition(sched.gate5 == .unknown && sched.gate15 == .unknown)
        }

        let unknownGeom = " send_tap_x=unknown send_tap_y=unknown send_frame_x=unknown send_frame_y=unknown send_frame_w=unknown send_frame_h=unknown window_w=unknown window_h=unknown send_frame_settled=unknown send_before_tap_shot=withheld"
        let earlyWaitDiag = RehearsalSendMessageDiagnostic.earlyCreateFailed(trace5: .sheetOpen, trace15: .unknown)
        let earlyWaitLine = RehearsalRecordFormatter.formatRecord(
            step: .sendMessage, result: .failed, ms: 8_400, detail: .noBubble,
            sendMessageDiagnostic: earlyWaitDiag, sendComposerEmptyBy: .unknown, issuesBefore: 1
        )
        precondition(earlyWaitLine == "[rehearsal] step=send_message result=failed ms=8400 detail=no_bubble source=wait sheet_visible=unknown chat_back=unknown composer_empty=unknown marker_static=unknown create_failed=true first_unmet=create_failed send_trace=5:sheet_open,15:unknown,30:unknown composer_empty_by=unknown send_by=hittable\(unknownGeom) issues_before=1", earlyWaitLine)

        let timeoutProbeDiag = RehearsalSendMessageDiagnostic.fromTimeoutProbe(
            sheetVisible: .false, chatBack: .true, composerEmpty: .true, markerCount: 15,
            createFailed: .false, trace5: .sheetOpen, trace15: .marker
        )
        let timeoutProbeLine = RehearsalRecordFormatter.formatRecord(
            step: .sendMessage, result: .failed, ms: 30_100, detail: .noBubble,
            sendMessageDiagnostic: timeoutProbeDiag, sendComposerEmptyBy: .whitespace, issuesBefore: nil
        )
        precondition(timeoutProbeLine == "[rehearsal] step=send_message result=failed ms=30100 detail=no_bubble source=probe sheet_visible=false chat_back=true composer_empty=true marker_static=9 create_failed=false first_unmet=unknown send_trace=5:sheet_open,15:marker,30:ready composer_empty_by=whitespace send_by=hittable\(unknownGeom)", timeoutProbeLine)

        // 14. Deferred composer detail on `source=probe` + `first_unmet=composer_cleared`:
        //     UTF-8 byte length buckets, pure in-memory known chat placeholder matching,
        //     `equals_ax_placeholder` gating, `nil`/`non_text`/`unknown`/`empty` semantics,
        //     optional `composer_match_kind` omission on conflict, and strict presence guard.
        precondition(RehearsalComposerLenBucket.bucket(utf8ByteCount: 0) == .zero)
        precondition(RehearsalComposerLenBucket.bucket(utf8ByteCount: 1) == .small)
        precondition(RehearsalComposerLenBucket.bucket(utf8ByteCount: 9) == .small)
        precondition(RehearsalComposerLenBucket.bucket(utf8ByteCount: 10) == .medium)
        precondition(RehearsalComposerLenBucket.bucket(utf8ByteCount: 39) == .medium)
        precondition(RehearsalComposerLenBucket.bucket(utf8ByteCount: 40) == .large)
        // UTF-8 byte count (not Character count): "输入消息…" is 5 Characters but 15 UTF-8 bytes -> "10-39".
        precondition("输入消息…".utf8.count == 15)
        precondition(RehearsalComposerLenBucket.bucket(utf8ByteCount: "输入消息…".utf8.count) == .medium)

        precondition(P.matchesKnownChatComposerPlaceholder("Type a message…"))
        precondition(P.matchesKnownChatComposerPlaceholder("输入消息…"))
        precondition(P.matchesKnownChatComposerPlaceholder("Type to queue while the agent works…"))
        precondition(P.matchesKnownChatComposerPlaceholder("Agent 处理中，输入将排队…"))
        precondition(P.matchesKnownChatComposerPlaceholder("Message, or hold to talk"))
        precondition(P.matchesKnownChatComposerPlaceholder("输入消息，或按住说话"))
        precondition(P.matchesKnownChatComposerPlaceholder("Message Vibey…"))
        precondition(P.matchesKnownChatComposerPlaceholder("给奶酪包发消息…"))
        precondition(P.matchesKnownChatComposerPlaceholder("Vibey is on it — you can keep talking…"))
        precondition(P.matchesKnownChatComposerPlaceholder("奶酪包正在忙，有话可以接着说…"))
        precondition(!P.matchesKnownChatComposerPlaceholder(""))
        precondition(!P.matchesKnownChatComposerPlaceholder("Hello! Please reply with the code rehearsal-a1b2c3d4."))
        precondition(!P.matchesKnownChatComposerPlaceholder("Message \nVibey…"))

        precondition(RehearsalComposerLenExact.exact(utf8ByteCount: 0) == .zero)
        precondition(RehearsalComposerLenExact.exact(utf8ByteCount: 1) == .one)
        precondition(RehearsalComposerLenExact.exact(utf8ByteCount: 2) == .two)
        precondition(RehearsalComposerLenExact.exact(utf8ByteCount: 3) == .three)
        precondition(RehearsalComposerLenExact.exact(utf8ByteCount: 4) == .fourPlus)
        precondition(RehearsalComposerLenExact.exact(utf8ByteCount: 50) == .fourPlus)

        // Shared whitespace / explicit zero-width check (`whitespacesAndNewlines` + U+200B/200C/200D/2060/FEFF).
        precondition(P.isWhitespaceOrZeroWidthOnly(""))
        precondition(P.isWhitespaceOrZeroWidthOnly("\n"))
        precondition(P.isWhitespaceOrZeroWidthOnly(" \t\r\n\u{00A0}\u{3000}"))
        precondition(P.isWhitespaceOrZeroWidthOnly("\u{200B}"))
        precondition(P.isWhitespaceOrZeroWidthOnly("\u{200B}\u{200C}\u{200D}\u{2060}\u{FEFF}\n "))
        precondition(!P.isWhitespaceOrZeroWidthOnly("x"))
        precondition(!P.isWhitespaceOrZeroWidthOnly("\n x "))
        precondition(!P.isWhitespaceOrZeroWidthOnly("\u{200B}中"))
        precondition(!P.isWhitespaceOrZeroWidthOnly("\u{0007}"))
        precondition(!P.isWhitespaceOrZeroWidthOnly("\u{00AD}"))
        precondition(!P.isWhitespaceOrZeroWidthOnly("\u{202E}"))

        let composerDraft = "Hello! Please reply with the code rehearsal-a1b2c3d4."
        let composerMarker = "rehearsal-a1b2c3d4"
        // Text equal to known Chinese busy placeholder, AX placeholder absent -> `equals_ax_placeholder=unknown`.
        let evalKnownNoPh = RehearsalSendComposerDiagnostic.evaluate(
            valueReadSucceeded: true,
            stringValue: "Agent 处理中，输入将排队…",
            hasNonTextValue: false,
            placeholderReadSucceeded: true,
            axPlaceholder: "",
            draft: composerDraft,
            marker: composerMarker,
            matchesKnownChatPlaceholderText: P.matchesKnownChatComposerPlaceholder,
            containsCaseInsensitive: P.stringContainsCaseInsensitive,
            isWhitespaceOrZeroWidthOnly: P.isWhitespaceOrZeroWidthOnly,
            matchKind: .textView
        )
        precondition(evalKnownNoPh == RehearsalSendComposerDiagnostic(
            valueState: .text, placeholderState: .absent, equalsAXPlaceholder: .unknown,
            matchesKnownChatPlaceholder: .true, equalsDraft: .false, valueContainsMarker: .false,
            composerLen: .medium, valueWhitespaceOnly: .false, valueLenExact: .fourPlus, matchKind: .textView
        ), "\(evalKnownNoPh)")

        // Single newline (`"\n"`, 1 UTF-8 byte) & zero-width space (`"\u{200B}"`, 3 UTF-8 bytes).
        let evalNewline = RehearsalSendComposerDiagnostic.evaluate(
            valueReadSucceeded: true, stringValue: "\n", hasNonTextValue: false,
            placeholderReadSucceeded: true, axPlaceholder: nil,
            draft: composerDraft, marker: composerMarker,
            matchesKnownChatPlaceholderText: P.matchesKnownChatComposerPlaceholder,
            containsCaseInsensitive: P.stringContainsCaseInsensitive,
            isWhitespaceOrZeroWidthOnly: P.isWhitespaceOrZeroWidthOnly,
            matchKind: .textView
        )
        precondition(evalNewline.valueState == .text)
        precondition(evalNewline.valueWhitespaceOnly == .true)
        precondition(evalNewline.valueLenExact == .one)
        precondition(evalNewline.composerLen == .small)

        let evalZWSP = RehearsalSendComposerDiagnostic.evaluate(
            valueReadSucceeded: true, stringValue: "\u{200B}", hasNonTextValue: false,
            placeholderReadSucceeded: true, axPlaceholder: nil,
            draft: composerDraft, marker: composerMarker,
            matchesKnownChatPlaceholderText: P.matchesKnownChatComposerPlaceholder,
            containsCaseInsensitive: P.stringContainsCaseInsensitive,
            isWhitespaceOrZeroWidthOnly: P.isWhitespaceOrZeroWidthOnly,
            matchKind: .textView
        )
        precondition(evalZWSP.valueState == .text)
        precondition(evalZWSP.valueWhitespaceOnly == .true)
        precondition(evalZWSP.valueLenExact == .three)
        precondition(evalZWSP.composerLen == .small)

        // Text equal to draft + uppercase marker, non-empty AX placeholder present -> `equals_ax_placeholder=false`.
        let evalDraft = RehearsalSendComposerDiagnostic.evaluate(
            valueReadSucceeded: true,
            stringValue: composerDraft,
            hasNonTextValue: false,
            placeholderReadSucceeded: true,
            axPlaceholder: "Type a message…",
            draft: composerDraft,
            marker: composerMarker.uppercased(),
            matchesKnownChatPlaceholderText: P.matchesKnownChatComposerPlaceholder,
            containsCaseInsensitive: P.stringContainsCaseInsensitive,
            isWhitespaceOrZeroWidthOnly: P.isWhitespaceOrZeroWidthOnly,
            matchKind: .textView
        )
        precondition(evalDraft == RehearsalSendComposerDiagnostic(
            valueState: .text, placeholderState: .present, equalsAXPlaceholder: .false,
            matchesKnownChatPlaceholder: .false, equalsDraft: .true, valueContainsMarker: .true,
            composerLen: .large, valueWhitespaceOnly: .false, valueLenExact: .fourPlus, matchKind: .textView
        ), "\(evalDraft)")

        // Empty string: `len=0`, `value_whitespace_only=true`, `value_len_exact=0`, `known/draft/contains=false`.
        let evalEmptyWithPh = RehearsalSendComposerDiagnostic.evaluate(
            valueReadSucceeded: true, stringValue: "", hasNonTextValue: false,
            placeholderReadSucceeded: true, axPlaceholder: "Type a message…",
            draft: composerDraft, marker: composerMarker,
            matchesKnownChatPlaceholderText: P.matchesKnownChatComposerPlaceholder,
            containsCaseInsensitive: P.stringContainsCaseInsensitive,
            isWhitespaceOrZeroWidthOnly: P.isWhitespaceOrZeroWidthOnly,
            matchKind: .noMatch
        )
        precondition(evalEmptyWithPh.valueState == .empty)
        precondition(evalEmptyWithPh.composerLen == .zero)
        precondition(evalEmptyWithPh.valueWhitespaceOnly == .true)
        precondition(evalEmptyWithPh.valueLenExact == .zero)
        precondition(evalEmptyWithPh.equalsAXPlaceholder == .false)
        precondition(evalEmptyWithPh.matchesKnownChatPlaceholder == .false)
        precondition(evalEmptyWithPh.equalsDraft == .false)
        precondition(evalEmptyWithPh.valueContainsMarker == .false)
        precondition(evalEmptyWithPh.matchKind == .noMatch)

        let evalEmptyNoPh = RehearsalSendComposerDiagnostic.evaluate(
            valueReadSucceeded: true, stringValue: "", hasNonTextValue: false,
            placeholderReadSucceeded: true, axPlaceholder: nil,
            draft: composerDraft, marker: composerMarker,
            matchesKnownChatPlaceholderText: P.matchesKnownChatComposerPlaceholder,
            containsCaseInsensitive: P.stringContainsCaseInsensitive,
            isWhitespaceOrZeroWidthOnly: P.isWhitespaceOrZeroWidthOnly,
            matchKind: nil
        )
        precondition(evalEmptyNoPh.placeholderState == .absent)
        precondition(evalEmptyNoPh.equalsAXPlaceholder == .unknown)
        precondition(evalEmptyNoPh.composerLen == .zero)
        precondition(evalEmptyNoPh.valueWhitespaceOnly == .true)
        precondition(evalEmptyNoPh.valueLenExact == .zero)
        precondition(evalEmptyNoPh.matchKind == nil)

        // `nil`, `non_text`, and `unknown` value => ALL value comparisons, `composer_len`,
        // `value_whitespace_only`, and `value_len_exact` are `unknown`.
        for (ok, nonText, expectedState) in [
            (true, false, RehearsalComposerValueState.nilValue),
            (true, true, RehearsalComposerValueState.nonText),
            (false, false, RehearsalComposerValueState.unknown),
        ] {
            let ev = RehearsalSendComposerDiagnostic.evaluate(
                valueReadSucceeded: ok, stringValue: nil, hasNonTextValue: nonText,
                placeholderReadSucceeded: true, axPlaceholder: "Type a message…",
                draft: composerDraft, marker: composerMarker,
                matchesKnownChatPlaceholderText: P.matchesKnownChatComposerPlaceholder,
                containsCaseInsensitive: P.stringContainsCaseInsensitive,
                isWhitespaceOrZeroWidthOnly: P.isWhitespaceOrZeroWidthOnly,
                matchKind: .textField
            )
            precondition(ev.valueState == expectedState)
            precondition(ev.placeholderState == .present)
            precondition(ev.equalsAXPlaceholder == .unknown)
            precondition(ev.matchesKnownChatPlaceholder == .unknown)
            precondition(ev.equalsDraft == .unknown)
            precondition(ev.valueContainsMarker == .unknown)
            precondition(ev.composerLen == .unknown)
            precondition(ev.valueWhitespaceOnly == .unknown)
            precondition(ev.valueLenExact == .unknown)
        }

        // `classifyMatchKind`: valid counts, ambiguous (>1), none (0), dynamic conflict -> omitted (`nil`).
        precondition(RehearsalSendComposerDiagnostic.classifyMatchKind(textViewCount: 1, textFieldCount: 0, locatedKind: .textView) == .textView)
        precondition(RehearsalSendComposerDiagnostic.classifyMatchKind(textViewCount: 0, textFieldCount: 1, locatedKind: .textField) == .textField)
        precondition(RehearsalSendComposerDiagnostic.classifyMatchKind(textViewCount: 1, textFieldCount: 0, locatedKind: .textField) == nil)
        precondition(RehearsalSendComposerDiagnostic.classifyMatchKind(textViewCount: 2, textFieldCount: 0, locatedKind: .textView) == .ambiguous)
        precondition(RehearsalSendComposerDiagnostic.classifyMatchKind(textViewCount: 1, textFieldCount: 1, locatedKind: .textView) == .ambiguous)
        precondition(RehearsalSendComposerDiagnostic.classifyMatchKind(textViewCount: 0, textFieldCount: 0, locatedKind: .textView) == .noMatch)
        precondition(RehearsalSendComposerDiagnostic.classifyMatchKind(textViewCount: -1, textFieldCount: 0, locatedKind: .textView) == nil)

        // Wire order & omission of optional `composer_match_kind` + `composer_empty_by` placement
        // + presence guard on non-`composer_cleared`.
        let composerClearedLine = RehearsalRecordFormatter.formatRecord(
            step: .sendMessage, result: .failed, ms: 30_050, detail: .noBubble,
            sendMessageDiagnostic: .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .composerCleared,
                composerDiagnostic: evalEmptyNoPh
            ),
            sendComposerEmptyBy: .notEmpty,
            issuesBefore: 1
        )
        precondition(composerClearedLine == "[rehearsal] step=send_message result=failed ms=30050 detail=no_bubble source=probe sheet_visible=false chat_back=true composer_empty=false marker_static=0 create_failed=false first_unmet=composer_cleared send_trace=5:sheet_open,15:composer_cleared,30:composer_cleared value_state=empty placeholder_state=absent equals_ax_placeholder=unknown matches_known_chat_placeholder=false equals_draft=false value_contains_marker=false composer_len=0 value_whitespace_only=true value_len_exact=0 composer_empty_by=not_empty send_by=hittable\(unknownGeom) issues_before=1", composerClearedLine)
        precondition(!composerClearedLine.contains("composer_match_kind="))

        let markerUnmetWithPassedComposer = RehearsalRecordFormatter.formatRecord(
            step: .sendMessage, result: .failed, ms: 30_050, detail: .noBubble,
            sendMessageDiagnostic: .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .true, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .marker,
                composerDiagnostic: evalKnownNoPh
            ),
            sendComposerEmptyBy: .whitespace,
            issuesBefore: nil
        )
        precondition(!markerUnmetWithPassedComposer.contains("value_state=") && !markerUnmetWithPassedComposer.contains("composer_len="), markerUnmetWithPassedComposer)
        precondition(markerUnmetWithPassedComposer.hasSuffix(" composer_empty_by=whitespace send_by=hittable\(unknownGeom)"), markerUnmetWithPassedComposer)

        // 15. `send_message` whitespace/zero-width predicate fix (`classifySendComposerEmpty`) and
        //     `composer_empty_by` emission across all `send_message` outcomes.
        var placeholderChecks = 0
        precondition(P.classifySendComposerEmpty(rawValue: nil, readAXPlaceholder: { placeholderChecks += 1; return "Type a message…" }) == .nilValue)
        precondition(P.classifySendComposerEmpty(rawValue: 42, readAXPlaceholder: { placeholderChecks += 1; return "42" }) == .notEmpty)
        precondition(P.classifySendComposerEmpty(rawValue: "", readAXPlaceholder: { placeholderChecks += 1; return "" }) == .empty)
        precondition(P.classifySendComposerEmpty(rawValue: "\n", readAXPlaceholder: { placeholderChecks += 1; return "\n" }) == .whitespace)
        precondition(P.classifySendComposerEmpty(rawValue: " \t\r\n\u{00A0}\u{3000}", readAXPlaceholder: { placeholderChecks += 1; return " " }) == .whitespace)
        precondition(P.classifySendComposerEmpty(rawValue: "\u{200B}\u{200C}\u{200D}\u{2060}\u{FEFF}\n ", readAXPlaceholder: { placeholderChecks += 1; return "\u{200B}" }) == .whitespace)
        precondition(placeholderChecks == 0, "nil/non-String/empty/whitespace must not trigger placeholder AX read")

        precondition(P.classifySendComposerEmpty(rawValue: "Type a message…", readAXPlaceholder: { placeholderChecks += 1; return "Type a message…" }) == .placeholder)
        precondition(placeholderChecks == 1)
        precondition(P.classifySendComposerEmpty(rawValue: "Type a message…", readAXPlaceholder: { nil }) == .notEmpty)
        precondition(P.classifySendComposerEmpty(rawValue: "Type a message…", readAXPlaceholder: { "" }) == .notEmpty)
        precondition(P.classifySendComposerEmpty(rawValue: "Type a message…", readAXPlaceholder: { "Other placeholder" }) == .notEmpty)
        precondition(P.classifySendComposerEmpty(rawValue: composerDraft, readAXPlaceholder: { "Type a message…" }) == .notEmpty)
        precondition(P.classifySendComposerEmpty(rawValue: "x", readAXPlaceholder: { "Type a message…" }) == .notEmpty)
        precondition(P.classifySendComposerEmpty(rawValue: "\u{200B}中", readAXPlaceholder: { nil }) == .notEmpty)
        precondition(P.classifySendComposerEmpty(rawValue: "\n你好 ", readAXPlaceholder: { nil }) == .notEmpty)
        precondition(P.classifySendComposerEmpty(rawValue: "\u{0007}", readAXPlaceholder: { nil }) == .notEmpty)
        precondition(P.classifySendComposerEmpty(rawValue: "\u{00AD}", readAXPlaceholder: { nil }) == .notEmpty)
        precondition(P.classifySendComposerEmpty(rawValue: "\u{202E}", readAXPlaceholder: { nil }) == .notEmpty)

        let earlyWaitForcedUnknown = RehearsalRecordFormatter.formatRecord(
            step: .sendMessage, result: .failed, ms: 8_400, detail: .noBubble,
            sendMessageDiagnostic: earlyWaitDiag, sendComposerEmptyBy: .notEmpty, issuesBefore: 1
        )
        precondition(earlyWaitForcedUnknown.hasSuffix(" composer_empty_by=unknown send_by=hittable\(unknownGeom) issues_before=1"), earlyWaitForcedUnknown)

        let sampleSendGeom = RehearsalSendTapGeometry.fromFrames(
            buttonMinX: 376.4, buttonMinY: 527.6, buttonWidth: 40.0, buttonHeight: 40.0,
            windowWidth: 440.0, windowHeight: 956.0, settled: .true, beforeTapShot: .ok
        )
        let passedWhitespaceLine = RehearsalRecordFormatter.formatRecord(
            step: .sendMessage, result: .passed, ms: 250, detail: .ok,
            sendMessageDiagnostic: timeoutProbeDiag, sendComposerEmptyBy: .whitespace,
            sendBy: .coordinate, sendTapGeometry: sampleSendGeom, issuesBefore: 1
        )
        precondition(passedWhitespaceLine == "[rehearsal] step=send_message result=passed ms=250 detail=ok composer_empty_by=whitespace send_by=coordinate send_tap_x=396 send_tap_y=548 send_frame_x=376 send_frame_y=528 send_frame_w=40 send_frame_h=40 window_w=440 window_h=956 send_frame_settled=true send_before_tap_shot=ok issues_before=1", passedWhitespaceLine)
        let passedHittableLine = RehearsalRecordFormatter.formatRecord(
            step: .sendMessage, result: .passed, ms: 250, detail: .ok,
            sendMessageDiagnostic: timeoutProbeDiag, sendComposerEmptyBy: .whitespace,
            sendBy: .hittable, sendTapGeometry: sampleSendGeom, issuesBefore: 1
        )
        precondition(passedHittableLine == "[rehearsal] step=send_message result=passed ms=250 detail=ok composer_empty_by=whitespace send_by=hittable issues_before=1", passedHittableLine)

        for (res, det) in [
            (RehearsalResult.failed, RehearsalDetail.notHittable),
            (.failed, .testIssue),
            (.skipped, .afterFailure),
        ] {
            let line = RehearsalRecordFormatter.formatRecord(
                step: .sendMessage, result: res, ms: 10, detail: det,
                sendMessageDiagnostic: timeoutProbeDiag, sendComposerEmptyBy: .whitespace,
                sendBy: .coordinate, sendTapGeometry: sampleSendGeom, issuesBefore: 1
            )
            precondition(!line.contains("source=") && !line.contains("send_trace=") && !line.contains("value_state="), line)
            let expectedSuffix: String
            if res == .skipped {
                expectedSuffix = " composer_empty_by=unknown issues_before=1"
                precondition(!line.contains("send_by=") && !line.contains("send_tap_x="), line)
            } else if det == .notHittable {
                expectedSuffix = " composer_empty_by=unknown send_by=hittable\(sampleSendGeom.suffix) issues_before=1"
            } else {
                expectedSuffix = " composer_empty_by=unknown send_by=coordinate\(sampleSendGeom.suffix) issues_before=1"
            }
            precondition(line.hasSuffix(expectedSuffix), line)
        }

        // 16. Launch portrait window normalizer & `[rehearsal-window]` formatter (mirrors
        //     `SendProbeUITests.measureScreen` portrait bounds `1...4096` with `w < h`).
        let compatWindow = RehearsalPortraitWindow.normalize(width: 375.0, height: 667.0)
        precondition(compatWindow == RehearsalPortraitWindow(width: 375, height: 667))
        precondition(compatWindow?.logLine == "[rehearsal-window] screen_w=375 screen_h=667")
        precondition(RehearsalPortraitWindow.normalize(width: 440.0, height: 956.0)?.logLine == "[rehearsal-window] screen_w=440 screen_h=956")
        precondition(RehearsalPortraitWindow.normalize(width: 0.6, height: 1.6) == RehearsalPortraitWindow(width: 1, height: 2))
        precondition(RehearsalPortraitWindow.normalize(width: 4095.0, height: 4096.0) == RehearsalPortraitWindow(width: 4095, height: 4096))
        // Reject landscape, square, zero/negative, out-of-range, and non-finite dimensions.
        precondition(RehearsalPortraitWindow.normalize(width: 1024.0, height: 768.0) == nil)
        precondition(RehearsalPortraitWindow.normalize(width: 844.0, height: 390.0) == nil)
        precondition(RehearsalPortraitWindow.normalize(width: 844.0, height: 844.0) == nil)
        precondition(RehearsalPortraitWindow.normalize(width: 1.0, height: 1.0) == nil)
        precondition(RehearsalPortraitWindow.normalize(width: 0.0, height: 844.0) == nil)
        precondition(RehearsalPortraitWindow.normalize(width: 0.4, height: 844.0) == nil)
        precondition(RehearsalPortraitWindow.normalize(width: -390.0, height: 844.0) == nil)
        precondition(RehearsalPortraitWindow.normalize(width: 4096.0, height: 4097.0) == nil)
        precondition(RehearsalPortraitWindow.normalize(width: 390.0, height: 4096.6) == nil)
        precondition(RehearsalPortraitWindow.normalize(width: .nan, height: 844.0) == nil)
        precondition(RehearsalPortraitWindow.normalize(width: 390.0, height: .infinity) == nil)

        // 17. Launch portrait window selector (`app.frame` first, then bounded `app.windows`
        //     enumeration, strict-issue stop, valid-frame preservation) and `account_and_data`
        //     failure diagnostics (rectangle intersection, orientation, stage-based `first_unmet`,
        //     wire format, and presence guards).
        // 17a. `app.frame` valid portrait returns immediately without touching `app.windows`.
        var loadWindowsCalls = 0
        var readWindowCalls = 0
        let fromAppFrame = RehearsalPortraitWindow.selectLaunchWindow(
            readAppFrame: { .frame(width: 390, height: 844) },
            loadWindows: { loadWindowsCalls += 1; return .loaded(2) },
            readWindowAt: { _ in readWindowCalls += 1; return .frame(width: 375, height: 667) },
            hasTime: { true }
        )
        precondition(fromAppFrame == .measured(RehearsalPortraitWindow(width: 390, height: 844)))
        precondition(loadWindowsCalls == 0 && readWindowCalls == 0)

        // 17b. Strict issue on `app.frame` stops immediately without touching `app.windows`.
        let strictOnAppFrame = RehearsalPortraitWindow.selectLaunchWindow(
            readAppFrame: { .strictIssue },
            loadWindows: { loadWindowsCalls += 1; return .loaded(1) },
            readWindowAt: { _ in readWindowCalls += 1; return .frame(width: 390, height: 844) },
            hasTime: { true }
        )
        precondition(strictOnAppFrame == .stoppedByStrictIssue)
        precondition(loadWindowsCalls == 0 && readWindowCalls == 0)

        // 17c. Invalid/landscape `app.frame` falls back to `app.windows`, skips invalid/transient
        //      window 0, preserves valid portrait window 1 without querying window 2.
        var visitedIndices: [Int] = []
        let fallbackWin1 = RehearsalPortraitWindow.selectLaunchWindow(
            readAppFrame: { .frame(width: 1024, height: 768) },
            loadWindows: { loadWindowsCalls += 1; return .loaded(3) },
            readWindowAt: { idx in
                visitedIndices.append(idx)
                if idx == 0 { return .frame(width: 0, height: 0) }
                if idx == 1 { return .frame(width: 375, height: 667) }
                return .strictIssue
            },
            hasTime: { true }
        )
        precondition(fallbackWin1 == .measured(RehearsalPortraitWindow(width: 375, height: 667)))
        precondition(visitedIndices == [0, 1])

        // 17d. Transient AX issue on `app.frame` and window 0 continues to valid window 1.
        visitedIndices = []
        let transientThenValid = RehearsalPortraitWindow.selectLaunchWindow(
            readAppFrame: { .transientAXIssue },
            loadWindows: { .loaded(2) },
            readWindowAt: { idx in
                visitedIndices.append(idx)
                return idx == 0 ? .transientAXIssue : .frame(width: 440, height: 956)
            },
            hasTime: { true }
        )
        precondition(transientThenValid == .measured(RehearsalPortraitWindow(width: 440, height: 956)))
        precondition(visitedIndices == [0, 1])

        // 17e. Strict issue on window 0 stops immediately without reading window 1.
        visitedIndices = []
        let strictOnWin0 = RehearsalPortraitWindow.selectLaunchWindow(
            readAppFrame: { .frame(width: 0, height: 0) },
            loadWindows: { .loaded(2) },
            readWindowAt: { idx in
                visitedIndices.append(idx)
                return idx == 0 ? .strictIssue : .frame(width: 390, height: 844)
            },
            hasTime: { true }
        )
        precondition(strictOnWin0 == .stoppedByStrictIssue && visitedIndices == [0])

        // 17f. Bounded window enumeration cap (`maxWindowEnumeration == 8`) never reads index >= 8.
        visitedIndices = []
        let capped = RehearsalPortraitWindow.selectLaunchWindow(
            readAppFrame: { .missing },
            loadWindows: { .loaded(20) },
            readWindowAt: { idx in
                visitedIndices.append(idx)
                return .frame(width: 800, height: 600)
            },
            hasTime: { true }
        )
        precondition(capped == .notReady && visitedIndices.count == RehearsalPortraitWindow.maxWindowEnumeration)

        // 17g. Expired deadline stops cleanly as `.notReady`.
        let expired = RehearsalPortraitWindow.selectLaunchWindow(
            readAppFrame: { .frame(width: 390, height: 844) },
            loadWindows: { .loaded(1) },
            readWindowAt: { _ in .frame(width: 390, height: 844) },
            hasTime: { false }
        )
        precondition(expired == .notReady)

        // 17h. Pure rectangle intersection (`entry_in_window`) and orientation derivation.
        precondition(RehearsalAccountAndDataDiagnostic.frameIntersectsWindow(
            elementMinX: 16, elementMinY: 54, elementWidth: 44, elementHeight: 44,
            windowMinX: 0, windowMinY: 0, windowWidth: 390, windowHeight: 844
        ) == .true)
        precondition(RehearsalAccountAndDataDiagnostic.frameIntersectsWindow(
            elementMinX: 370, elementMinY: 54, elementWidth: 44, elementHeight: 44,
            windowMinX: 0, windowMinY: 0, windowWidth: 390, windowHeight: 844
        ) == .true)
        // Edge-touching zero-area overlap and completely offscreen -> `.false`.
        precondition(RehearsalAccountAndDataDiagnostic.frameIntersectsWindow(
            elementMinX: 390, elementMinY: 54, elementWidth: 44, elementHeight: 44,
            windowMinX: 0, windowMinY: 0, windowWidth: 390, windowHeight: 844
        ) == .false)
        precondition(RehearsalAccountAndDataDiagnostic.frameIntersectsWindow(
            elementMinX: 16, elementMinY: -60, elementWidth: 44, elementHeight: 44,
            windowMinX: 0, windowMinY: 0, windowWidth: 390, windowHeight: 844
        ) == .false)
        // Empty, negative, or non-finite rect -> `.unknown`.
        precondition(RehearsalAccountAndDataDiagnostic.frameIntersectsWindow(
            elementMinX: 16, elementMinY: 54, elementWidth: 0, elementHeight: 44,
            windowMinX: 0, windowMinY: 0, windowWidth: 390, windowHeight: 844
        ) == .unknown)
        precondition(RehearsalAccountAndDataDiagnostic.frameIntersectsWindow(
            elementMinX: 16, elementMinY: 54, elementWidth: 44, elementHeight: 44,
            windowMinX: 0, windowMinY: 0, windowWidth: 0, windowHeight: 844
        ) == .unknown)
        precondition(RehearsalAccountAndDataDiagnostic.frameIntersectsWindow(
            elementMinX: .nan, elementMinY: 54, elementWidth: 44, elementHeight: 44,
            windowMinX: 0, windowMinY: 0, windowWidth: 390, windowHeight: 844
        ) == .unknown)

        precondition(RehearsalScreenOrientation.fromFrame(width: 390, height: 844) == .portrait)
        precondition(RehearsalScreenOrientation.fromFrame(width: 844, height: 390) == .landscape)
        precondition(RehearsalScreenOrientation.fromFrame(width: 500, height: 500) == .unknown)
        precondition(RehearsalScreenOrientation.fromFrame(width: 0, height: 844) == .unknown)
        precondition(RehearsalScreenOrientation.fromFrame(width: .infinity, height: 844) == .unknown)

        // 17i. Stage-based `resolveFirstUnmet` never misattributes late failures to earlier gates.
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmet(stage: .switchInstance, accountSheetOpen: .false) == .switchInstance)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmet(stage: .avatar, accountSheetOpen: .false) == .avatar)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmet(stage: .accountSheetRow, accountSheetOpen: .false) == .accountSheet)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmet(stage: .accountSheetRow, accountSheetOpen: .true) == .entry)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmet(stage: .accountSheetRow, accountSheetOpen: .unknown) == .unknown)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmet(stage: .privacyConfirm, accountSheetOpen: .true) == .entry)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmet(stage: .strictIssue, accountSheetOpen: .false) == .unknown)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmet(stage: .unknown, accountSheetOpen: .true) == .unknown)

        // 17j. `account_and_data` wire format, fallback, and presence guards.
        let acctFailDiag = RehearsalAccountAndDataDiagnostic(
            switchInstanceExists: .true,
            switchInstanceHittable: .false,
            avatarExists: .true,
            avatarHittable: .true,
            accountSheetOpen: .false,
            entryExists: .true,
            entryHittable: .false,
            entryEnabled: .true,
            entryInWindow: .false,
            windowCount: 1,
            windowValidCount: 1,
            sheetPresent: .false,
            keyboardUp: .false,
            orientation: .portrait,
            firstUnmet: .switchInstance
        )
        let acctFailLine = RehearsalRecordFormatter.formatRecord(
            step: .accountAndData, result: .failed, ms: 16_800, detail: .notHittable,
            accountAndDataDiagnostic: acctFailDiag, issuesBefore: 1
        )
        let allKnown15 = Array(repeating: "known", count: 15).joined(separator: ",")
        let allKnown14Late = (Array(repeating: "known", count: 14) + ["late_issue"]).joined(separator: ",")
        let allNotAttempted14Late = (Array(repeating: "not_attempted", count: 14) + ["late_issue"]).joined(separator: ",")
        precondition(
            acctFailLine == "[rehearsal] step=account_and_data result=failed ms=16800 detail=not_hittable switch_instance_exists=true switch_instance_hittable=false avatar_exists=true avatar_hittable=true account_sheet_open=false entry_exists=true entry_hittable=false entry_enabled=true entry_in_window=false window_count=1 window_valid_count=1 sheet_present=false keyboard_up=false orientation=portrait first_unmet=switch_instance account_unknowns=\(allKnown15) issues_before=1",
            acctFailLine
        )
        let acctPromotedTestIssue = RehearsalRecordFormatter.formatRecord(
            step: .accountAndData, result: .failed, ms: 16_850, detail: .testIssue,
            accountAndDataDiagnostic: acctFailDiag, stepIssue: defaultStepDiag, issuesBefore: 1
        )
        precondition(
            acctPromotedTestIssue.contains(" issue_first_phase=step_body switch_instance_exists=true switch_instance_hittable=false avatar_exists=true avatar_hittable=true account_sheet_open=false entry_exists=true entry_hittable=false entry_enabled=true entry_in_window=false window_count=1 window_valid_count=1 sheet_present=false keyboard_up=false orientation=portrait first_unmet=unknown account_unknowns=\(allKnown14Late) issues_before=1"),
            acctPromotedTestIssue
        )
        let acctFallbackTestIssue = RehearsalRecordFormatter.formatRecord(
            step: .accountAndData, result: .failed, ms: 10, detail: .testIssue,
            accountAndDataDiagnostic: nil, stepIssue: defaultStepDiag, issuesBefore: 1
        )
        precondition(
            acctFallbackTestIssue.contains(" issue_first_phase=step_body switch_instance_exists=unknown switch_instance_hittable=unknown avatar_exists=unknown avatar_hittable=unknown account_sheet_open=unknown entry_exists=unknown entry_hittable=unknown entry_enabled=unknown entry_in_window=unknown window_count=unknown window_valid_count=unknown sheet_present=unknown keyboard_up=unknown orientation=unknown first_unmet=unknown account_unknowns=\(allNotAttempted14Late) issues_before=1"),
            acctFallbackTestIssue
        )
        for (res, det) in [(RehearsalResult.passed, RehearsalDetail.ok), (.skipped, .afterFailure)] {
            let cleanLine = RehearsalRecordFormatter.formatRecord(
                step: .accountAndData, result: res, ms: 10, detail: det,
                accountAndDataDiagnostic: acctFailDiag, issuesBefore: 1
            )
            precondition(!cleanLine.contains("switch_instance_exists=") && !cleanLine.contains("entry_exists=") && !cleanLine.contains("first_unmet=") && !cleanLine.contains("account_unknowns="), cleanLine)
        }

        // 17j2. Pure Account unknown attribution classifiers: pre-probe skip, post-probe priority
        //       (`query_error` > `late_issue` > `budget_exhausted` > `known`), derived geometry &
        //       orientation reasons, and `resolveFirstUnmetReason`.
        precondition(RehearsalAccountAndDataDiagnostic.classifyPreProbeSkip(outerIssueCount: 1, snapshotEntryIssues: 1, now: 10.0, deadline: 15.0) == nil)
        precondition(RehearsalAccountAndDataDiagnostic.classifyPreProbeSkip(outerIssueCount: 1, snapshotEntryIssues: 1, now: 15.0, deadline: 15.0) == .budgetExhausted)
        precondition(RehearsalAccountAndDataDiagnostic.classifyPreProbeSkip(outerIssueCount: 2, snapshotEntryIssues: 1, now: 10.0, deadline: 15.0) == .lateIssue)
        precondition(RehearsalAccountAndDataDiagnostic.classifyPreProbeSkip(outerIssueCount: 2, snapshotEntryIssues: 1, now: 16.0, deadline: 15.0) == .lateIssue)

        // Same probe with both diagnostic AX issue and timeout prefers `query_error`.
        precondition(RehearsalAccountAndDataDiagnostic.classifyPostProbeOutcome(hadDiagnosticIssue: true, outerIssueCount: 1, snapshotEntryIssues: 1, timedOut: true) == .queryError)
        precondition(RehearsalAccountAndDataDiagnostic.classifyPostProbeOutcome(hadDiagnosticIssue: true, outerIssueCount: 2, snapshotEntryIssues: 1, timedOut: true) == .queryError)
        precondition(RehearsalAccountAndDataDiagnostic.classifyPostProbeOutcome(hadDiagnosticIssue: false, outerIssueCount: 2, snapshotEntryIssues: 1, timedOut: false) == .lateIssue)
        precondition(RehearsalAccountAndDataDiagnostic.classifyPostProbeOutcome(hadDiagnosticIssue: false, outerIssueCount: 1, snapshotEntryIssues: 1, timedOut: true) == .budgetExhausted)
        precondition(RehearsalAccountAndDataDiagnostic.classifyPostProbeOutcome(hadDiagnosticIssue: false, outerIssueCount: 1, snapshotEntryIssues: 1, timedOut: false) == .known)

        precondition(RehearsalAccountAndDataDiagnostic.deriveEntryInWindowReason(value: .true, elementFrameReason: .queryError, referenceFrameReason: .budgetExhausted) == .known)
        precondition(RehearsalAccountAndDataDiagnostic.deriveEntryInWindowReason(value: .unknown, elementFrameReason: .queryError, referenceFrameReason: .known) == .queryError)
        precondition(RehearsalAccountAndDataDiagnostic.deriveEntryInWindowReason(value: .unknown, elementFrameReason: .known, referenceFrameReason: .budgetExhausted) == .budgetExhausted)
        precondition(RehearsalAccountAndDataDiagnostic.deriveOrientationReason(value: .portrait, referenceFrameValid: true, referenceFrameReason: .known) == .known)
        precondition(RehearsalAccountAndDataDiagnostic.deriveOrientationReason(value: .unknown, referenceFrameValid: true, referenceFrameReason: .known) == .notAttempted)
        precondition(RehearsalAccountAndDataDiagnostic.deriveOrientationReason(value: .unknown, referenceFrameValid: false, referenceFrameReason: .queryError) == .queryError)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmetReason(stage: .accountSheetRow, accountSheetOpen: .unknown, accountSheetOpenReason: .budgetExhausted) == .budgetExhausted)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmetReason(stage: .strictIssue, accountSheetOpen: .true, accountSheetOpenReason: .known, sawLateOuterIssue: false) == .notAttempted)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmetReason(stage: .strictIssue, accountSheetOpen: .true, accountSheetOpenReason: .known, sawLateOuterIssue: true) == .lateIssue)
        precondition(RehearsalAccountAndDataDiagnostic.resolveFirstUnmetReason(stage: .unknown, accountSheetOpen: .false, accountSheetOpenReason: .known) == .notAttempted)

        // Action-time `strictIssue` snapshot (`first_unmet=unknown`, reason `not_attempted`) keeps
        // `not_attempted` under `detail=test_issue` instead of mislabeling it `late_issue`.
        let actionTimeStrictDiag = RehearsalAccountAndDataDiagnostic(
            switchInstanceExists: .true, switchInstanceHittable: .false,
            avatarExists: .true, avatarHittable: .true,
            accountSheetOpen: .false, entryExists: .true, entryHittable: .false,
            entryEnabled: .true, entryInWindow: .false,
            windowCount: 1, windowValidCount: 1,
            sheetPresent: .false, keyboardUp: .false, orientation: .portrait,
            firstUnmet: .unknown, actionTimeStrictIssue: true
        )
        let actionTimeStrictLine = RehearsalRecordFormatter.formatRecord(
            step: .accountAndData, result: .failed, ms: 16_860, detail: .testIssue,
            accountAndDataDiagnostic: actionTimeStrictDiag, stepIssue: defaultStepDiag, issuesBefore: 1
        )
        let allKnown14NotAttempted = (Array(repeating: "known", count: 14) + ["not_attempted"]).joined(separator: ",")
        precondition(
            actionTimeStrictLine.contains(" first_unmet=unknown account_unknowns=\(allKnown14NotAttempted) issues_before=1"),
            actionTimeStrictLine
        )
        // A stage that was indeterminate before promotion is not an action-time strict issue.
        precondition(
            RehearsalAccountAndDataDiagnostic.allUnknown.suffix(forcingUnknownFirstUnmet: true)
                .hasSuffix(" first_unmet=unknown account_unknowns=\(allNotAttempted14Late)")
        )

        // Late promotion on a mixed-reason snapshot preserves fields 1..14 reasons and sets ONLY
        // field 15 (`first_unmet`) to `unknown` / `late_issue`.
        let mixedDiag = RehearsalAccountAndDataDiagnostic(
            switchInstanceExists: .true, switchInstanceHittable: .false,
            avatarExists: .unknown, avatarHittable: .unknown,
            accountSheetOpen: .false, entryExists: .true, entryHittable: .false,
            entryEnabled: .unknown, entryInWindow: .unknown,
            windowCount: nil, windowValidCount: nil,
            sheetPresent: .unknown, keyboardUp: .false, orientation: .unknown,
            firstUnmet: .switchInstance,
            unknownReasons: RehearsalAccountUnknownReasons(
                switchInstanceExists: .known, switchInstanceHittable: .known,
                avatarExists: .queryError, avatarHittable: .budgetExhausted,
                accountSheetOpen: .known, entryExists: .known, entryHittable: .known,
                entryEnabled: .lateIssue, entryInWindow: .queryError,
                windowCount: .budgetExhausted, windowValidCount: .budgetExhausted,
                sheetPresent: .notAttempted, keyboardUp: .known, orientation: .budgetExhausted,
                firstUnmet: .known
            )
        )
        let mixedPromoted = RehearsalRecordFormatter.formatRecord(
            step: .accountAndData, result: .failed, ms: 16_900, detail: .testIssue,
            accountAndDataDiagnostic: mixedDiag, stepIssue: defaultStepDiag, issuesBefore: 1
        )
        precondition(
            mixedPromoted.contains(" first_unmet=unknown account_unknowns=known,known,query_error,budget_exhausted,known,known,known,late_issue,query_error,budget_exhausted,budget_exhausted,not_attempted,known,budget_exhausted,late_issue issues_before=1"),
            mixedPromoted
        )

        // 17k. Private `[rehearsal-completion]` strict-issue saturation receipt (in formatter slice;
        //      uses saturated `max(ordinaryCount, observedDidRecordCount)` without double-counting).
        precondition(RehearsalCompletionStrictIssues(count: -1) == .zero)
        precondition(RehearsalCompletionStrictIssues(count: 0) == .zero)
        precondition(RehearsalCompletionStrictIssues(count: 1) == .one)
        precondition(RehearsalCompletionStrictIssues(count: 2) == .multiple)
        precondition(RehearsalCompletionStrictIssues(count: 99) == .multiple)
        precondition(RehearsalCompletionStrictIssues(ordinaryCount: 0, observedDidRecordCount: 0) == .zero)
        precondition(RehearsalCompletionStrictIssues(ordinaryCount: 1, observedDidRecordCount: 1) == .one)
        precondition(RehearsalCompletionStrictIssues(ordinaryCount: 0, observedDidRecordCount: 1) == .one)
        precondition(RehearsalCompletionStrictIssues(ordinaryCount: 1, observedDidRecordCount: 0) == .one)
        precondition(RehearsalCompletionStrictIssues(ordinaryCount: 1, observedDidRecordCount: 2) == .multiple)
        precondition(RehearsalCompletionStrictIssues(ordinaryCount: 2, observedDidRecordCount: 1) == .multiple)
        precondition(RehearsalCompletionStrictIssues(ordinaryCount: -1, observedDidRecordCount: -2) == .zero)
        precondition(RehearsalCompletionStrictIssues(ordinaryCount: 0, observedDidRecordCount: 0).logLine == "[rehearsal-completion] strict_issues=0")
        precondition(RehearsalCompletionStrictIssues(ordinaryCount: 1, observedDidRecordCount: 1).logLine == "[rehearsal-completion] strict_issues=1")
        precondition(RehearsalCompletionStrictIssues(ordinaryCount: 1, observedDidRecordCount: 2).logLine == "[rehearsal-completion] strict_issues=multiple")

        // 18. Runner-private failure screenshots (`RehearsalFailureScreenshots`): env resolution,
        //     per-shot `secureTextFields.count == 0` gate, 8 MiB PNG cap + KiB/MiB bucket bounds,
        //     `<state> <bucket>\n` `screens.status` state machine, stale-PNG cleanup, and atomic
        //     write / `publication_unverified unknown` fail-closed behavior with zero stdout output.
        precondition(RehearsalFailureScreenshots.resolveDirectoryPath(environment: [:]) == nil)
        precondition(RehearsalFailureScreenshots.strictIssueMarkerLine == "[rehearsal-screenshot-issue] strict=true")
        precondition(RehearsalFailureScreenshots.maxImageBytes == 8 * 1024 * 1024)
        precondition(RehearsalFailureScreenshots.resolveDirectoryPath(environment: ["REHEARSAL_SCREENS_DIR": ""]) == nil)
        precondition(RehearsalFailureScreenshots.resolveDirectoryPath(environment: ["TEST_RUNNER_REHEARSAL_SCREENS_DIR": "/tmp/prefixed"]) == "/tmp/prefixed")
        precondition(RehearsalFailureScreenshots.resolveDirectoryPath(environment: [
            "REHEARSAL_SCREENS_DIR": "/tmp/direct",
            "TEST_RUNNER_REHEARSAL_SCREENS_DIR": "/tmp/prefixed",
        ]) == "/tmp/direct")

        // Exact KiB/MiB bucket boundaries: [0,256KiB), [256KiB,1MiB), [1,2MiB), [2,8MiB], >8MiB.
        precondition(RehearsalFailureScreenshots.bucket(forByteCount: -1) == .unknown)
        precondition(RehearsalFailureScreenshots.bucket(forByteCount: 0) == .lt256k)
        precondition(RehearsalFailureScreenshots.bucket(forByteCount: 256 * 1024 - 1) == .lt256k)
        precondition(RehearsalFailureScreenshots.bucket(forByteCount: 256 * 1024) == .k256To1m)
        precondition(RehearsalFailureScreenshots.bucket(forByteCount: 1 * 1024 * 1024 - 1) == .k256To1m)
        precondition(RehearsalFailureScreenshots.bucket(forByteCount: 1 * 1024 * 1024) == .m1To2m)
        precondition(RehearsalFailureScreenshots.bucket(forByteCount: 2 * 1024 * 1024 - 1) == .m1To2m)
        precondition(RehearsalFailureScreenshots.bucket(forByteCount: 2 * 1024 * 1024) == .m2To8m)
        precondition(RehearsalFailureScreenshots.bucket(forByteCount: 8 * 1024 * 1024) == .m2To8m)
        precondition(RehearsalFailureScreenshots.bucket(forByteCount: 8 * 1024 * 1024 + 1) == .gt8m)

        let validPNG = Data(RehearsalFailureScreenshots.pngSignature + [0x00, 0x00, 0x00, 0x0D])
        let midPNG = Data(RehearsalFailureScreenshots.pngSignature) + Data(repeating: 0x01, count: 300 * 1024)
        let exactLimitPNG = Data(RehearsalFailureScreenshots.pngSignature) + Data(repeating: 0x00, count: RehearsalFailureScreenshots.maxImageBytes - RehearsalFailureScreenshots.pngSignature.count)
        let oversizePNG = exactLimitPNG + Data([0x01])
        let oversizeNonPNG = Data(repeating: 0x41, count: RehearsalFailureScreenshots.maxImageBytes + 1)
        let signatureOnlyPNG = Data(RehearsalFailureScreenshots.pngSignature)
        let partialSigPNG = Data([0x89, 0x50, 0x4E, 0x47])
        let nonPNG300k = Data(repeating: 0x42, count: 300 * 1024)

        var screenshotReadCalls = 0
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(1), readPNG: { screenshotReadCalls += 1; return validPNG }) == .failed(.init(status: .secureFieldPresent, bucket: .unknown)))
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .unreadable, readPNG: { screenshotReadCalls += 1; return validPNG }) == .failed(.init(status: .secureFieldUnreadable, bucket: .unknown)))
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(-1), readPNG: { screenshotReadCalls += 1; return validPNG }) == .failed(.init(status: .secureFieldUnreadable, bucket: .unknown)))
        precondition(screenshotReadCalls == 0, "PNG read must never run when secureFieldCheck fails or is positive")

        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(0), readPNG: { screenshotReadCalls += 1; return validPNG }) == .captured(validPNG))
        precondition(screenshotReadCalls == 1)
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(0), readPNG: { exactLimitPNG }) == .captured(exactLimitPNG))
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(0), readPNG: { nil }) == .failed(.init(status: .captureNil, bucket: .unknown)))
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(0), readPNG: { Data() }) == .failed(.init(status: .pngEmpty, bucket: .lt256k)))
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(0), readPNG: { oversizePNG }) == .failed(.init(status: .pngTooLarge, bucket: .gt8m)))
        // Oversize checked BEFORE signature -> `png_too_large gt8m`.
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(0), readPNG: { oversizeNonPNG }) == .failed(.init(status: .pngTooLarge, bucket: .gt8m)))
        // Incomplete signature prefix and signature-only (no body) -> `png_signature <bucket>`.
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(0), readPNG: { partialSigPNG }) == .failed(.init(status: .pngSignature, bucket: .lt256k)))
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(0), readPNG: { signatureOnlyPNG }) == .failed(.init(status: .pngSignature, bucket: .lt256k)))
        precondition(RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: .count(0), readPNG: { nonPNG300k }) == .failed(.init(status: .pngSignature, bucket: .k256To1m)))

        // Mutually exclusive `makePublishPlan`: ready takes max bucket; failures prioritize
        // `secure_field_present` > `secure_field_unreadable` > `account_step_failed` > `previous_step`.
        let bothReadyMax = RehearsalFailureScreenshots.makePublishPlan(previous: .captured(validPNG), accountFailed: .captured(exactLimitPNG))
        precondition(bothReadyMax == .init(receipt: .init(status: .ready, bucket: .m2To8m), previousStepPNG: validPNG, accountStepFailedPNG: exactLimitPNG))
        let bothReadyPrevLarger = RehearsalFailureScreenshots.makePublishPlan(previous: .captured(midPNG), accountFailed: .captured(validPNG))
        precondition(bothReadyPrevLarger.receipt == .init(status: .ready, bucket: .k256To1m))
        let secPresentWins = RehearsalFailureScreenshots.makePublishPlan(
            previous: .failed(.init(status: .secureFieldUnreadable, bucket: .unknown)),
            accountFailed: .failed(.init(status: .secureFieldPresent, bucket: .unknown))
        )
        precondition(secPresentWins == .init(receipt: .init(status: .secureFieldPresent, bucket: .unknown), previousStepPNG: nil, accountStepFailedPNG: nil))
        let secUnreadableBeatsTooLarge = RehearsalFailureScreenshots.makePublishPlan(
            previous: .failed(.init(status: .secureFieldUnreadable, bucket: .unknown)),
            accountFailed: .failed(.init(status: .pngTooLarge, bucket: .gt8m))
        )
        precondition(secUnreadableBeatsTooLarge == .init(receipt: .init(status: .secureFieldUnreadable, bucket: .unknown), previousStepPNG: nil, accountStepFailedPNG: nil))
        let failedShotBeatsPrev = RehearsalFailureScreenshots.makePublishPlan(
            previous: .failed(.init(status: .pngEmpty, bucket: .lt256k)),
            accountFailed: .failed(.init(status: .pngTooLarge, bucket: .gt8m))
        )
        precondition(failedShotBeatsPrev == .init(receipt: .init(status: .pngTooLarge, bucket: .gt8m), previousStepPNG: nil, accountStepFailedPNG: nil))
        let prevFailureWhenCurrentOK = RehearsalFailureScreenshots.makePublishPlan(
            previous: .failed(.init(status: .pngSignature, bucket: .k256To1m)),
            accountFailed: .captured(validPNG)
        )
        precondition(prevFailureWhenCurrentOK == .init(receipt: .init(status: .pngSignature, bucket: .k256To1m), previousStepPNG: nil, accountStepFailedPNG: nil))
        let missingPrevIsCaptureNil = RehearsalFailureScreenshots.makePublishPlan(
            previous: nil,
            accountFailed: .captured(validPNG)
        )
        precondition(missingPrevIsCaptureNil == .init(receipt: .init(status: .captureNil, bucket: .unknown), previousStepPNG: nil, accountStepFailedPNG: nil))

        // Atomic disk publishing + stale PNG cleanup + `publication_unverified unknown` on incomplete write.
        let fm = FileManager.default
        let screensTmpDir = fm.temporaryDirectory.appendingPathComponent("rehearsal-screens-test-\(UUID().uuidString)", isDirectory: true)
        defer { try? fm.removeItem(at: screensTmpDir) }
        let bothReadySmall = RehearsalFailureScreenshots.makePublishPlan(previous: .captured(validPNG), accountFailed: .captured(midPNG))
        precondition(RehearsalFailureScreenshots.publish(plan: bothReadySmall, toDirectory: screensTmpDir.path) == .init(status: .ready, bucket: .k256To1m))
        precondition((try? String(contentsOf: screensTmpDir.appendingPathComponent("screens.status"), encoding: .utf8)) == "ready 256k-1m\n")
        precondition((try? Data(contentsOf: screensTmpDir.appendingPathComponent("previous_step.png"))) == validPNG)
        precondition((try? Data(contentsOf: screensTmpDir.appendingPathComponent("account_step_failed.png"))) == midPNG)

        // Publishing a non-ready plan into the same dir must remove stale PNGs and leave ONLY `screens.status`.
        precondition(RehearsalFailureScreenshots.publish(plan: failedShotBeatsPrev, toDirectory: screensTmpDir.path) == .init(status: .pngTooLarge, bucket: .gt8m))
        precondition((try? String(contentsOf: screensTmpDir.appendingPathComponent("screens.status"), encoding: .utf8)) == "png_too_large gt8m\n")
        precondition(!fm.fileExists(atPath: screensTmpDir.appendingPathComponent("previous_step.png").path))
        precondition(!fm.fileExists(atPath: screensTmpDir.appendingPathComponent("account_step_failed.png").path))

        // Unverified PNG write must leave zero PNGs and emit `publication_unverified unknown\n` (never `capture_nil`).
        let incompleteReadyPlan = RehearsalFailureScreenshots.PublishPlan(
            receipt: .init(status: .ready, bucket: .lt256k),
            previousStepPNG: nil,
            accountStepFailedPNG: validPNG
        )
        precondition(RehearsalFailureScreenshots.publish(plan: incompleteReadyPlan, toDirectory: screensTmpDir.path) == .init(status: .publicationUnverified, bucket: .unknown))
        precondition((try? String(contentsOf: screensTmpDir.appendingPathComponent("screens.status"), encoding: .utf8)) == "publication_unverified unknown\n")
        precondition(!fm.fileExists(atPath: screensTmpDir.appendingPathComponent("previous_step.png").path))
        precondition(!fm.fileExists(atPath: screensTmpDir.appendingPathComponent("account_step_failed.png").path))

        // Publishing into a regular file path (not a directory) fails cleanly without status/PNGs/stdout.
        let blockingFile = screensTmpDir.appendingPathComponent("not-a-dir")
        try? Data("x".utf8).write(to: blockingFile)
        precondition(RehearsalFailureScreenshots.publish(plan: bothReadySmall, toDirectory: blockingFile.path) == nil)

        // 15. Primary home-composer predicates (`homeComposer`, `matchesKnownHomeComposerPlaceholder`,
        //     `isHomeComposerEmpty`) and pure `selectHomeComposer` state machine (ready, absent ->
        //     fallback allowed, noProject/loadError/ambiguous/notReady/sendNotDisabled -> fail closed
        //     without fallback, and mid-poll aborts).
        for ok in [
            "Tell the agent what you want…",
            "和 Agent 聊点什么…",
            "Tell the agent what you want, or hold to talk",
            "和 Agent 聊点什么，或按住说话",
        ] {
            checkLabel(P.homeComposer, label: ok, placeholder: "", expected: true, context: "home-composer-label")
            checkLabel(P.homeComposer, label: "", placeholder: ok, expected: true, context: "home-composer-placeholder")
            precondition(P.matchesKnownHomeComposerPlaceholder(ok), "expected known home placeholder: \(ok)")
            precondition(P.isHomeComposerEmpty(rawValue: ok, readAXPlaceholder: { nil }), "expected empty for known home placeholder: \(ok)")
        }
        for bad in [
            "Message, or hold to talk",
            "Type a message…",
            "Type to queue while the agent works…",
            "Describe what you want the agent to do…",
            "Message Vibey, or hold to talk",
            "Tell the agent what you want",
            "Hello! Please reply with the code rehearsal-12345678.",
        ] {
            checkLabel(P.homeComposer, label: bad, placeholder: "", expected: false, context: "home-composer-reject-label")
            checkLabel(P.homeComposer, label: "", placeholder: bad, expected: false, context: "home-composer-reject-placeholder")
            precondition(!P.matchesKnownHomeComposerPlaceholder(bad), "unexpected home placeholder match: \(bad)")
            precondition(!P.isHomeComposerEmpty(rawValue: bad, readAXPlaceholder: { nil }), "unexpected empty for: \(bad)")
        }
        precondition(P.isHomeComposerEmpty(rawValue: nil, readAXPlaceholder: { nil }))
        precondition(P.isHomeComposerEmpty(rawValue: "", readAXPlaceholder: { nil }))
        precondition(P.isHomeComposerEmpty(rawValue: "\n\u{200B} ", readAXPlaceholder: { nil }))
        precondition(P.isHomeComposerEmpty(rawValue: "custom-placeholder", readAXPlaceholder: { "custom-placeholder" }))
        precondition(!P.isHomeComposerEmpty(rawValue: 42, readAXPlaceholder: { "42" }))

        struct StubHomeBox: Equatable {
            let id: Int
            let enabled: Bool
            let empty: Bool
        }
        let readyBox = StubHomeBox(id: 1, enabled: true, empty: true)
        let disabledBox = StubHomeBox(id: 2, enabled: false, empty: true)
        let dirtyBox = StubHomeBox(id: 3, enabled: true, empty: false)

        func runHomeSelector(
            shouldContinue: () -> Bool = { true },
            sheetOpen: Bool = false,
            composers: [StubHomeBox] = [readyBox],
            noProject: Bool = false,
            loadError: Bool = false,
            sendDisabled: Bool? = true
        ) -> P.HomeComposerInspectionOutcome<StubHomeBox> {
            P.selectHomeComposer(
                shouldContinue: shouldContinue,
                hasOpenNewSessionSheet: { sheetOpen },
                loadHomeComposers: { composers },
                hasNoProjectBanner: { noProject },
                hasErrorBanner: { loadError },
                isComposerEnabled: { $0.enabled },
                isComposerEmpty: { $0.empty },
                isHomeSendDisabledWhileEmpty: { sendDisabled }
            )
        }
        precondition(runHomeSelector() == .ready(readyBox))
        // Absent (0 home composers) or existing NewSessionSheet -> `.absent` (permits fallback `+`).
        precondition(runHomeSelector(composers: []) == .absent)
        precondition(runHomeSelector(composers: [], noProject: true, loadError: true) == .absent)
        precondition(runHomeSelector(sheetOpen: true, composers: [readyBox]) == .absent)
        // Once >= 1 home composer exists, every failure stays on `home_composer` (never `.absent`).
        precondition(runHomeSelector(composers: [readyBox], noProject: true) == .noProject)
        precondition(runHomeSelector(composers: [readyBox], loadError: true) == .loadError)
        precondition(runHomeSelector(composers: [readyBox, disabledBox]) == .ambiguous(matchCount: 2))
        precondition(runHomeSelector(composers: [disabledBox]) == .notReady)
        precondition(runHomeSelector(composers: [dirtyBox]) == .notReady)
        precondition(runHomeSelector(composers: [readyBox], sendDisabled: false) == .sendNotDisabled)
        precondition(runHomeSelector(composers: [readyBox], sendDisabled: nil) == .aborted)
        precondition(runHomeSelector(shouldContinue: { false }) == .aborted)
        do {
            var keep = true
            var sendChecks = 0
            let abortedMid = P.selectHomeComposer(
                shouldContinue: { keep },
                hasOpenNewSessionSheet: { false },
                loadHomeComposers: { [readyBox] },
                hasNoProjectBanner: { false },
                hasErrorBanner: { false },
                isComposerEnabled: { _ in keep = false; return true },
                isComposerEmpty: { _ in true },
                isHomeSendDisabledWhileEmpty: { sendChecks += 1; return true }
            )
            precondition(abortedMid == .aborted && sendChecks == 0)
        }

        // 16. Home card predicates (`homeSetupTitleLabel`, `homeTipsRegionLabel`, `homeTipsHideLabel`),
        //     layout-stability helper (`areFramesStable`), and `send_message not_hittable` diagnostic helpers.
        for ok in ["Get started", "开始使用"] {
            checkLabel(P.homeSetupTitleLabel, label: ok, expected: true, context: "home-setup-title")
        }
        checkLabel(P.homeSetupTitleLabel, label: "Get started now", expected: false, context: "home-setup-title-reject")
        for ok in ["Tip of the day", "每日小技巧"] {
            checkLabel(P.homeTipsRegionLabel, label: ok, expected: true, context: "home-tips-region")
        }
        for ok in ["Hide for today", "今天不再显示"] {
            checkLabel(P.homeTipsHideLabel, label: ok, expected: true, context: "home-tips-hide")
        }
        let rectA = P.GeometryRect(minX: 16, minY: 680, width: 408, height: 96)
        let rectNear = P.GeometryRect(minX: 16.5, minY: 681.0, width: 407.5, height: 95.5)
        let rectShifted = P.GeometryRect(minX: 16, minY: 720, width: 408, height: 96)
        let rectInvalid = P.GeometryRect(minX: 0, minY: 0, width: 0, height: 96)
        precondition(P.areFramesStable(rectA, rectNear))
        precondition(!P.areFramesStable(rectA, rectShifted))
        precondition(!P.areFramesStable(nil, rectA))
        precondition(!P.areFramesStable(rectA, rectInvalid))

        precondition(RehearsalSendComposerCount.classify(nil) == .unknown)
        precondition(RehearsalSendComposerCount.classify(-1) == .unknown)
        precondition(RehearsalSendComposerCount.classify(0) == .zero)
        precondition(RehearsalSendComposerCount.classify(1) == .one)
        precondition(RehearsalSendComposerCount.classify(2) == .ambiguous)
        precondition(RehearsalSendComposerCount.classify(9) == .ambiguous)

        precondition(RehearsalSendNotHittableStage.composerInspect.target == .composer)
        precondition(RehearsalSendNotHittableStage.composerTap.target == .composer)
        precondition(RehearsalSendNotHittableStage.composerDraft.target == .composer)
        precondition(RehearsalSendNotHittableStage.sendTap.target == .sendButton)

        precondition(RehearsalSendNotHittableDiagnostic.framesIntersect(
            ax: 16, ay: 680, aw: 408, ah: 96,
            bx: 0, by: 620, bw: 440, bh: 336
        ) == .true)
        precondition(RehearsalSendNotHittableDiagnostic.framesIntersect(
            ax: 16, ay: 500, aw: 408, ah: 96,
            bx: 0, by: 620, bw: 440, bh: 336
        ) == .false)
        precondition(RehearsalSendNotHittableDiagnostic.framesIntersect(
            ax: 16, ay: 500, aw: 0, ah: 96,
            bx: 0, by: 620, bw: 440, bh: 336
        ) == .unknown)
        precondition(RehearsalSendNotHittableDiagnostic.frameScrollNeeded(
            elementMinY: 880, elementHeight: 96, windowMinY: 0, windowHeight: 956
        ) == .true)
        precondition(RehearsalSendNotHittableDiagnostic.frameScrollNeeded(
            elementMinY: 700, elementHeight: 96, windowMinY: 0, windowHeight: 956
        ) == .false)
        precondition(RehearsalSendNotHittableDiagnostic.frameScrollNeeded(
            elementMinY: 700, elementHeight: 0, windowMinY: 0, windowHeight: 956
        ) == .unknown)

        // 17. Pure `allowsSendCoordinateFallback` gate: permits ONE center-coordinate Send tap ONLY
        //     when `send_tap` proves `exists=true`, `hittable=false`, `enabled=true`, `in_window=true`,
        //     `covered_by_keyboard=false`, `covered_by_tabbar=false`, `covered_by_cards=false`, and
        //     every underlying reading is strictly `.known`.
        func makeSendFallbackDiag(
            stage: RehearsalSendNotHittableStage = .sendTap,
            exists: RehearsalTriState = .true,
            hittable: RehearsalTriState = .false,
            enabled: RehearsalTriState = .true,
            inWindow: RehearsalTriState = .true,
            inViewport: RehearsalTriState = .true,
            keyboardUp: RehearsalTriState = .true,
            coveredByKeyboard: RehearsalTriState = .false,
            coveredByTabbar: RehearsalTriState = .false,
            coveredByCards: RehearsalTriState = .false,
            homeCardsPresent: RehearsalTriState = .true,
            unknownReasons: RehearsalSendNotHittableUnknownReasons? = nil
        ) -> RehearsalSendNotHittableDiagnostic {
            RehearsalSendNotHittableDiagnostic(
                stage: stage,
                exists: exists,
                hittable: hittable,
                enabled: enabled,
                inWindow: inWindow,
                inViewport: inViewport,
                keyboardUp: keyboardUp,
                coveredByKeyboard: coveredByKeyboard,
                coveredByTabbar: coveredByTabbar,
                coveredByCards: coveredByCards,
                composerCount: .unknown,
                homeCardsPresent: homeCardsPresent,
                scrollNeeded: .false,
                unknownReasons: unknownReasons
            )
        }
        precondition(makeSendFallbackDiag().allowsSendCoordinateFallback)
        precondition(makeSendFallbackDiag(keyboardUp: .false, homeCardsPresent: .false).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(stage: .composerTap).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(exists: .false).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(exists: .unknown).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(hittable: .true).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(hittable: .unknown).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(enabled: .false).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(enabled: .unknown).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(inWindow: .false).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(inWindow: .unknown).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(inViewport: .false).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(inViewport: .unknown).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(keyboardUp: .unknown).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(coveredByKeyboard: .true).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(coveredByKeyboard: .unknown).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(coveredByTabbar: .true).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(coveredByTabbar: .unknown).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(coveredByCards: .true).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(coveredByCards: .unknown).allowsSendCoordinateFallback)
        precondition(!makeSendFallbackDiag(homeCardsPresent: .unknown).allowsSendCoordinateFallback)
        // Even if boolean values look right, any non-`.known` provenance reason MUST reject fallback.
        for badReason in [
            RehearsalAccountFieldReason.budgetExhausted,
            .lateIssue,
            .queryError,
            .notAttempted,
        ] {
            let poisoned = RehearsalSendNotHittableUnknownReasons(
                exists: .known,
                hittable: .known,
                enabled: .known,
                inWindow: .known,
                inViewport: .known,
                keyboardUp: .known,
                coveredByKeyboard: badReason,
                coveredByTabbar: .known,
                coveredByCards: .known,
                composerCount: .notAttempted,
                homeCardsPresent: .known,
                scrollNeeded: .known
            )
            precondition(!makeSendFallbackDiag(unknownReasons: poisoned).allowsSendCoordinateFallback)
            let poisonedViewport = RehearsalSendNotHittableUnknownReasons(
                exists: .known,
                hittable: .known,
                enabled: .known,
                inWindow: .known,
                inViewport: badReason,
                keyboardUp: .known,
                coveredByKeyboard: .known,
                coveredByTabbar: .known,
                coveredByCards: .known,
                composerCount: .notAttempted,
                homeCardsPresent: .known,
                scrollNeeded: .known
            )
            precondition(!makeSendFallbackDiag(unknownReasons: poisonedViewport).allowsSendCoordinateFallback)
        }

        // 17b. Real incident regression fixture (run 48834872634 / QuickPath intro panel at y≈609):
        //      window 440x956, Send button (379, 596, 36, 37) [center (397, 615), maxY=633],
        //      WebView visible viewport bottom at y=609. Must ALWAYS report `in_viewport=false`,
        //      `covered_by_keyboard=true`, and REJECT coordinate tap even when `app.keyboards`
        //      frame misses the intro panel or is unreadable or `keyboardUp == .false`.
        let incInViewport = RehearsalSendNotHittableDiagnostic.frameContainedInViewport(
            elementMinX: 379, elementMinY: 596, elementWidth: 36, elementHeight: 37,
            viewportMinX: 0, viewportMinY: 0, viewportWidth: 440, viewportHeight: 609
        )
        precondition(incInViewport == .false)
        // Case A: keyboard frame directly overlaps (0, 609, 440, 347) + WebView bottom 609
        let incCoveredDirect = RehearsalSendNotHittableDiagnostic.isCoveredByKeyboard(
            elementMinX: 379, elementMinY: 596, elementWidth: 36, elementHeight: 37,
            keyboardUp: .true,
            keyboardMinX: 0, keyboardMinY: 609, keyboardWidth: 440, keyboardHeight: 347,
            viewportMinY: 0, viewportHeight: 609,
            windowMinY: 0, windowHeight: 956
        )
        precondition(incCoveredDirect == .true)
        // Case B: keyboard frame misses QuickPath intro panel (y=660) while WebView bottom is 609
        let incCoveredByViewport = RehearsalSendNotHittableDiagnostic.isCoveredByKeyboard(
            elementMinX: 379, elementMinY: 596, elementWidth: 36, elementHeight: 37,
            keyboardUp: .true,
            keyboardMinX: 0, keyboardMinY: 660, keyboardWidth: 440, keyboardHeight: 296,
            viewportMinY: 0, viewportHeight: 609,
            windowMinY: 0, windowHeight: 956
        )
        precondition(incCoveredByViewport == .true)
        // Case C: keyboard frame unreadable (`nil`) while WebView bottom is 609
        let incCoveredNilKb = RehearsalSendNotHittableDiagnostic.isCoveredByKeyboard(
            elementMinX: 379, elementMinY: 596, elementWidth: 36, elementHeight: 37,
            keyboardUp: .true,
            keyboardMinX: nil, keyboardMinY: nil, keyboardWidth: nil, keyboardHeight: nil,
            viewportMinY: 0, viewportHeight: 609,
            windowMinY: 0, windowHeight: 956
        )
        precondition(incCoveredNilKb == .true)
        // Case D: QuickPath intro panel hides `app.keyboards` (`keyboardUp == .false`), WebView shrunk by 347pt (>= 100pt)
        let incCoveredHiddenKb = RehearsalSendNotHittableDiagnostic.isCoveredByKeyboard(
            elementMinX: 379, elementMinY: 596, elementWidth: 36, elementHeight: 37,
            keyboardUp: .false,
            keyboardMinX: nil, keyboardMinY: nil, keyboardWidth: nil, keyboardHeight: nil,
            viewportMinY: 0, viewportHeight: 609,
            windowMinY: 0, windowHeight: 956
        )
        precondition(incCoveredHiddenKb == .true)
        let incDiag = makeSendFallbackDiag(
            inWindow: .true,
            inViewport: incInViewport,
            keyboardUp: .true,
            coveredByKeyboard: incCoveredByViewport
        )
        precondition(!incDiag.allowsSendCoordinateFallback)
        // Genuine unobstructed Send button at (379, 540, 36, 37) [maxY=577 <= 609] -> allowed!
        let clearInViewport = RehearsalSendNotHittableDiagnostic.frameContainedInViewport(
            elementMinX: 379, elementMinY: 540, elementWidth: 36, elementHeight: 37,
            viewportMinX: 0, viewportMinY: 0, viewportWidth: 440, viewportHeight: 609
        )
        let clearCovered = RehearsalSendNotHittableDiagnostic.isCoveredByKeyboard(
            elementMinX: 379, elementMinY: 540, elementWidth: 36, elementHeight: 37,
            keyboardUp: .true,
            keyboardMinX: 0, keyboardMinY: 609, keyboardWidth: 440, keyboardHeight: 347,
            viewportMinY: 0, viewportHeight: 609,
            windowMinY: 0, windowHeight: 956
        )
        precondition(clearInViewport == .true && clearCovered == .false)
        precondition(makeSendFallbackDiag(inViewport: clearInViewport, coveredByKeyboard: clearCovered).allowsSendCoordinateFallback)
        // Unreadable kbFrame with unobstructed button while keyboard is up -> conservative `.unknown` (rejects fallback).
        let conservativeUnknown = RehearsalSendNotHittableDiagnostic.isCoveredByKeyboard(
            elementMinX: 379, elementMinY: 540, elementWidth: 36, elementHeight: 37,
            keyboardUp: .true,
            keyboardMinX: nil, keyboardMinY: nil, keyboardWidth: nil, keyboardHeight: nil,
            viewportMinY: 0, viewportHeight: 609,
            windowMinY: 0, windowHeight: 956
        )
        precondition(conservativeUnknown == .unknown)
        precondition(!makeSendFallbackDiag(inViewport: .true, coveredByKeyboard: conservativeUnknown).allowsSendCoordinateFallback)

        // 18. Send failure screenshot pair publishing (`send_before_tap.png` + `send_after_tap.png`),
        //     stale cross-pair cleanup, rounded frame-equality helper, and `RehearsalSendTapMetric` bounds.
        let sendPairDir = fm.temporaryDirectory.appendingPathComponent("rehearsal-send-screens-\(UUID().uuidString)", isDirectory: true)
        defer { try? fm.removeItem(at: sendPairDir) }
        precondition(RehearsalFailureScreenshots.publish(plan: bothReadySmall, toDirectory: sendPairDir.path, pair: .account) == .init(status: .ready, bucket: .k256To1m))
        precondition(fm.fileExists(atPath: sendPairDir.appendingPathComponent("previous_step.png").path))
        // Publishing `.send` pair into the same dir must remove account PNGs and write ONLY send PNGs.
        precondition(RehearsalFailureScreenshots.publish(plan: bothReadySmall, toDirectory: sendPairDir.path, pair: .send) == .init(status: .ready, bucket: .k256To1m))
        precondition(!fm.fileExists(atPath: sendPairDir.appendingPathComponent("previous_step.png").path))
        precondition(!fm.fileExists(atPath: sendPairDir.appendingPathComponent("account_step_failed.png").path))
        precondition((try? Data(contentsOf: sendPairDir.appendingPathComponent("send_before_tap.png"))) == validPNG)
        precondition((try? Data(contentsOf: sendPairDir.appendingPathComponent("send_after_tap.png"))) == midPNG)

        precondition(P.areFramesEqualRounded(
            P.GeometryRect(minX: 376.2, minY: 527.8, width: 40.1, height: 39.9),
            P.GeometryRect(minX: 376.4, minY: 528.2, width: 39.8, height: 40.2)
        ))
        precondition(!P.areFramesEqualRounded(
            P.GeometryRect(minX: 376.0, minY: 528.0, width: 40.0, height: 40.0),
            P.GeometryRect(minX: 376.0, minY: 530.0, width: 40.0, height: 40.0)
        ))
        precondition(RehearsalSendTapMetric.rounded(0.0) == .pt(0))
        precondition(RehearsalSendTapMetric.rounded(2000.0) == .pt(2000))
        precondition(RehearsalSendTapMetric.rounded(2000.6) == .unknown)
        precondition(RehearsalSendTapMetric.rounded(-0.6) == .unknown)
        precondition(RehearsalSendTapMetric.rounded(.nan) == .unknown)

        print("bilingual-predicates=ok")
    }
}
