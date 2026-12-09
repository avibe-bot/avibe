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
        // 1. Center `+` ("New" / "新建") label + tight vertical/horizontal tab-bar geometry
        for ok in ["New", "新建"] {
            checkLabel(P.newSessionCenterLabel, label: ok, expected: true, context: "center-new")
        }
        for bad in ["New project", "新项目", "New chat", "新建会话", "Close", "New "] {
            checkLabel(P.newSessionCenterLabel, label: bad, expected: false, context: "center-new-reject")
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

        // 10. Geometry center `+` selection (width 390, width 440, nonzero-origin iPad window,
        //     high ProjectPicker New excluded, size/zone boundaries, multiple targets fail closed,
        //     not-hittable separated from not-found, missing/ambiguous windows fail closed).
        let phone390 = P.GeometryWindowFrame(minX: 0, minY: 0, width: 390, height: 844)
        precondition(P.selectGeometryCenterPlus(
            windows: [phone390],
            buttons: [
                // ProjectPicker `New` chip high above the bottom tab bar
                P.GeometryButtonCandidate(minX: 171, minY: 540, width: 48, height: 48, isHittable: true),
                // Left/right tab controls
                P.GeometryButtonCandidate(minX: 16, minY: 762, width: 48, height: 48, isHittable: true),
                P.GeometryButtonCandidate(minX: 326, minY: 762, width: 48, height: 48, isHittable: true),
                // Real 48x48 center `+` button: midX=195 (0.50), midY=786 (0.931 >= 8/9)
                P.GeometryButtonCandidate(minX: 171, minY: 762, width: 48, height: 48, isHittable: true),
            ]
        ) == .picked(index: 3))

        let phone440 = P.GeometryWindowFrame(minX: 0, minY: 0, width: 440, height: 956)
        precondition(P.selectGeometryCenterPlus(
            windows: [phone440],
            buttons: [
                // High ProjectPicker `New` chip (centered horizontally, above 8/9 and wrong height)
                P.GeometryButtonCandidate(minX: 188, minY: 640, width: 64, height: 32, isHittable: true),
                // High 48x48 button just above y = 8/9 * 956 = 849.78pt (midY = 848)
                P.GeometryButtonCandidate(minX: 196, minY: 824, width: 48, height: 48, isHittable: true),
                // Real 48x48 center `+` button on iPhone 18 Pro: midX=220 (0.50), midY=898 (0.939)
                P.GeometryButtonCandidate(minX: 196, minY: 874, width: 48, height: 48, isHittable: true),
            ]
        ) == .picked(index: 2))

        // Nonzero-origin iPad window (e.g. Split View / Stage Manager): origin=(320, 64), size=(440, 900)
        // Exact y = 8/9 * 900 = 800pt relative -> midY = 64 + 800 = 864pt.
        let ipadSplit = P.GeometryWindowFrame(minX: 320, minY: 64, width: 440, height: 900)
        precondition(P.selectGeometryCenterPlus(
            windows: [ipadSplit],
            buttons: [
                // Origin-naive coordinate (would match origin (0,0) only) must be excluded!
                P.GeometryButtonCandidate(minX: 196, minY: 816, width: 48, height: 48, isHittable: true),
                // True center button inside nonzero-origin iPad window: midX=320+220, midY=64+840
                P.GeometryButtonCandidate(minX: 320 + 196, minY: 64 + 816, width: 48, height: 48, isHittable: true),
            ]
        ) == .picked(index: 1))
        // Exact rational boundaries on ipadSplit: width/height 40..56, relX in [0.4, 0.6], relY in [8/9, 1.0]
        precondition(P.matchesCenterPlusGeometry(
            buttonMinX: 320 + 176 - 20, buttonMinY: 64 + 800 - 20, buttonWidth: 40, buttonHeight: 40,
            windowMinX: 320, windowMinY: 64, windowWidth: 440, windowHeight: 900
        ))
        precondition(P.matchesCenterPlusGeometry(
            buttonMinX: 320 + 264 - 28, buttonMinY: 64 + 900 - 28, buttonWidth: 56, buttonHeight: 56,
            windowMinX: 320, windowMinY: 64, windowWidth: 440, windowHeight: 900
        ))
        precondition(!P.matchesCenterPlusGeometry(
            buttonMinX: 320 + 175.9 - 24, buttonMinY: 64 + 840 - 24, buttonWidth: 48, buttonHeight: 48,
            windowMinX: 320, windowMinY: 64, windowWidth: 440, windowHeight: 900
        ))
        precondition(!P.matchesCenterPlusGeometry(
            buttonMinX: 320 + 264.1 - 24, buttonMinY: 64 + 840 - 24, buttonWidth: 48, buttonHeight: 48,
            windowMinX: 320, windowMinY: 64, windowWidth: 440, windowHeight: 900
        ))
        precondition(!P.matchesCenterPlusGeometry(
            buttonMinX: 320 + 220 - 24, buttonMinY: 64 + 799.9 - 24, buttonWidth: 48, buttonHeight: 48,
            windowMinX: 320, windowMinY: 64, windowWidth: 440, windowHeight: 900
        ))
        precondition(!P.matchesCenterPlusGeometry(
            buttonMinX: 320 + 220 - 24, buttonMinY: 64 + 900.1 - 24, buttonWidth: 48, buttonHeight: 48,
            windowMinX: 320, windowMinY: 64, windowWidth: 440, windowHeight: 900
        ))
        precondition(!P.matchesCenterPlusGeometry(
            buttonMinX: 320 + 220 - 19.95, buttonMinY: 64 + 840 - 24, buttonWidth: 39.9, buttonHeight: 48,
            windowMinX: 320, windowMinY: 64, windowWidth: 440, windowHeight: 900
        ))
        precondition(!P.matchesCenterPlusGeometry(
            buttonMinX: 320 + 220 - 24, buttonMinY: 64 + 840 - 28.05, buttonWidth: 48, buttonHeight: 56.1,
            windowMinX: 320, windowMinY: 64, windowWidth: 440, windowHeight: 900
        ))

        // Multiple qualifying center targets MUST fail closed as ambiguous!
        precondition(P.selectGeometryCenterPlus(
            windows: [phone440],
            buttons: [
                P.GeometryButtonCandidate(minX: 196, minY: 874, width: 48, height: 48, isHittable: true),
                P.GeometryButtonCandidate(minX: 200, minY: 878, width: 44, height: 44, isHittable: true),
            ]
        ) == .ambiguous(hittableCount: 2))

        // Qualifying size+position but NOT hittable MUST be separated from notFound!
        precondition(P.selectGeometryCenterPlus(
            windows: [phone440],
            buttons: [
                P.GeometryButtonCandidate(minX: 196, minY: 874, width: 48, height: 48, isHittable: false),
            ]
        ) == .notHittable(positionedCount: 1))
        precondition(P.selectGeometryCenterPlus(
            windows: [phone440],
            buttons: [
                P.GeometryButtonCandidate(minX: 196, minY: 500, width: 48, height: 48, isHittable: true),
            ]
        ) == .notFound)

        // Missing or ambiguous app windows MUST fail closed!
        precondition(P.selectGeometryCenterPlus(
            windows: [],
            buttons: [P.GeometryButtonCandidate(minX: 196, minY: 874, width: 48, height: 48, isHittable: true)]
        ) == .invalidWindow)
        precondition(P.selectGeometryCenterPlus(
            windows: [phone440, ipadSplit],
            buttons: [P.GeometryButtonCandidate(minX: 196, minY: 874, width: 48, height: 48, isHittable: true)]
        ) == .invalidWindow)

        // 11. `open_conversation` diagnostic clamping, `landing_by` mapping, and presence guard.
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
            lookupPath: .geometry, centerTapped: true, sheetTitleSeen: true, sheetErrorSeen: false,
            noProjectSeen: false, lastUnmet: .sendElsewhere, plusTapReturned: .true,
            sheetReady: .false, backTappedFirst: false, landingBy: .composer
        )
        let failedLine = RehearsalRecordFormatter.formatRecord(
            step: .openConversation, result: .failed, ms: 16_800,
            detail: .newConversationUnavailable, openConversationDiagnostic: sampleDiag, issuesBefore: 1
        )
        precondition(failedLine.hasSuffix(
            " detail=new_conversation_unavailable nav_containers=9 inbox_items=1 workbench_links=1 new_in_bar=1 new_total=9 lookup_path=geometry center_tapped=true sheet_title_seen=true sheet_error_seen=false no_project_seen=false last_unmet=send_elsewhere plus_tap_returned=true sheet_ready=false back_tapped_first=false landing_by=composer issues_before=1"
        ), failedLine)
        for (res, det) in [(RehearsalResult.passed, RehearsalDetail.ok), (.failed, .testIssue), (.skipped, .afterFailure)] {
            let line = RehearsalRecordFormatter.formatRecord(
                step: .openConversation, result: res, ms: 10,
                detail: det, openConversationDiagnostic: sampleDiag, issuesBefore: 1
            )
            precondition(!line.contains("nav_containers=") && !line.contains("lookup_path="), line)
        }

        print("bilingual-predicates=ok")
    }
}
