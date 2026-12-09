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

        print("bilingual-predicates=ok")
    }
}
