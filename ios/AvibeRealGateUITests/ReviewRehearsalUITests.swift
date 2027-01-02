import CoreGraphics
import Foundation
import XCTest

// BEGIN REHEARSAL INSTANCE PREDICATES
/// Mechanically synced English/Chinese copy from `ui/src/i18n/{en,zh}.json` for remote instance
/// DOM surfaces observed during the App Store review rehearsal. Native/bundled iOS App surfaces
/// (launched under fixed `-AppleLanguages (en) -AppleLocale en_US`), SpringBoard alerts, and
/// external `avibe.bot` login/OAuth pages are intentionally excluded.
enum RehearsalInstanceCopy {
    // BEGIN REHEARSAL INSTANCE COPY
    static let navInbox = ["Inbox", "收件箱"] // i18n: nav.inbox
    static let navWorkbench = ["Workbench", "工作台"] // i18n: nav.workbench
    static let navCapabilities = ["Capabilities", "能力"] // i18n: nav.capabilities
    static let navApps = ["Apps", "Apps"] // i18n: nav.apps
    // Legacy Demo builds still render `appShell.newSession` as "New"/"新建" or "New chat"/"新建会话".
    static let newSessionCenter = ["New", "新建", "New chat", "新建会话", "New topic", "新建话题"] // i18n: appShell.newSession
    // Legacy Demo builds shared "New"/"新建" (and rendered Chinese "新项目"); only the modern project-only suffix ("New project", "新建项目") is excluded by name.
    static let projectPickerNew = ["New", "新建", "New project", "新建项目"] // i18n: projects.newProject
    static let newSessionTitle = ["New topic", "新建话题"] // i18n: newSession.title
    static let newSessionLoadError = ["Couldn't load projects — close and reopen to retry.", "项目加载失败，关掉重开可重试。"] // i18n: newSession.loadError
    static let newSessionCreateFailed = ["Couldn't start the topic. Please try again.", "话题创建失败，请重试。"] // i18n: newSession.createFailed
    static let noProjectForChat = ["No projects yet — add one before starting a chat", "还没有项目 — 先添加一个，再开始对话"] // i18n: workbench.home.noProjectForChat
    static let newSessionPlaceholder = ["Describe what you want the agent to do…", "描述你想让 agent 做什么…"] // i18n: newSession.placeholder
    static let composePlaceholder = ["Type a message…", "输入消息…"] // i18n: chat.compose.placeholder
    static let composePlaceholderBusy = ["Type to queue while the agent works…", "Agent 处理中，输入将排队…"] // i18n: chat.compose.placeholderBusy
    static let voiceComposerPlaceholder = ["Message, or hold to talk", "输入消息，或按住说话"] // i18n: voice.composer.placeholder
    static let homeInputPlaceholder = ["Tell the agent what you want…", "和 Agent 聊点什么…"] // i18n: workbench.home.inputPlaceholder
    static let voiceHomePlaceholder = ["Tell the agent what you want, or hold to talk", "和 Agent 聊点什么，或按住说话"] // i18n: voice.composer.homePlaceholder
    static let homeBotPlaceholder = ["Message {{name}}…", "和{{name}}说…"] // i18n: workbench.home.placeholder
    static let botConversationPlaceholder = ["Message {{name}}…", "给{{name}}发消息…"] // i18n: bots.conversation.placeholder
    static let voiceBotPlaceholder = ["Message {{name}}, or hold to talk", "给{{name}}发消息，或按住说话"] // i18n: voice.composer.botPlaceholder
    static let botConversationWorking = ["{{name}} is on it — you can keep talking…", "{{name}}正在忙，有话可以接着说…"] // i18n: bots.conversation.working
    static let composeSend = ["Send", "发送"] // i18n: chat.compose.send
    static let composeQueueSend = ["Send to queue", "排队发送"] // i18n: chat.compose.queueSend
    static let chatBack = ["Back", "返回"] // i18n: chat.back
    static let backToInbox = ["Back to Inbox", "回到收件箱"] // i18n: workbench.notifications.back
    static let onboardingBackToProviders = ["Back to providers", "返回供应商"] // i18n: onboarding.flow.backToProviders
    static let modelBackToProviders = ["Back to providers", "返回模型供应商列表"] // i18n: settings.models.sourceDetail.back
    static let switchBot = ["{{name}}, switch Bot", "{{name}}，切换伙伴"] // i18n: bots.switchBot
    static let sessionActions = ["Conversation actions", "对话操作"] // i18n: workbench.sessionActions
    static let composeAttach = ["Attach files", "添加附件"] // i18n: chat.compose.attach
    static let composeVoice = ["Voice input", "语音输入"] // i18n: chat.compose.voice
    static let composeStopRecording = ["Finish recording", "完成录音"] // i18n: chat.compose.stopRecording
    static let composeCancelRecording = ["Cancel recording", "取消录音"] // i18n: chat.compose.cancelRecording
    static let openMainBot = ["{{name}}: tap to open, hold to speak", "{{name}}：点一下打开对话，按住说话"] // i18n: appShell.openMainBot
    static let navNewChat = ["New topic", "新建话题"] // i18n: workbench.nav.newChat
    static let projectsTitle = ["Projects", "项目"] // i18n: projects.title
    static let navSettings = ["Settings", "设置"] // i18n: nav.settings
    static let traySettings = ["Settings…", "设置…"] // i18n: desktopBootstrap.tray.settings
    static let moreSettings = ["More Settings", "更多设置"] // i18n: appShell.moreSettings
    static let moreAccount = ["Account", "账号"] // i18n: more.account
    static let openMobileAccount = ["Account and Avibes", "账号与 Avibe"] // i18n: appShell.openMobileAccount
    static let appShellSignOut = ["Sign out", "退出登录"] // i18n: appShell.signOut
    static let accountMenuLabel = ["Account ({{email}})", "账号（{{email}}）"] // i18n: appShell.accountMenuLabel
    static let switchInstanceLabel = ["{{name}}, current instance. Switch instance", "{{name}}，当前实例。切换实例"] // i18n: appShell.switchInstanceLabel
    static let voiceConsentTitle = ["Turn on voice input?", "开启语音输入？"] // i18n: voice.consent.title
    static let homeSetupTitle = ["Get started", "开始使用"] // i18n: workbench.home.setup.title
    static let homeTipsLabel = ["Tip of the day", "每日小技巧"] // i18n: workbench.home.tips.label
    static let homeTipsHide = ["Hide for today", "今天不再显示"] // i18n: workbench.home.tips.hide
    // END REHEARSAL INSTANCE COPY
}

/// Pure-Foundation bilingual predicates compiled from `RehearsalInstanceCopy` (extractable for
/// standalone fixture tests without XCTest).
enum RehearsalInstancePredicates {
    private static func unique(_ values: [String]) -> [String] {
        var seen = Set<String>()
        return values.filter { seen.insert($0).inserted }
    }

    /// Wraps a literal substring in ICU `\Q...\E` so `NSPredicate`'s NFKC normalization never turns
    /// full-width punctuation (such as `（` / `）`) or regex metacharacters into active syntax.
    private static func quoteRegexLiteral(_ literal: String) -> String {
        guard !literal.isEmpty else { return "" }
        return "\\Q" + literal.replacingOccurrences(of: "\\E", with: "\\E\\\\E\\Q") + "\\E"
    }

    /// Compiles a verbatim i18next template into an anchored ICU regex pattern where every literal
    /// segment is quoted with `\Q...\E` and every `{{placeholder}}` requires >= 1 non-newline char.
    static func anchoredTemplatePattern(_ template: String) -> String {
        var result = "^"
        var index = template.startIndex
        while index < template.endIndex {
            guard let open = template.range(of: "{{", range: index..<template.endIndex),
                  let close = template.range(of: "}}", range: open.upperBound..<template.endIndex) else {
                result += quoteRegexLiteral(String(template[index..<template.endIndex]))
                break
            }
            if index < open.lowerBound {
                result += quoteRegexLiteral(String(template[index..<open.lowerBound]))
            }
            result += "[^\\r\\n]+"
            index = close.upperBound
        }
        result += "$"
        return result
    }

    /// `MobileChrome.tsx` (`badgeLabel` / `MobileNavLink`, lines 21, 50–56) renders an optional
    /// unread count (`1`–`99` or `99+`) before the label span, while some AX flattenings place the
    /// count after the label. Match the exact label or count prefix/suffix separated by whitespace.
    static func inboxTabPattern(for label: String) -> String {
        let quoted = quoteRegexLiteral(label)
        return "^(?:\(quoted)|\(quoted)\\s+[0-9]+\\+?|[0-9]+\\+?\\s+\(quoted))$"
    }

    static func exactLabel(_ labels: [String]) -> NSPredicate {
        NSPredicate(format: "label IN %@", unique(labels))
    }

    static func templateLabel(_ templates: [String]) -> NSPredicate {
        NSCompoundPredicate(orPredicateWithSubpredicates: unique(templates).map { template in
            NSPredicate(format: "label MATCHES %@", anchoredTemplatePattern(template))
        })
    }

    static func exactOrTemplateLabel(exact: [String], templates: [String]) -> NSPredicate {
        var predicates: [NSPredicate] = []
        let uniqueExact = unique(exact)
        if !uniqueExact.isEmpty {
            predicates.append(NSPredicate(format: "label IN %@", uniqueExact))
        }
        for template in unique(templates) {
            predicates.append(NSPredicate(format: "label MATCHES %@", anchoredTemplatePattern(template)))
        }
        return predicates.count == 1 ? predicates[0] : NSCompoundPredicate(orPredicateWithSubpredicates: predicates)
    }

    static func composer(exact: [String], templates: [String]) -> NSPredicate {
        var predicates: [NSPredicate] = []
        let uniqueExact = unique(exact)
        if !uniqueExact.isEmpty {
            predicates.append(NSPredicate(format: "label IN %@ OR placeholderValue IN %@", uniqueExact, uniqueExact))
        }
        for template in unique(templates) {
            let pattern = anchoredTemplatePattern(template)
            predicates.append(NSPredicate(format: "label MATCHES %@ OR placeholderValue MATCHES %@", pattern, pattern))
        }
        return predicates.count == 1 ? predicates[0] : NSCompoundPredicate(orPredicateWithSubpredicates: predicates)
    }

    static var inboxTabLabel: NSPredicate {
        NSCompoundPredicate(orPredicateWithSubpredicates: unique(RehearsalInstanceCopy.navInbox).map { label in
            NSPredicate(format: "label MATCHES %@", inboxTabPattern(for: label))
        })
    }

    static var workbenchNavLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.navWorkbench) }
    static var capabilitiesNavLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.navCapabilities) }
    static var appsNavLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.navApps) }
    /// Exact allowlist for all center `+` labels (legacy `"New"`/`"新建"` + renamed
    /// `"New chat"`/`"新建会话"`). Modern `projectPickerNew` labels (`"New project"`/`"新建项目"`) and
    /// legacy Chinese `"新项目"` are excluded by this exact allowlist; the legacy shared intersection
    /// (`"New"`/`"新建"`) is kept out of `newSessionCenterDedicatedNames` so it resolves only through
    /// the existing `semantic_nav` / `row_geometry` fallback.
    static var newSessionCenterLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.newSessionCenter) }

    /// Modern center-only chat button labels (`["New chat", "新建会话"]`), derived mechanically as
    /// `newSessionCenter \ projectPickerNew`. Used ONLY for `open_conversation`'s `lookup_path=name`
    /// direct button lookup inside WebView `buttons` (never `staticTexts`/dialogs and never
    /// `open_instance`'s read-only landing predicate).
    static var newSessionCenterDedicatedNames: [String] {
        unique(RehearsalInstanceCopy.newSessionCenter.filter { !RehearsalInstanceCopy.projectPickerNew.contains($0) })
    }

    /// Legacy shared center/project labels (`["New", "新建"]`), derived mechanically as
    /// `newSessionCenter ∩ projectPickerNew`. Used LIVE by `open_conversation` Path 1
    /// (`row_geometry`) so modern `"New chat"`/`"新建会话"` and project-only labels
    /// (`"New project"`/`"新建项目"`/`"新项目"`) never mix into legacy row matching or `new_total`.
    static var newSessionCenterLegacyLabel: NSPredicate {
        exactLabel(RehearsalInstanceCopy.newSessionCenter.filter { RehearsalInstanceCopy.projectPickerNew.contains($0) })
    }

    static var newSessionCenterDedicatedLabel: NSPredicate { exactLabel(newSessionCenterDedicatedNames) }
    static var openMainBotLabel: NSPredicate { templateLabel(RehearsalInstanceCopy.openMainBot) }
    static var newSessionTitleLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.newSessionTitle) }
    static var newSessionLoadErrorLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.newSessionLoadError) }
    static var newSessionCreateFailedLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.newSessionCreateFailed) }
    static var noProjectForChatLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.noProjectForChat) }
    static var sendButtonLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.composeSend) }
    static var chatBackLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.chatBack) }
    static var voiceConsentTitleLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.voiceConsentTitle) }
    static var homeSetupTitleLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.homeSetupTitle) }
    static var homeTipsRegionLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.homeTipsLabel) }
    static var homeTipsHideLabel: NSPredicate { exactLabel(RehearsalInstanceCopy.homeTipsHide) }

    /// Closed AX predicate verifying that a composer holds the exact expected draft before Send,
    /// without reading back or logging the element's value.
    static func exactDraftValue(_ draft: String) -> NSPredicate {
        NSPredicate(format: "value == %@", draft)
    }

    static var newSessionComposer: NSPredicate {
        composer(exact: RehearsalInstanceCopy.newSessionPlaceholder, templates: [])
    }

    static var chatComposerExactStrings: [String] {
        unique(
            RehearsalInstanceCopy.composePlaceholder
                + RehearsalInstanceCopy.composePlaceholderBusy
                + RehearsalInstanceCopy.voiceComposerPlaceholder
        )
    }

    static var chatComposerTemplateStrings: [String] {
        unique(
            RehearsalInstanceCopy.homeBotPlaceholder
                + RehearsalInstanceCopy.botConversationPlaceholder
                + RehearsalInstanceCopy.voiceBotPlaceholder
                + RehearsalInstanceCopy.botConversationWorking
        )
    }

    static var chatComposer: NSPredicate {
        composer(
            exact: chatComposerExactStrings,
            templates: chatComposerTemplateStrings
        )
    }

    /// Pure in-memory check whether an already-read composer value `String` matches one of
    /// `chatComposer`'s known exact placeholders or anchored dynamic templates (using the exact
    /// same `anchoredTemplatePattern` as `chatComposer`, without reading element label/placeholder).
    static func matchesKnownChatComposerPlaceholder(_ text: String) -> Bool {
        guard !text.isEmpty else { return false }
        if chatComposerExactStrings.contains(where: { text.utf8.elementsEqual($0.utf8) }) {
            return true
        }
        for template in chatComposerTemplateStrings {
            let pattern = anchoredTemplatePattern(template)
            if NSPredicate(format: "SELF MATCHES %@", pattern).evaluate(with: text) {
                return true
            }
        }
        return false
    }

    /// Pure in-memory case-insensitive containment matching `markerCount`'s `CONTAINS[c]` semantics.
    static func stringContainsCaseInsensitive(_ text: String, needle: String) -> Bool {
        guard !needle.isEmpty else { return false }
        return NSPredicate(format: "SELF CONTAINS[c] %@", needle).evaluate(with: text)
    }

    /// Narrow explicit zero-width scalar set treated as visually empty alongside
    /// `CharacterSet.whitespacesAndNewlines`. Intentionally excludes arbitrary Unicode format and
    /// control characters (e.g., U+0007, U+00AD, U+202E).
    private static let explicitZeroWidthScalars: Set<UInt32> = [
        0x200B, // ZERO WIDTH SPACE
        0x200C, // ZERO WIDTH NON-JOINER
        0x200D, // ZERO WIDTH JOINER
        0x2060, // WORD JOINER
        0xFEFF, // ZERO WIDTH NO-BREAK SPACE / BOM
    ]

    /// Pure in-memory check whether every Unicode scalar in `text` is either in
    /// `CharacterSet.whitespacesAndNewlines` or in the narrow explicit zero-width set
    /// (`U+200B`, `U+200C`, `U+200D`, `U+2060`, `U+FEFF`). Empty string returns `true`
    /// (contains no non-whitespace scalar); any visible or non-whitelisted scalar returns `false`.
    static func isWhitespaceOrZeroWidthOnly(_ text: String) -> Bool {
        let ws = CharacterSet.whitespacesAndNewlines
        return text.unicodeScalars.allSatisfy { scalar in
            ws.contains(scalar) || explicitZeroWidthScalars.contains(scalar.value)
        }
    }

    /// Pure classifier for `send_message`'s composer-cleared gate ONLY (leaves shared `isEmpty`
    /// untouched for other steps). Preserves existing `nil` / `""` / placeholder equality semantics
    /// while additionally accepting whitespace / newline / narrow explicit zero-width strings
    /// (`isWhitespaceOrZeroWidthOnly`). Compares the already-captured `rawValue` against a lazily
    /// read `placeholderValue: String?` in memory so `.value` is NEVER re-read. `readAXPlaceholder`
    /// is invoked ONLY when `rawValue` is a non-empty, non-whitespace `String`: `nil`, `""`, and
    /// whitespace-only return early, and non-`String` values (`NSNumber`, etc.) can never equal a
    /// `String?` placeholder under Foundation equality so they return `.notEmpty` without an extra
    /// AX read.
    static func classifySendComposerEmpty(
        rawValue: Any?,
        readAXPlaceholder: () -> String?
    ) -> RehearsalComposerEmptyBy {
        guard let rawValue else {
            return .nilValue
        }
        guard let str = rawValue as? String else {
            return .notEmpty
        }
        if str.isEmpty {
            return .empty
        }
        if isWhitespaceOrZeroWidthOnly(str) {
            return .whitespace
        }
        guard let placeholder = readAXPlaceholder(), !placeholder.isEmpty else {
            return .notEmpty
        }
        return str == placeholder ? .placeholder : .notEmpty
    }

    static var homeComposerExactStrings: [String] {
        unique(RehearsalInstanceCopy.homeInputPlaceholder + RehearsalInstanceCopy.voiceHomePlaceholder)
    }

    static var homeComposer: NSPredicate {
        composer(
            exact: homeComposerExactStrings,
            templates: []
        )
    }

    /// Pure in-memory check whether an already-read composer value matches one of `homeComposer`'s
    /// known exact placeholders (`workbench.home.inputPlaceholder` / `voice.composer.homePlaceholder`).
    static func matchesKnownHomeComposerPlaceholder(_ text: String) -> Bool {
        guard !text.isEmpty else { return false }
        return homeComposerExactStrings.contains(where: { text.utf8.elementsEqual($0.utf8) })
    }

    /// Pure in-memory emptiness check for the home inline composer before typing.
    /// Accepts `nil`, `""`, whitespace/zero-width-only text, exact AX `placeholderValue`, or exact
    /// known `homeComposer` placeholder strings (for WKWebView surfaces where placeholder text is
    /// exposed via `value` while `placeholderValue` is nil/empty).
    static func isHomeComposerEmpty(
        rawValue: Any?,
        readAXPlaceholder: () -> String?
    ) -> Bool {
        let base = classifySendComposerEmpty(rawValue: rawValue, readAXPlaceholder: readAXPlaceholder)
        if base.isEmpty { return true }
        guard let str = rawValue as? String else { return false }
        return matchesKnownHomeComposerPlaceholder(str)
    }

    enum HomeComposerInspectionOutcome<Element> {
        case ready(Element)
        case absent
        case noProject
        case loadError
        case ambiguous(matchCount: Int)
        case notReady
        case sendNotDisabled
        case aborted
    }

    /// Pure-Foundation selector for `open_conversation`'s primary home-composer path (used directly
    /// by BOTH live `inspectHomeComposer` and offline predicate fixtures):
    /// - Returns `.absent` when an existing `NewSessionSheet` is open or when zero home composers
    ///   match (the ONLY case allowed to fall back to the legacy `+` / `NewSessionSheet` path).
    /// - Once >= 1 home composer matches, fails closed on `noProject`, `loadError`, `ambiguous`,
    ///   `notReady` (disabled or non-empty), or `sendNotDisabled` without ever falling back to `+`.
    static func selectHomeComposer<Composer>(
        shouldContinue: () -> Bool = { true },
        hasOpenNewSessionSheet: () -> Bool,
        loadHomeComposers: () -> [Composer],
        hasNoProjectBanner: () -> Bool,
        hasErrorBanner: () -> Bool,
        isComposerEnabled: (Composer) -> Bool,
        isComposerEmpty: (Composer) -> Bool,
        isHomeSendDisabledWhileEmpty: () -> Bool?
    ) -> HomeComposerInspectionOutcome<Composer> {
        guard shouldContinue() else { return .aborted }
        let sheetOpen = hasOpenNewSessionSheet()
        guard shouldContinue() else { return .aborted }
        if sheetOpen { return .absent }

        let matches = loadHomeComposers()
        guard shouldContinue() else { return .aborted }
        if matches.isEmpty { return .absent }

        let noProject = hasNoProjectBanner()
        guard shouldContinue() else { return .aborted }
        if noProject { return .noProject }

        let hasError = hasErrorBanner()
        guard shouldContinue() else { return .aborted }
        if hasError { return .loadError }

        if matches.count > 1 { return .ambiguous(matchCount: matches.count) }
        let box = matches[0]

        let enabled = isComposerEnabled(box)
        guard shouldContinue() else { return .aborted }
        guard enabled else { return .notReady }

        let empty = isComposerEmpty(box)
        guard shouldContinue() else { return .aborted }
        guard empty else { return .notReady }

        guard let sendDisabled = isHomeSendDisabledWhileEmpty(), shouldContinue() else {
            return .aborted
        }
        guard sendDisabled else { return .sendNotDisabled }
        return .ready(box)
    }

    static var accountAvatarLabel: NSPredicate {
        exactOrTemplateLabel(
            exact: RehearsalInstanceCopy.openMobileAccount,
            templates: RehearsalInstanceCopy.accountMenuLabel
        )
    }

    static var switchInstanceLabel: NSPredicate {
        templateLabel(RehearsalInstanceCopy.switchInstanceLabel)
    }

    /// Validates that a flattened-`<nav>` fallback `New` candidate's vertical center (`candidateMidY`)
    /// lies strictly within the real `Inbox` tab's vertical bounds (`inboxMinY ... inboxMaxY`),
    /// rejecting controls hovering above the bottom tab bar (such as a ProjectPicker `New` chip
    /// 12pt above the bar) without extending ±24pt tolerance to `New`.
    static func isWithinTabVerticalBounds(
        candidateMidY: Double,
        inboxMinY: Double,
        inboxMaxY: Double
    ) -> Bool {
        candidateMidY.isFinite && inboxMinY.isFinite && inboxMaxY.isFinite
            && inboxMinY < inboxMaxY
            && candidateMidY >= inboxMinY
            && candidateMidY <= inboxMaxY
    }

    /// Validates that a tab-bar `New` candidate sits in the horizontal center slot: strictly right
    /// of `Inbox` (`candidateMidX > inboxMidX`) and, when bar horizontal bounds are valid, within
    /// the middle half (`0.25...0.75`, matching 50% for 2/4 tabs and 62.5% for 3 tabs).
    static func isCenterTabHorizontalPosition(
        candidateMidX: Double,
        inboxMidX: Double,
        barMinX: Double?,
        barWidth: Double?
    ) -> Bool {
        guard candidateMidX.isFinite, inboxMidX.isFinite, candidateMidX > inboxMidX else {
            return false
        }
        if let barMinX, let barWidth, barMinX.isFinite, barWidth.isFinite, barWidth > 0 {
            let relativeMidX = (candidateMidX - barMinX) / barWidth
            guard relativeMidX >= 0.25 && relativeMidX <= 0.75 else { return false }
        }
        return true
    }

    struct GeometryRect: Equatable {
        let minX: Double
        let minY: Double
        let width: Double
        let height: Double

        var isValid: Bool {
            minX.isFinite && minY.isFinite && width.isFinite && height.isFinite
                && width > 0 && height > 0
                && (minX + width).isFinite && (minY + height).isFinite
        }

        var midX: Double { minX + width / 2.0 }
        var midY: Double { minY + height / 2.0 }
    }

    /// Pure check whether two AX frames are both valid and match within `tolerancePt` on all four
    /// components (used to ensure async home cards finish shifting the composer before tapping).
    static func areFramesStable(
        _ previous: GeometryRect?,
        _ current: GeometryRect?,
        tolerancePt: Double = 1.0
    ) -> Bool {
        guard let previous, let current, previous.isValid, current.isValid,
              tolerancePt.isFinite, tolerancePt >= 0 else {
            return false
        }
        return abs(previous.minX - current.minX) <= tolerancePt
            && abs(previous.minY - current.minY) <= tolerancePt
            && abs(previous.width - current.width) <= tolerancePt
            && abs(previous.height - current.height) <= tolerancePt
    }

    /// Pure check whether two valid AX frames round to identical 1pt integer `(x, y, w, h)` values
    /// (used to verify the Send button frame has settled after keyboard layout reflow).
    static func areFramesEqualRounded(
        _ previous: GeometryRect?,
        _ current: GeometryRect?
    ) -> Bool {
        guard let previous, let current, previous.isValid, current.isValid else {
            return false
        }
        return previous.minX.rounded() == current.minX.rounded()
            && previous.minY.rounded() == current.minY.rounded()
            && previous.width.rounded() == current.width.rounded()
            && previous.height.rounded() == current.height.rounded()
    }

    /// Pure row-relative geometry matcher for a legacy bilingual `New`/`新建` button in the bottom
    /// tab bar (`open_conversation` Path 1 `row_geometry`; never used by `open_instance`'s
    /// read-only landing predicate). Restores the `#5146` primary criterion without any hard
    /// `40...56pt` size gate: requires valid rects, same horizontal row as `Inbox`
    /// (`|button.midY - inbox.midY| < inbox.height`), strictly right of `Workbench`, and strictly
    /// left of `Capabilities` when present.
    static func matchesRowNewGeometry(
        button: GeometryRect,
        inbox: GeometryRect,
        workbench: GeometryRect,
        capabilities: GeometryRect?
    ) -> Bool {
        guard button.isValid, inbox.isValid, workbench.isValid else { return false }
        guard abs(button.midY - inbox.midY) < inbox.height else { return false }
        guard button.midX > workbench.midX else { return false }
        if let capabilities {
            guard capabilities.isValid, button.midX < capabilities.midX else { return false }
        }
        return true
    }

    static func encodeDiagDimension(_ value: Double?) -> RehearsalDiagDimension {
        guard let value, value.isFinite, value > 0 else { return .unknown }
        let clamped = min(Double(RehearsalRecordFormatter.maxDiagMetric), max(0.0, value.rounded()))
        return .pt(Int(clamped))
    }

    /// Encodes `elementFrame` relative to the single chosen `reference` rect (the valid WebView
    /// frame when available, else the unique valid app window fallback):
    /// `x = round(((midX - reference.minX) / reference.width) * 100)` clamped to `0...999`,
    /// `y = round(((midY - reference.minY) / reference.height) * 100)` clamped to `0...999`,
    /// `w = round(width)` and `h = round(height)` clamped to `0...999`. Does NOT add scroll offset.
    static func encodeDiagFrame(_ elementFrame: GeometryRect?, in reference: GeometryRect?) -> RehearsalDiagFrame {
        guard let frame = elementFrame, frame.isValid,
              let reference, reference.isValid else {
            return .unknown
        }
        let relXPct = ((frame.midX - reference.minX) / reference.width) * 100.0
        let relYPct = ((frame.midY - reference.minY) / reference.height) * 100.0
        guard relXPct.isFinite, relYPct.isFinite else { return .unknown }
        let maxMetric = Double(RehearsalRecordFormatter.maxDiagMetric)
        let x = Int(min(maxMetric, max(0.0, relXPct.rounded())))
        let y = Int(min(maxMetric, max(0.0, relYPct.rounded())))
        let w = Int(min(maxMetric, max(0.0, frame.width.rounded())))
        let h = Int(min(maxMetric, max(0.0, frame.height.rounded())))
        return .rect(x: x, y: y, w: w, h: h)
    }

    /// Estimated bottom offset (pt) from the bottom edge of `WKWebView` to the center of
    /// `MobileChrome.NewSessionCenter` for a Face ID iPhone layout (does NOT guarantee full-screen
    /// framing or a 34pt bottom safe-area inset on every device/viewport; correctness still relies
    /// strictly on post-tap `NewSessionSheet` verification):
    /// - Example Face ID layout (`ios/Avibe/RootView.swift`, `NativeBridge.swift`,
    ///   `ui/src/index.css`, `ui/src/components/MobileChrome.tsx`): with ~34pt bottom safe-area
    ///   inset under `viewport-fit=cover`, `--mobile-nav-pad-bottom` is ~30pt, and `NewSessionCenter`
    ///   (`size-12` = 48pt, `-translate-y-1` = 4pt up, `items-end`) has its estimated center at
    ///   `30 + 4 + 24 = 58pt` above the WebView bottom (`dy = (H - 58) / H`, e.g. `~0.9393` at
    ///   `H=956`, `~0.9319` at `H=852`).
    static let mobileTabBarCenterBottomOffsetPt: Double = 58.0
    static let minimumCoordinateWebHeightPt: Double = 120.0

    static func mobileTabBarCenterNormalizedY(webHeight: Double) -> Double? {
        guard webHeight.isFinite, webHeight >= minimumCoordinateWebHeightPt else { return nil }
        let dy = (webHeight - mobileTabBarCenterBottomOffsetPt) / webHeight
        guard dy.isFinite, dy > 0.5, dy < 1.0 else { return nil }
        return dy
    }

    enum CoordinateTapGuardDecision: Equatable {
        case tap(normalizedY: Double)
        case webFrameInvalid
        case doNotTap
        case aborted
    }

    /// Evaluates the strict safety preconditions for `open_conversation`'s bounded third-path
    /// `coordinate` fallback inside the existing 15s lookup deadline. Requires a prior proven
    /// Workbench/member landing, a valid hittable WebView frame, NO login/welcome/consent/error/
    /// no-project page, NO already-open dialog or NewSessionSheet, NO Owner/Main-Bot center button,
    /// and positive lightweight proof that we are still on Workbench (without requiring center `New`).
    static func evaluateCoordinateTapGuard(
        priorLandingIsWorkbench: Bool,
        shouldContinue: () -> Bool = { true },
        isWebReady: () -> Bool,
        loadWebFrame: () -> GeometryRect?,
        isBlockedOrAuthScreen: () -> Bool,
        hasExistingSheetOrDialog: () -> Bool,
        hasMainBotCenterButton: () -> Bool,
        hasWorkbenchEvidence: () -> Bool
    ) -> CoordinateTapGuardDecision {
        guard priorLandingIsWorkbench else { return .doNotTap }
        guard shouldContinue() else { return .aborted }
        let webReady = isWebReady()
        guard shouldContinue() else { return .aborted }
        let webRect = loadWebFrame()
        guard shouldContinue() else { return .aborted }
        guard let webRect, webRect.isValid,
              let normalizedY = mobileTabBarCenterNormalizedY(webHeight: webRect.height) else {
            return .webFrameInvalid
        }
        guard webReady else { return .doNotTap }
        let blocked = isBlockedOrAuthScreen()
        guard shouldContinue() else { return .aborted }
        guard !blocked else { return .doNotTap }
        let sheetPresent = hasExistingSheetOrDialog()
        guard shouldContinue() else { return .aborted }
        guard !sheetPresent else { return .doNotTap }
        let isMainBot = hasMainBotCenterButton()
        guard shouldContinue() else { return .aborted }
        guard !isMainBot else { return .doNotTap }
        let onWorkbench = hasWorkbenchEvidence()
        guard shouldContinue() else { return .aborted }
        guard onWorkbench else { return .doNotTap }
        return .tap(normalizedY: normalizedY)
    }

    enum NameDirectSelectionResult<Element> {
        case picked(Element)
        case absent
        case ambiguous(matchCount: Int)
        case notHittable
        case aborted
    }

    /// Shared dedicated-name direct selector for `open_conversation` Path 0 (used directly by BOTH
    /// live `locateOpenConversationCenterNewButton` and offline predicate fixtures; never used by
    /// read-only `open_instance`). Scoped strictly to WebView buttons matching
    /// `newSessionCenterDedicatedLabel` (`"New chat"` / `"新建会话"`):
    /// - `count == 0` -> `.absent` (only case allowed to proceed to legacy `row_geometry`).
    /// - `count > 1` -> fails closed as `.ambiguous` (never falls through to legacy; a second
    ///   non-hittable button never makes the first look unique).
    /// - `count == 1` & non-hittable -> fails closed as `.notHittable` (never falls through).
    /// - `count == 1` & hittable -> `.picked(candidate)`.
    static func selectUniqueDedicatedNewChatButton<Button>(
        shouldContinue: () -> Bool = { true },
        loadDedicatedButtons: () -> [Button],
        isButtonHittable: (Button) -> Bool
    ) -> NameDirectSelectionResult<Button> {
        guard shouldContinue() else { return .aborted }
        let matches = loadDedicatedButtons()
        guard shouldContinue() else { return .aborted }
        if matches.isEmpty { return .absent }
        if matches.count > 1 { return .ambiguous(matchCount: matches.count) }
        let candidate = matches[0]
        let ready = isButtonHittable(candidate)
        guard shouldContinue() else { return .aborted }
        return ready ? .picked(candidate) : .notHittable
    }

    struct RowGeometrySnapshot: Equatable {
        let windowCount: Int?
        let windowValidCount: Int?
        let windowW: RehearsalDiagDimension
        let windowH: RehearsalDiagDimension
        let webW: RehearsalDiagDimension
        let webH: RehearsalDiagDimension
        let inboxFrame: RehearsalDiagFrame
        let workbenchFrame: RehearsalDiagFrame
        let new1Frame: RehearsalDiagFrame
        let new2Frame: RehearsalDiagFrame
        let newTotal: Int?

        static let unknown = RowGeometrySnapshot(
            windowCount: nil,
            windowValidCount: nil,
            windowW: .unknown,
            windowH: .unknown,
            webW: .unknown,
            webH: .unknown,
            inboxFrame: .unknown,
            workbenchFrame: .unknown,
            new1Frame: .unknown,
            new2Frame: .unknown,
            newTotal: nil
        )
    }

    enum RowGeometrySelectionResult<Element> {
        case picked(element: Element, navCount: Int, inboxCount: Int, workbenchCount: Int, snapshot: RowGeometrySnapshot)
        case invalidWindow(navCount: Int, inboxCount: Int, workbenchCount: Int, snapshot: RowGeometrySnapshot)
        case anchorMissing(navCount: Int, inboxCount: Int, workbenchCount: Int, snapshot: RowGeometrySnapshot)
        case ambiguous(hittableCount: Int, navCount: Int, inboxCount: Int, workbenchCount: Int, snapshot: RowGeometrySnapshot)
        case notHittable(positionedCount: Int, navCount: Int, inboxCount: Int, workbenchCount: Int, snapshot: RowGeometrySnapshot)
        case noGeometryMatch(navCount: Int, inboxCount: Int, workbenchCount: Int, snapshot: RowGeometrySnapshot)
        case aborted
    }

    /// Single shared `#5146` row-geometry selector used directly by BOTH live
    /// `locateOpenConversationCenterNewButton` and offline predicate fixtures:
    /// 1. Reads navigation containers, `Inbox`, `Workbench`, existing `Capabilities` anchors, and
    ///    legacy bilingual `New`/`新建` WebView buttons (single frame + hittable pass -> `new_total`
    ///    and sorted `new1`/`new2` frames) FIRST in the same deciding poll so counts are NEVER lost
    ///    even if the geometry reference frame or anchors are invalid.
    /// 2. Uses a valid WebView frame as the primary geometry reference WITHOUT querying
    ///    `app.windows` (`window_count`/`window_valid_count`/`window_w`/`window_h` remain `unknown`).
    ///    Only when the WebView frame is invalid does it enumerate ALL windows from
    ///    `app.windows.allElementsBoundByIndex` to record exact `window_count`/`window_valid_count`
    ///    and fall back to the unique valid window; if `0` or `>1` valid windows exist, fails
    ///    closed as `.invalidWindow` while preserving all already-read counts and leaving all 4
    ///    frames `unknown`.
    /// 3. Encodes all 4 frames relative to the single chosen reference rect (no scroll offset).
    /// 4. Restores `#5146` anchor & row-geometry gates (without any hard `40...56pt` gate): unique
    ///    valid `Inbox` & `Workbench` in left-to-right order on the same row, consistent hittable
    ///    `Capabilities` right of `Workbench` on the same row whenever any `Capabilities` element
    ///    exists (only genuine absence permits 3-tab mode); otherwise `.anchorMissing`.
    static func selectRowGeometryCenterNew<Window, Anchor, Button>(
        shouldContinue: () -> Bool = { true },
        loadNavContainerCount: () -> Int,
        loadWebFrame: () -> GeometryRect?,
        loadWindows: () -> [Window],
        windowFrame: (Window) -> GeometryRect?,
        loadInboxAnchors: () -> [Anchor],
        loadWorkbenchAnchors: () -> [Anchor],
        loadCapabilitiesAnchors: () -> [Anchor],
        isCapabilitiesHittable: (Anchor) -> Bool,
        anchorFrame: (Anchor) -> GeometryRect?,
        loadNewButtons: () -> [Button],
        buttonFrame: (Button) -> GeometryRect?,
        isButtonHittable: (Button) -> Bool
    ) -> RowGeometrySelectionResult<Button> {
        guard shouldContinue() else { return .aborted }
        let navCount = loadNavContainerCount()
        guard shouldContinue() else { return .aborted }

        let inboxAnchors = loadInboxAnchors()
        guard shouldContinue() else { return .aborted }
        var validInboxRect: GeometryRect?
        if inboxAnchors.count == 1 {
            let rect = anchorFrame(inboxAnchors[0])
            guard shouldContinue() else { return .aborted }
            if let rect, rect.isValid { validInboxRect = rect }
        }

        let workbenchAnchors = loadWorkbenchAnchors()
        guard shouldContinue() else { return .aborted }
        var validWorkbenchRect: GeometryRect?
        if workbenchAnchors.count == 1 {
            let rect = anchorFrame(workbenchAnchors[0])
            guard shouldContinue() else { return .aborted }
            if let rect, rect.isValid { validWorkbenchRect = rect }
        }

        let capabilitiesAnchors = loadCapabilitiesAnchors()
        guard shouldContinue() else { return .aborted }
        var validCapRect: GeometryRect?
        var capAnchorInvalid = false
        if capabilitiesAnchors.count == 1 {
            let cap = capabilitiesAnchors[0]
            let capHittable = isCapabilitiesHittable(cap)
            guard shouldContinue() else { return .aborted }
            if capHittable {
                let rect = anchorFrame(cap)
                guard shouldContinue() else { return .aborted }
                if let rect, rect.isValid {
                    validCapRect = rect
                } else {
                    capAnchorInvalid = true
                }
            } else {
                capAnchorInvalid = true
            }
        } else if capabilitiesAnchors.count > 1 {
            capAnchorInvalid = true
        }

        let newButtons = loadNewButtons()
        guard shouldContinue() else { return .aborted }
        var newTotalCount = 0
        var validNewButtons: [(button: Button, rect: GeometryRect, isHittable: Bool)] = []
        for button in newButtons {
            guard shouldContinue() else { return .aborted }
            let rect = buttonFrame(button)
            guard shouldContinue() else { return .aborted }
            let ready = isButtonHittable(button)
            guard shouldContinue() else { return .aborted }
            if ready {
                newTotalCount += 1
            }
            if let rect, rect.isValid {
                validNewButtons.append((button, rect, ready))
            }
        }
        let sortedNew = validNewButtons.sorted { lhs, rhs in
            if lhs.rect.minY != rhs.rect.minY { return lhs.rect.minY < rhs.rect.minY }
            if lhs.rect.minX != rhs.rect.minX { return lhs.rect.minX < rhs.rect.minX }
            if lhs.rect.width != rhs.rect.width { return lhs.rect.width < rhs.rect.width }
            return lhs.rect.height < rhs.rect.height
        }

        // Reference frame: WebView first (never queries `app.windows` when valid); only if WebView
        // frame is invalid do we enumerate ALL windows to record `window_count`/`window_valid_count`
        // and fall back to the unique valid window.
        let rawWebFrame = loadWebFrame()
        guard shouldContinue() else { return .aborted }
        let validWeb = (rawWebFrame?.isValid == true) ? rawWebFrame : nil

        let referenceRect: GeometryRect
        let windowCount: Int?
        let windowValidCount: Int?
        let windowW: RehearsalDiagDimension
        let windowH: RehearsalDiagDimension
        let webW: RehearsalDiagDimension
        let webH: RehearsalDiagDimension

        if let webRect = validWeb {
            referenceRect = webRect
            windowCount = nil
            windowValidCount = nil
            windowW = .unknown
            windowH = .unknown
            webW = encodeDiagDimension(webRect.width)
            webH = encodeDiagDimension(webRect.height)
        } else {
            webW = .unknown
            webH = .unknown
            let windows = loadWindows()
            guard shouldContinue() else { return .aborted }
            var validWindows: [GeometryRect] = []
            for window in windows {
                guard shouldContinue() else { return .aborted }
                let frame = windowFrame(window)
                guard shouldContinue() else { return .aborted }
                if let frame, frame.isValid {
                    validWindows.append(frame)
                }
            }
            windowCount = windows.count
            windowValidCount = validWindows.count
            guard validWindows.count == 1 else {
                let snap = RowGeometrySnapshot(
                    windowCount: windows.count,
                    windowValidCount: validWindows.count,
                    windowW: .unknown,
                    windowH: .unknown,
                    webW: .unknown,
                    webH: .unknown,
                    inboxFrame: .unknown,
                    workbenchFrame: .unknown,
                    new1Frame: .unknown,
                    new2Frame: .unknown,
                    newTotal: newTotalCount
                )
                return .invalidWindow(
                    navCount: navCount,
                    inboxCount: inboxAnchors.count,
                    workbenchCount: workbenchAnchors.count,
                    snapshot: snap
                )
            }
            let winRect = validWindows[0]
            referenceRect = winRect
            windowW = encodeDiagDimension(winRect.width)
            windowH = encodeDiagDimension(winRect.height)
        }

        let snapshot = RowGeometrySnapshot(
            windowCount: windowCount,
            windowValidCount: windowValidCount,
            windowW: windowW,
            windowH: windowH,
            webW: webW,
            webH: webH,
            inboxFrame: encodeDiagFrame(validInboxRect, in: referenceRect),
            workbenchFrame: encodeDiagFrame(validWorkbenchRect, in: referenceRect),
            new1Frame: sortedNew.count >= 1 ? encodeDiagFrame(sortedNew[0].rect, in: referenceRect) : .unknown,
            new2Frame: sortedNew.count >= 2 ? encodeDiagFrame(sortedNew[1].rect, in: referenceRect) : .unknown,
            newTotal: newTotalCount
        )

        guard let inboxRect = validInboxRect,
              let workbenchRect = validWorkbenchRect,
              !capAnchorInvalid,
              inboxRect.midX < workbenchRect.midX,
              abs(workbenchRect.midY - inboxRect.midY) < inboxRect.height else {
            return .anchorMissing(
                navCount: navCount,
                inboxCount: inboxAnchors.count,
                workbenchCount: workbenchAnchors.count,
                snapshot: snapshot
            )
        }
        if let capRect = validCapRect {
            guard workbenchRect.midX < capRect.midX,
                  abs(capRect.midY - inboxRect.midY) < inboxRect.height else {
                return .anchorMissing(
                    navCount: navCount,
                    inboxCount: inboxAnchors.count,
                    workbenchCount: workbenchAnchors.count,
                    snapshot: snapshot
                )
            }
        }

        var positionedCount = 0
        var hittableCandidates: [Button] = []
        for candidate in sortedNew {
            guard shouldContinue() else { return .aborted }
            guard matchesRowNewGeometry(
                button: candidate.rect,
                inbox: inboxRect,
                workbench: workbenchRect,
                capabilities: validCapRect
            ) else {
                continue
            }
            positionedCount += 1
            if candidate.isHittable {
                hittableCandidates.append(candidate.button)
            }
        }
        if hittableCandidates.count == 1 {
            return .picked(
                element: hittableCandidates[0],
                navCount: navCount,
                inboxCount: 1,
                workbenchCount: 1,
                snapshot: snapshot
            )
        }
        if hittableCandidates.count > 1 {
            return .ambiguous(
                hittableCount: hittableCandidates.count,
                navCount: navCount,
                inboxCount: 1,
                workbenchCount: 1,
                snapshot: snapshot
            )
        }
        if positionedCount > 0 {
            return .notHittable(
                positionedCount: positionedCount,
                navCount: navCount,
                inboxCount: 1,
                workbenchCount: 1,
                snapshot: snapshot
            )
        }
        return .noGeometryMatch(
            navCount: navCount,
            inboxCount: 1,
            workbenchCount: 1,
            snapshot: snapshot
        )
    }

    /// Maximum saturated `ax_issues` count reported by `open_instance`.
    static var maxIsolatedAXIssues: Int { RehearsalRecordFormatter.maxAXIssues }

    /// Saturating addition for `open_instance`'s tolerated bad-sample count (`0...99`).
    static func saturatingAddAXIssues(_ current: Int, delta: Int) -> Int {
        guard delta > 0 else { return min(maxIsolatedAXIssues, max(0, current)) }
        return min(maxIsolatedAXIssues, max(0, current) + min(maxIsolatedAXIssues, delta))
    }

    private static func hasBoundaryAfterToken(_ remainder: Substring) -> Bool {
        guard let next = remainder.unicodeScalars.first else { return true }
        switch next {
        case " ", "\t", "\n", "\r", ".", ",", ":", ";", ")", "]":
            return true
        default:
            return false
        }
    }

    private static func matchesTokenPrefix(_ text: Substring, _ token: String) -> Bool {
        guard text.hasPrefix(token) else { return false }
        return hasBoundaryAfterToken(text.dropFirst(token.count))
    }

    /// Strict in-process whitelist for explicitly identifiable transient XCUITest AX snapshot /
    /// UI-query timeout `compactDescription` templates (anchored at string start with token/word
    /// boundaries so page text, shared prefixes like `queryable`/`-252040`, generic AX prefixes,
    /// server-not-found, invalid element, `-25205`, or crashes never match). Never log or expose
    /// the inspected string.
    static func isToleratedAXSnapshotCompactDescription(_ compactDescription: String) -> Bool {
        func isExactUIQueryTimeout(_ text: Substring) -> Bool {
            let token = "Timed out while evaluating UI query"
            guard text.hasPrefix(token) else { return false }
            let rest = text.dropFirst(token.count)
            return rest.isEmpty || rest == "." || rest.hasPrefix(". ") || rest.hasPrefix(".\n")
        }

        func isCannotCompleteCode(_ text: Substring) -> Bool {
            matchesTokenPrefix(text, "kAXErrorCannotComplete")
                || matchesTokenPrefix(text, "Error kAXErrorCannotComplete")
                || matchesTokenPrefix(text, "AX error -25204")
        }

        func isMainWindowCannotComplete(_ text: Substring) -> Bool {
            let prefix = "Error getting main window "
            guard text.hasPrefix(prefix) else { return false }
            let tail = text.dropFirst(prefix.count)
            return matchesTokenPrefix(tail, "kAXErrorCannotComplete")
                || matchesTokenPrefix(tail, "-25204")
        }

        let full = compactDescription[...]
        if isExactUIQueryTimeout(full) { return true }
        if isMainWindowCannotComplete(full) { return true }

        let snapshotBody: Substring
        if full.hasPrefix("Failed to get matching snapshot: ") {
            snapshotBody = full.dropFirst("Failed to get matching snapshot: ".count)
        } else if full.hasPrefix("Failed to get matching snapshots: ") {
            snapshotBody = full.dropFirst("Failed to get matching snapshots: ".count)
        } else {
            return false
        }
        return isExactUIQueryTimeout(snapshotBody)
            || isMainWindowCannotComplete(snapshotBody)
            || isCannotCompleteCode(snapshotBody)
    }

    /// Classifies an `XCTIssue`'s in-process `compactDescription` (preferred) /
    /// `detailedDescription` (fallback) into a closed diagnostic token without logging, storing,
    /// or exposing raw text, and without inspecting exception names or `associatedError`.
    /// Completely independent of `isToleratedAXSnapshotCompactDescription`: returning a snapshot
    /// or AX class here never authorizes retrying the issue.
    static func classifyOpenIssueClass(
        compactDescription: String,
        detailedDescription: String? = nil,
        isAssertionFailure: Bool = false
    ) -> RehearsalOpenIssueClass {
        func isUIQueryTimeout(_ text: Substring) -> Bool {
            let token = "Timed out while evaluating UI query"
            guard text.hasPrefix(token) else { return false }
            let rest = text.dropFirst(token.count)
            return rest.isEmpty || rest == "." || rest.hasPrefix(". ") || rest.hasPrefix(".\n")
        }

        func isAppNotRunning(_ text: Substring) -> Bool {
            if text.hasPrefix("Lost connection to the application")
                || text.hasPrefix("Lost connection to application")
                || text.hasPrefix("Target application is not running")
            {
                return true
            }
            if text.hasPrefix("Application ") {
                return text.contains(" is not running") || text.contains(" crashed")
            }
            return false
        }

        func isKeyboardFocus(_ text: Substring) -> Bool {
            text.hasPrefix("Neither element nor any descendant has keyboard focus")
                || text.hasPrefix("Failed to synthesize event: Neither element nor any descendant has keyboard focus")
                || text.hasPrefix("The element does not have keyboard focus")
        }

        func isNotHittable(_ text: Substring) -> Bool {
            if text.hasPrefix("Failed to scroll to visible")
                || text.hasPrefix("Failed to find hittable point")
                || text.hasPrefix("Could not determine hit point")
            {
                return true
            }
            if text.hasPrefix("Hit point ") || text.hasPrefix("Element ") {
                return text.contains(" is not hittable") || text.contains(" not hittable")
            }
            return false
        }

        func isNoMatch(_ text: Substring) -> Bool {
            if text.hasPrefix("No matches found for ")
                || text.hasPrefix("Multiple matching elements found for ")
                || text.hasPrefix("Failed to find matching element")
            {
                return true
            }
            if text.hasPrefix("Element at index ") {
                return text.contains(" disappeared") || text.contains(" does not exist")
            }
            return false
        }

        func isExplicitAssertion(_ text: Substring) -> Bool {
            text.hasPrefix("XCTAssert")
                || text.hasPrefix("Assertion Failure")
                || text.hasPrefix("Assertion failed")
                || text.hasPrefix("failed - ")
        }

        func classifyTemplate(_ raw: String) -> RehearsalOpenIssueClass {
            let full = raw[...]
            guard !full.isEmpty else { return .unrecognized }

            // Explicit assertion prefixes take precedence so assertion messages quoting XCUITest
            // templates are classified as `assertion_text`, never as AX/snapshot/app errors.
            if isExplicitAssertion(full) { return .assertionText }

            let hasSnapshotWrapper: Bool
            let body: Substring
            if full.hasPrefix("Failed to get matching snapshot: ") {
                hasSnapshotWrapper = true
                body = full.dropFirst("Failed to get matching snapshot: ".count)
            } else if full.hasPrefix("Failed to get matching snapshots: ") {
                hasSnapshotWrapper = true
                body = full.dropFirst("Failed to get matching snapshots: ".count)
            } else {
                hasSnapshotWrapper = false
                body = full
            }

            // Stable priority inside or outside a snapshot shell: specific causes before generic
            // snapshot fallback.
            if isKeyboardFocus(body) { return .keyboardFocus }
            if isAppNotRunning(body) { return .appNotRunning }
            if isNotHittable(body) { return .notHittable }
            if isNoMatch(body) { return .noMatch }
            if body.hasPrefix("Error getting main window ") { return .mainWindow }
            if matchesTokenPrefix(body, "kAXErrorCannotComplete")
                || matchesTokenPrefix(body, "Error kAXErrorCannotComplete")
                || matchesTokenPrefix(body, "AX error -25204")
            {
                return .axCannotComplete
            }
            if isUIQueryTimeout(body) { return .snapshotTimeout }
            if hasSnapshotWrapper
                || body.hasPrefix("Failed to get snapshot")
                || body.hasPrefix("Snapshot request for ")
            {
                return .snapshotTimeout
            }
            return .unrecognized
        }

        let compactClass = classifyTemplate(compactDescription)
        if compactClass != .unrecognized { return compactClass }

        if let detailed = detailedDescription, !detailed.isEmpty {
            let detailedClass = classifyTemplate(detailed)
            if detailedClass != .unrecognized { return detailedClass }
        }

        if isAssertionFailure,
           !compactDescription.isEmpty || !(detailedDescription?.isEmpty ?? true)
        {
            return .assertionText
        }
        return .unrecognized
    }

    static let testSourceFileBasename = "ReviewRehearsalUITests.swift"

    static func normalizeIssueLine(_ lineNumber: Int?) -> RehearsalIssueLine {
        RehearsalIssueLine(validating: lineNumber)
    }

    static func normalizeIssueRawType(_ rawValue: Int?) -> RehearsalIssueRawType {
        RehearsalIssueRawType(validating: rawValue)
    }

    static func normalizeIssueRawValue(_ rawValue: Int?) -> RehearsalIssueRawValue {
        RehearsalIssueRawValue(validating: rawValue)
    }

    static func normalizeIssueSeverity(_ rawValue: Int?) -> RehearsalIssueSeverity {
        RehearsalIssueSeverity(validating: rawValue)
    }

    static func normalizeIssueIsFailure(_ isFailure: Bool?) -> RehearsalTriState {
        guard let isFailure else { return .unknown }
        return isFailure ? .true : .false
    }

    /// Single-pass positive-evidence classifier for `post_tap_nav` (`left_list|still_list|unknown`).
    /// Never infers navigation from Inbox/Workbench tab-bar links. When a WebView exists, checks
    /// BOTH left-list markers and still-list/welcome evidence so a transitional AX snapshot carrying
    /// conflicting signals fails closed to `.unknown` instead of short-circuiting to `.leftList`.
    /// Only when no WebView exists does a native open/recovery/loading/error marker alone prove
    /// `.leftList`. Any diagnostic AX issue or deadline expiry (`shouldContinue() == false`) returns
    /// `.unknown`.
    static func classifyPostTapNav(
        shouldContinue: () -> Bool,
        hasNativeOpenOrRecoveryMarker: () -> Bool,
        webExists: () -> Bool,
        hasWebLeftListMarker: () -> Bool,
        isWelcomeScreen: () -> Bool,
        isInstanceListScreen: () -> Bool
    ) -> RehearsalPostTapNav {
        guard shouldContinue() else { return .unknown }
        let nativeLeft = hasNativeOpenOrRecoveryMarker()
        guard shouldContinue() else { return .unknown }

        let hasWeb = webExists()
        guard shouldContinue() else { return .unknown }
        if !hasWeb {
            return nativeLeft ? .leftList : .unknown
        }

        let webLeft = hasWebLeftListMarker()
        guard shouldContinue() else { return .unknown }
        let welcome = isWelcomeScreen()
        guard shouldContinue() else { return .unknown }
        let onList = isInstanceListScreen()
        guard shouldContinue() else { return .unknown }

        let sawLeft = nativeLeft || webLeft
        if sawLeft && (onList || welcome) {
            return .unknown
        }
        if sawLeft {
            return .leftList
        }
        if welcome {
            return .unknown
        }
        return onList ? .stillList : .unknown
    }

    /// Compares a file URL's basename against `ReviewRehearsalUITests.swift` without logging or
    /// exposing the URL/basename. Non-file URLs, directory URLs, or missing/empty basenames map
    /// to `.unknown`.
    static func classifyIssueInTestFile(fileURL: URL?) -> RehearsalIssueInTestFile {
        guard let fileURL, fileURL.isFileURL, !fileURL.hasDirectoryPath else {
            return .unknown
        }
        let basename = fileURL.lastPathComponent
        guard !basename.isEmpty, basename != "/", basename != ".", basename != ".." else {
            return .unknown
        }
        return basename == testSourceFileBasename ? .true : .false
    }

    /// Fixed canonical order of `AppShell` mobile nav tabs.
    static var navControls: [(token: String, predicate: NSPredicate)] {
        [
            ("inbox", inboxTabLabel),
            ("workbench", workbenchNavLabel),
            ("capabilities", capabilitiesNavLabel),
            ("apps", appsNavLabel),
        ]
    }

    /// Fixed 15-item canonical order matching `SendProbeUITests.KnownBarKind`, bilingual for
    /// remote instance chrome without modifying `SendProbeUITests.swift`.
    static var barControls: [(token: String, predicate: NSPredicate)] {
        [
            ("back", exactLabel(
                RehearsalInstanceCopy.chatBack
                    + RehearsalInstanceCopy.backToInbox
                    + RehearsalInstanceCopy.onboardingBackToProviders
                    + RehearsalInstanceCopy.modelBackToProviders
            )),
            ("switch-bot", templateLabel(RehearsalInstanceCopy.switchBot)),
            ("actions", exactLabel(RehearsalInstanceCopy.sessionActions)),
            ("attach", exactLabel(RehearsalInstanceCopy.composeAttach)),
            ("voice", exactLabel(
                RehearsalInstanceCopy.composeVoice
                    + RehearsalInstanceCopy.composeStopRecording
                    + RehearsalInstanceCopy.composeCancelRecording
            )),
            ("send", exactLabel(
                RehearsalInstanceCopy.composeSend
                    + RehearsalInstanceCopy.composeQueueSend
                    // An older instance shows its stop button in the same place; no catalog has the words now.
                    + ["Stop", "停止"]
            )),
            ("main-bot", openMainBotLabel),
            ("new", exactLabel(RehearsalInstanceCopy.newSessionCenter + RehearsalInstanceCopy.navNewChat)),
            ("inbox", inboxTabLabel),
            ("workbench", workbenchNavLabel),
            ("projects", exactLabel(RehearsalInstanceCopy.projectsTitle)),
            ("capabilities", capabilitiesNavLabel),
            ("apps", appsNavLabel),
            ("settings", exactLabel(
                RehearsalInstanceCopy.navSettings
                    + RehearsalInstanceCopy.traySettings
                    + RehearsalInstanceCopy.moreSettings
            )),
            ("account", exactOrTemplateLabel(
                exact: RehearsalInstanceCopy.moreAccount
                    + RehearsalInstanceCopy.openMobileAccount
                    + RehearsalInstanceCopy.appShellSignOut,
                templates: RehearsalInstanceCopy.accountMenuLabel
                    + RehearsalInstanceCopy.switchInstanceLabel
            )),
        ]
    }
}

extension RehearsalInstancePredicates.NameDirectSelectionResult: Equatable where Element: Equatable {}
extension RehearsalInstancePredicates.RowGeometrySelectionResult: Equatable where Element: Equatable {}

// BEGIN REHEARSAL RECORD FORMATTER
/// Closed diagnostic classification of the first strict `XCTIssue` in `open_instance`.
/// Independent of the retry whitelist: classifying a template here never permits retrying it.
enum RehearsalOpenIssueClass: String, CaseIterable, Equatable {
    case snapshotTimeout = "snapshot_timeout"
    case mainWindow = "main_window"
    case axCannotComplete = "ax_cannot_complete"
    case noMatch = "no_match"
    case notHittable = "not_hittable"
    case appNotRunning = "app_not_running"
    case keyboardFocus = "keyboard_focus"
    case assertionText = "assertion_text"
    case unrecognized
}

enum RehearsalStep: String, CaseIterable, Equatable {
    case signinPassword = "signin_password", listInstance = "list_instance", openInstance = "open_instance"
    case openConversation = "open_conversation", sendMessage = "send_message"
    case agentReply = "agent_reply", voiceConsent = "voice_consent", accountAndData = "account_and_data"
    case privacyPolicy = "privacy_policy", deleteAccountEntry = "delete_account_entry"
}

enum RehearsalDetail: String, CaseIterable, Equatable {
    case ok, unavailable, config, notFound = "not_found", notHittable = "not_hittable"
    case passwordFieldNotFocused = "password_field_not_focused"
    case newConversationUnavailable = "new_conversation_unavailable"
    case consentStateUnproven = "consent_state_unproven", consentGranted = "consent_granted"
    case notSignedIn = "not_signed_in", wrongLanding = "wrong_landing", noBubble = "no_bubble"
    case noReply = "no_reply", noEcho = "no_echo", axUnread = "ax_unread"
    case afterFailure = "after_failure", testIssue = "test_issue"
}

enum RehearsalAgentBubble: String, CaseIterable, Equatable {
    case `true`
    case `false`
    case unknown
}

enum RehearsalResult: String, CaseIterable, Equatable {
    case passed
    case passedWithIssue = "passed_with_issue"
    case failed
    case skipped
}

enum RehearsalOpenLanding: String, CaseIterable, Equatable {
    case workbench
    case workbenchMember = "workbench_member"
    case signInPage = "sign_in_page"
    case consentPage = "consent_page"
    case welcomeOrList = "welcome_or_list"
    case other
    case unread

    var isWorkbench: Bool {
        self == .workbench || self == .workbenchMember
    }
}

enum RehearsalNavKind: String, CaseIterable, Equatable {
    case inbox
    case workbench
    case capabilities
    case apps
}

/// Fixed 15-item canonical order matching `SendProbeUITests.KnownBarKind` and
/// `RehearsalInstancePredicates.barControls`.
enum RehearsalBarKind: String, CaseIterable, Equatable {
    case back
    case switchBot = "switch-bot"
    case actions
    case attach
    case voice
    case send
    case mainBot = "main-bot"
    case new
    case inbox
    case workbench
    case projects
    case capabilities
    case apps
    case settings
    case account
}

struct RehearsalLandingFingerprint: Equatable {
    let barKinds: [RehearsalBarKind]
    let navKinds: [RehearsalNavKind]
    let composerExists: Bool
    let keyboardUp: Bool
    let listenerFailure: Bool
    let openTimeout: Bool
    let webError: Bool

    var suffix: String {
        let barToken = barKinds.isEmpty ? "none" : barKinds.prefix(15).map(\.rawValue).joined(separator: ",")
        let navToken = navKinds.isEmpty ? "none" : navKinds.map(\.rawValue).joined(separator: ",")
        return " bar_kinds=\(barToken)"
            + " nav_kinds=\(navToken)"
            + " composer_exists=\(composerExists ? "true" : "false")"
            + " keyboard_up=\(keyboardUp ? "true" : "false")"
            + " listener_failure=\(listenerFailure ? "true" : "false")"
            + " open_timeout=\(openTimeout ? "true" : "false")"
            + " web_error=\(webError ? "true" : "false")"
    }
}

enum RehearsalAccountSignedIn: String, CaseIterable, Equatable {
    case `true`
    case `false`
    case unknown
}

enum RehearsalOpenIssuePhase: String, CaseIterable, Equatable {
    case none
    case rowLookup = "row_lookup"
    case tap
    case landingProbe = "landing_probe"
    case stepFinalize = "step_finalize"
}

enum RehearsalOpenIssueType: String, CaseIterable, Equatable {
    case none
    case assertion
    case thrown
    case system
    case uncaught
    case unmatchedExpected = "unmatched_expected"
    case performance
    case unknownType = "unknown_type"
}

enum RehearsalIssueLine: Equatable {
    case absent
    case line(Int)

    static let validRange = 1...99_999

    init(validating lineNumber: Int?) {
        if let lineNumber, Self.validRange.contains(lineNumber) {
            self = .line(lineNumber)
        } else {
            self = .absent
        }
    }

    var rawValue: String {
        switch self {
        case .absent:
            return "absent"
        case .line(let value):
            return Self.validRange.contains(value) ? "\(value)" : "absent"
        }
    }
}

enum RehearsalIssueInTestFile: String, CaseIterable, Equatable {
    case `true`
    case `false`
    case unknown
}

enum RehearsalIssueRawType: Equatable {
    case code(Int)
    case other

    static let validRange = 0...15

    static var allCases: [RehearsalIssueRawType] {
        validRange.map(RehearsalIssueRawType.code) + [.other]
    }

    init(validating rawValue: Int?) {
        if let rawValue, Self.validRange.contains(rawValue) {
            self = .code(rawValue)
        } else {
            self = .other
        }
    }

    var rawValue: String {
        switch self {
        case .code(let value):
            return Self.validRange.contains(value) ? "\(value)" : "other"
        case .other:
            return "other"
        }
    }
}

enum RehearsalIssueRawValue: Equatable {
    case value(Int)
    case absent

    static let validRange = 0...9_999

    init(validating rawValue: Int?) {
        if let rawValue, Self.validRange.contains(rawValue) {
            self = .value(rawValue)
        } else {
            self = .absent
        }
    }

    var rawValue: String {
        switch self {
        case .value(let code):
            return Self.validRange.contains(code) ? "\(code)" : "none"
        case .absent:
            return "none"
        }
    }
}

enum RehearsalIssueSeverity: Equatable {
    case level(Int)
    case unknown

    static let validRange = 0...9

    init(validating rawValue: Int?) {
        if let rawValue, Self.validRange.contains(rawValue) {
            self = .level(rawValue)
        } else {
            self = .unknown
        }
    }

    var rawValue: String {
        switch self {
        case .level(let code):
            return Self.validRange.contains(code) ? "\(code)" : "unknown"
        case .unknown:
            return "unknown"
        }
    }
}

enum RehearsalFirstIssueStep: String, CaseIterable, Equatable {
    case signinPassword = "signin_password"
    case listInstance = "list_instance"
    case openInstance = "open_instance"
    case openConversation = "open_conversation"
    case sendMessage = "send_message"
    case agentReply = "agent_reply"
    case voiceConsent = "voice_consent"
    case accountAndData = "account_and_data"
    case privacyPolicy = "privacy_policy"
    case deleteAccountEntry = "delete_account_entry"
    case betweenSteps = "between_steps"
    case unknown

    init(step: RehearsalStep?) {
        guard let step else {
            self = .betweenSteps
            return
        }
        self = RehearsalFirstIssueStep(rawValue: step.rawValue) ?? .unknown
    }
}

enum RehearsalFirstIssuePhase: String, CaseIterable, Equatable {
    case rowLookup = "row_lookup"
    case tap
    case landingProbe = "landing_probe"
    case stepFinalize = "step_finalize"
    case stepBody = "step_body"
    case betweenSteps = "between_steps"
    case unknown

    init(openPhase: RehearsalOpenIssuePhase) {
        switch openPhase {
        case .rowLookup: self = .rowLookup
        case .tap: self = .tap
        case .landingProbe: self = .landingProbe
        case .stepFinalize: self = .stepFinalize
        case .none: self = .unknown
        }
    }
}

enum RehearsalPostTapNav: String, CaseIterable, Equatable {
    case leftList = "left_list"
    case stillList = "still_list"
    case unknown
}

/// Run-wide first strict issue snapshot (latched once per `testReviewerPath()` run; never
/// overwritten by subsequent strict issues and never alters `issueCount`, recovery, or verdicts).
struct RehearsalRunFirstIssueRecord: Equatable {
    let step: RehearsalFirstIssueStep
    let phase: RehearsalFirstIssuePhase
    let type: RehearsalOpenIssueType
    let issueClass: RehearsalOpenIssueClass
    let rawType: RehearsalIssueRawType
    let rawValue: RehearsalIssueRawValue
    let severity: RehearsalIssueSeverity
    let isFailure: RehearsalTriState

    init(
        step: RehearsalFirstIssueStep,
        phase: RehearsalFirstIssuePhase,
        type: RehearsalOpenIssueType,
        issueClass: RehearsalOpenIssueClass,
        rawType: RehearsalIssueRawType,
        rawValue: RehearsalIssueRawValue,
        severity: RehearsalIssueSeverity = .unknown,
        isFailure: RehearsalTriState = .unknown
    ) {
        self.step = step
        self.phase = phase
        self.type = type
        self.issueClass = issueClass
        self.rawType = rawType
        self.rawValue = rawValue
        self.severity = severity
        self.isFailure = isFailure
    }
}

struct RehearsalRunFirstIssueLatch: Equatable {
    private(set) var first: RehearsalRunFirstIssueRecord?

    mutating func recordIfFirst(_ record: RehearsalRunFirstIssueRecord) {
        if first == nil {
            first = record
        }
    }

    mutating func reset() {
        first = nil
    }
}

/// Closed diagnostic group emitted inline on non-`open_instance` steps ONLY when
/// `result=failed detail=test_issue`, immediately after `detail=test_issue` and before any
/// `agent_bubble=...`, `composer_empty_by=...`, or `issues_before=...`.
struct RehearsalStepIssueDiagnostic: Equatable {
    let issueType: RehearsalOpenIssueType
    let issueClass: RehearsalOpenIssueClass
    let issueRawType: RehearsalIssueRawType
    let issueRawValue: RehearsalIssueRawValue
    let issueSeverity: RehearsalIssueSeverity
    let issueIsFailure: RehearsalTriState
    let firstStep: RehearsalFirstIssueStep
    let firstPhase: RehearsalFirstIssuePhase

    init(
        issueType: RehearsalOpenIssueType,
        issueClass: RehearsalOpenIssueClass,
        issueRawType: RehearsalIssueRawType,
        issueRawValue: RehearsalIssueRawValue,
        issueSeverity: RehearsalIssueSeverity = .unknown,
        issueIsFailure: RehearsalTriState = .unknown,
        firstStep: RehearsalFirstIssueStep,
        firstPhase: RehearsalFirstIssuePhase
    ) {
        self.issueType = issueType
        self.issueClass = issueClass
        self.issueRawType = issueRawType
        self.issueRawValue = issueRawValue
        self.issueSeverity = issueSeverity
        self.issueIsFailure = issueIsFailure
        self.firstStep = firstStep
        self.firstPhase = firstPhase
    }

    var suffix: String {
        let effectiveType: RehearsalOpenIssueType = issueType == .none ? .unknownType : issueType
        return " issue_type=\(effectiveType.rawValue)"
            + " issue_class=\(issueClass.rawValue)"
            + " issue_raw_type=\(issueRawType.rawValue)"
            + " issue_raw_value=\(issueRawValue.rawValue)"
            + " issue_severity=\(issueSeverity.rawValue)"
            + " issue_is_failure=\(issueIsFailure.rawValue)"
            + " issue_first_step=\(firstStep.rawValue)"
            + " issue_first_phase=\(firstPhase.rawValue)"
    }
}

enum RehearsalOpenIssueCallsite: String, CaseIterable, Equatable {
    case pageClassify = "page_classify"
    case loading
    case awaiting
    case consentRecheck = "consent_recheck"
    case wrapper
    case rowTap = "row_tap"
    case composerQuery = "composer_query"
    case navQuery = "nav_query"
    case other

    /// Only strict issues originating inside the main wait's read-only sampling callsites may
    /// trigger the single post-issue 3s read-only stability window. `consent_recheck`, `wrapper`,
    /// `row_tap`, and `other` must never enter recovery.
    var isRecoverableReadOnlySample: Bool {
        switch self {
        case .pageClassify, .awaiting, .loading, .composerQuery, .navQuery:
            return true
        case .consentRecheck, .wrapper, .rowTap, .other:
            return false
        }
    }
}

enum RehearsalConsentOutcome: String, CaseIterable, Equatable {
    case passed
    case notPassed = "not_passed"
    case notShown = "not_shown"
}

enum RehearsalObservationStatus: String, CaseIterable, Equatable {
    case valid
    case axIssue = "ax_issue"
}

struct RehearsalOpenInstanceObservation: Equatable {
    let issuePhase: RehearsalOpenIssuePhase
    let issueType: RehearsalOpenIssueType
    let issueClass: RehearsalOpenIssueClass?
    let issueLine: RehearsalIssueLine?
    let issueInTestFile: RehearsalIssueInTestFile?
    let issueRawType: RehearsalIssueRawType?
    let issueRawValue: RehearsalIssueRawValue?
    let issueSeverity: RehearsalIssueSeverity?
    let issueIsFailure: RehearsalTriState?
    let issueCallsite: RehearsalOpenIssueCallsite?
    let issueFirstStep: RehearsalFirstIssueStep?
    let issueFirstPhase: RehearsalFirstIssuePhase?
    let axIssues: Int
    let consentTapped: Bool
    let consentOutcome: RehearsalConsentOutcome
    let rowTapReturned: Bool
    let postTapNav: RehearsalPostTapNav
    let landingReads: Int?
    let landing: RehearsalOpenLanding?
    let accountSignedIn: RehearsalAccountSignedIn?
    let observation: RehearsalObservationStatus?
    let fingerprint: RehearsalLandingFingerprint?

    init(
        issuePhase: RehearsalOpenIssuePhase,
        issueType: RehearsalOpenIssueType,
        issueClass: RehearsalOpenIssueClass?,
        issueLine: RehearsalIssueLine? = nil,
        issueInTestFile: RehearsalIssueInTestFile? = nil,
        issueRawType: RehearsalIssueRawType? = nil,
        issueRawValue: RehearsalIssueRawValue? = nil,
        issueSeverity: RehearsalIssueSeverity? = nil,
        issueIsFailure: RehearsalTriState? = nil,
        issueCallsite: RehearsalOpenIssueCallsite? = nil,
        issueFirstStep: RehearsalFirstIssueStep? = nil,
        issueFirstPhase: RehearsalFirstIssuePhase? = nil,
        axIssues: Int,
        consentTapped: Bool,
        consentOutcome: RehearsalConsentOutcome,
        rowTapReturned: Bool = false,
        postTapNav: RehearsalPostTapNav = .unknown,
        landingReads: Int?,
        landing: RehearsalOpenLanding?,
        accountSignedIn: RehearsalAccountSignedIn?,
        observation: RehearsalObservationStatus?,
        fingerprint: RehearsalLandingFingerprint?
    ) {
        self.issuePhase = issuePhase
        self.issueType = issueType
        self.issueClass = issueClass
        self.issueLine = issueLine
        self.issueInTestFile = issueInTestFile
        self.issueRawType = issueRawType
        self.issueRawValue = issueRawValue
        self.issueSeverity = issueSeverity
        self.issueIsFailure = issueIsFailure
        self.issueCallsite = issueCallsite
        self.issueFirstStep = issueFirstStep
        self.issueFirstPhase = issueFirstPhase
        self.axIssues = axIssues
        self.consentTapped = consentTapped
        self.consentOutcome = consentOutcome
        self.rowTapReturned = rowTapReturned
        self.postTapNav = postTapNav
        self.landingReads = landingReads
        self.landing = landing
        self.accountSignedIn = accountSignedIn
        self.observation = observation
        self.fingerprint = fingerprint
    }

    var suffix: String {
        var parts = " issue_phase=\(issuePhase.rawValue) issue_type=\(issueType.rawValue)"
        if let issueClass {
            parts += " issue_class=\(issueClass.rawValue)"
                + " issue_line=\((issueLine ?? .absent).rawValue)"
                + " issue_in_test_file=\((issueInTestFile ?? .unknown).rawValue)"
                + " issue_raw_type=\((issueRawType ?? .other).rawValue)"
                + " issue_raw_value=\((issueRawValue ?? .absent).rawValue)"
                + " issue_severity=\((issueSeverity ?? .unknown).rawValue)"
                + " issue_is_failure=\((issueIsFailure ?? .unknown).rawValue)"
                + " issue_callsite=\((issueCallsite ?? .other).rawValue)"
                + " issue_first_step=\((issueFirstStep ?? .unknown).rawValue)"
                + " issue_first_phase=\((issueFirstPhase ?? .unknown).rawValue)"
        }
        parts += " ax_issues=\(axIssues)"
            + " consent_tapped=\(consentTapped ? "true" : "false")"
            + " consent_outcome=\(consentOutcome.rawValue)"
            + " row_tap_returned=\(rowTapReturned ? "true" : "false")"
            + " post_tap_nav=\(postTapNav.rawValue)"
        if let landingReads {
            parts += " landing_reads=\(landingReads)"
        }
        guard let landing else { return parts }
        parts += " landing=\(landing.rawValue)"
        if !landing.isWorkbench, let accountSignedIn {
            parts += " account_signed_in=\(accountSignedIn.rawValue)"
        }
        if let observation {
            parts += " observation=\(observation.rawValue)"
            if let fingerprint {
                parts += fingerprint.suffix
            }
        }
        return parts
    }

    /// Promotes a non-`test_issue` `open_instance` observation (or a late-demoted
    /// `passed_with_issue` observation) into an honest closed-set `step_finalize` record when
    /// `step(...)`'s final hard-issue check detects a late out-of-band XCTest issue recorded after
    /// the closure built `openObservation`. Preserves all already-observed independent fields
    /// (including `row_tap_returned` and `post_tap_nav`) without fabricating `landing_reads`,
    /// `landing`, `account_signed_in`, or `observation`; only downgrades `consent_outcome=passed`
    /// to `not_passed` because the step failed.
    func promotedForLateTestIssue(
        issueType: RehearsalOpenIssueType,
        issueClass: RehearsalOpenIssueClass,
        issueLine: RehearsalIssueLine = .absent,
        issueInTestFile: RehearsalIssueInTestFile = .unknown,
        issueRawType: RehearsalIssueRawType = .other,
        issueRawValue: RehearsalIssueRawValue = .absent,
        issueSeverity: RehearsalIssueSeverity = .unknown,
        issueIsFailure: RehearsalTriState = .unknown,
        issueCallsite: RehearsalOpenIssueCallsite = .other,
        issueFirstStep: RehearsalFirstIssueStep = .unknown,
        issueFirstPhase: RehearsalFirstIssuePhase = .unknown
    ) -> RehearsalOpenInstanceObservation {
        let shouldPromote = issuePhase == .none || (issuePhase == .landingProbe && landingReads == nil)
        guard shouldPromote else { return self }
        let effectiveType: RehearsalOpenIssueType = issueType == .none ? .unknownType : issueType
        let nextConsentOutcome: RehearsalConsentOutcome = consentOutcome == .passed ? .notPassed : consentOutcome
        return RehearsalOpenInstanceObservation(
            issuePhase: .stepFinalize,
            issueType: effectiveType,
            issueClass: issueClass,
            issueLine: issueLine,
            issueInTestFile: issueInTestFile,
            issueRawType: issueRawType,
            issueRawValue: issueRawValue,
            issueSeverity: issueSeverity,
            issueIsFailure: issueIsFailure,
            issueCallsite: issueCallsite,
            issueFirstStep: issueFirstStep,
            issueFirstPhase: issueFirstPhase,
            axIssues: axIssues,
            consentTapped: consentTapped,
            consentOutcome: nextConsentOutcome,
            rowTapReturned: rowTapReturned,
            postTapNav: postTapNav,
            landingReads: landingReads,
            landing: landing,
            accountSignedIn: accountSignedIn,
            observation: observation,
            fingerprint: fingerprint
        )
    }
}

enum RehearsalConversationEntry: String, CaseIterable, Equatable {
    case homeComposer = "home_composer"
    case plusSheet = "plus_sheet"
}

enum RehearsalOpenConversationLookupPath: String, CaseIterable, Equatable {
    case name
    case semanticNav = "semantic_nav" // historical contract token only; live lookup never emits it
    case rowGeometry = "row_geometry"
    case coordinate
    case none
}

enum RehearsalOpenConversationUnmetGate: String, CaseIterable, Equatable {
    case noProject = "no_project"
    case invalidWindow = "invalid_window"
    case webFrameInvalid = "web_frame_invalid"
    case anchorMissing = "anchor_missing"
    case noGeometryMatch = "no_geometry_match"
    case ambiguous
    case notHittable = "not_hittable"
    case tapNotReturned = "tap_not_returned"
    case sheetNotOpened = "sheet_not_opened"
    case sheetTitle = "sheet_title"
    case sheetError = "sheet_error"
    case composerNotReady = "composer_not_ready"
    case sendNotDisabled = "send_not_disabled"
    case sendElsewhere = "send_elsewhere"
    case none
}

enum RehearsalTriState: String, CaseIterable, Equatable {
    case `true`
    case `false`
    case unknown
}

enum RehearsalOpenConversationLandingBy: String, CaseIterable, Equatable {
    case tabbar
    case composer
    case unknown

    init(openLanding: RehearsalOpenLanding?) {
        switch openLanding {
        case .workbenchMember:
            self = .tabbar
        case .workbench:
            self = .composer
        default:
            self = .unknown
        }
    }
}

enum RehearsalDiagDimension: Equatable {
    case unknown
    case pt(Int)

    var rawValue: String {
        switch self {
        case .unknown:
            return "unknown"
        case .pt(let value):
            return "\(RehearsalRecordFormatter.clampDiagMetric(value))"
        }
    }
}

enum RehearsalDiagFrame: Equatable {
    case unknown
    case rect(x: Int, y: Int, w: Int, h: Int)

    var rawValue: String {
        switch self {
        case .unknown:
            return "unknown"
        case .rect(let x, let y, let w, let h):
            let cx = RehearsalRecordFormatter.clampDiagMetric(x)
            let cy = RehearsalRecordFormatter.clampDiagMetric(y)
            let cw = RehearsalRecordFormatter.clampDiagMetric(w)
            let ch = RehearsalRecordFormatter.clampDiagMetric(h)
            return "\(cx),\(cy),\(cw),\(ch)"
        }
    }
}

/// Closed diagnostic group emitted ONLY on `step=open_conversation result=failed
/// detail=new_conversation_unavailable`, immediately after `detail=...` and before any optional
/// `issues_before=...`. Never contains raw coordinates, labels, identifiers, text, or paths.
/// Counts and dimension/frame values come strictly from the deciding lookup poll (never
/// fabricated by post-failure reads); `unknown` marks any unobserved metric or invalid reference.
struct RehearsalOpenConversationDiagnostic: Equatable {
    let entry: RehearsalConversationEntry
    let navContainers: Int?
    let inboxItems: Int?
    let workbenchLinks: Int?
    let newInBar: Int?
    let newTotal: Int?
    let lookupPath: RehearsalOpenConversationLookupPath
    let centerTapped: Bool
    let sheetTitleSeen: Bool
    let sheetErrorSeen: Bool
    let noProjectSeen: Bool
    let lastUnmet: RehearsalOpenConversationUnmetGate
    let plusTapReturned: RehearsalTriState
    let sheetReady: RehearsalTriState
    let backTappedFirst: Bool
    let landingBy: RehearsalOpenConversationLandingBy
    let windowCount: Int?
    let windowValidCount: Int?
    let windowW: RehearsalDiagDimension
    let windowH: RehearsalDiagDimension
    let webW: RehearsalDiagDimension
    let webH: RehearsalDiagDimension
    let inboxFrame: RehearsalDiagFrame
    let workbenchFrame: RehearsalDiagFrame
    let new1Frame: RehearsalDiagFrame
    let new2Frame: RehearsalDiagFrame

    init(
        entry: RehearsalConversationEntry = .plusSheet,
        navContainers: Int?,
        inboxItems: Int?,
        workbenchLinks: Int?,
        newInBar: Int?,
        newTotal: Int?,
        lookupPath: RehearsalOpenConversationLookupPath,
        centerTapped: Bool,
        sheetTitleSeen: Bool,
        sheetErrorSeen: Bool,
        noProjectSeen: Bool,
        lastUnmet: RehearsalOpenConversationUnmetGate,
        plusTapReturned: RehearsalTriState,
        sheetReady: RehearsalTriState,
        backTappedFirst: Bool,
        landingBy: RehearsalOpenConversationLandingBy,
        windowCount: Int? = nil,
        windowValidCount: Int? = nil,
        windowW: RehearsalDiagDimension = .unknown,
        windowH: RehearsalDiagDimension = .unknown,
        webW: RehearsalDiagDimension = .unknown,
        webH: RehearsalDiagDimension = .unknown,
        inboxFrame: RehearsalDiagFrame = .unknown,
        workbenchFrame: RehearsalDiagFrame = .unknown,
        new1Frame: RehearsalDiagFrame = .unknown,
        new2Frame: RehearsalDiagFrame = .unknown
    ) {
        self.entry = entry
        self.navContainers = navContainers
        self.inboxItems = inboxItems
        self.workbenchLinks = workbenchLinks
        self.newInBar = newInBar
        self.newTotal = newTotal
        self.lookupPath = lookupPath
        self.centerTapped = centerTapped
        self.sheetTitleSeen = sheetTitleSeen
        self.sheetErrorSeen = sheetErrorSeen
        self.noProjectSeen = noProjectSeen
        self.lastUnmet = lastUnmet
        self.plusTapReturned = plusTapReturned
        self.sheetReady = sheetReady
        self.backTappedFirst = backTappedFirst
        self.landingBy = landingBy
        self.windowCount = windowCount
        self.windowValidCount = windowValidCount
        self.windowW = windowW
        self.windowH = windowH
        self.webW = webW
        self.webH = webH
        self.inboxFrame = inboxFrame
        self.workbenchFrame = workbenchFrame
        self.new1Frame = new1Frame
        self.new2Frame = new2Frame
    }

    var suffix: String {
        func countToken(_ value: Int?) -> String {
            value.map { "\(RehearsalRecordFormatter.clampOpenConversationCount($0))" } ?? "unknown"
        }
        let tokens: [String] = [
            "entry=\(entry.rawValue)",
            "nav_containers=\(countToken(navContainers))",
            "inbox_items=\(countToken(inboxItems))",
            "workbench_links=\(countToken(workbenchLinks))",
            "new_in_bar=\(countToken(newInBar))",
            "new_total=\(countToken(newTotal))",
            "lookup_path=\(lookupPath.rawValue)",
            "center_tapped=\(centerTapped ? "true" : "false")",
            "sheet_title_seen=\(sheetTitleSeen ? "true" : "false")",
            "sheet_error_seen=\(sheetErrorSeen ? "true" : "false")",
            "no_project_seen=\(noProjectSeen ? "true" : "false")",
            "last_unmet=\(lastUnmet.rawValue)",
            "plus_tap_returned=\(plusTapReturned.rawValue)",
            "sheet_ready=\(sheetReady.rawValue)",
            "back_tapped_first=\(backTappedFirst ? "true" : "false")",
            "landing_by=\(landingBy.rawValue)",
            "window_count=\(countToken(windowCount))",
            "window_valid_count=\(countToken(windowValidCount))",
            "window_w=\(windowW.rawValue)",
            "window_h=\(windowH.rawValue)",
            "web_w=\(webW.rawValue)",
            "web_h=\(webH.rawValue)",
            "inbox_frame=\(inboxFrame.rawValue)",
            "workbench_frame=\(workbenchFrame.rawValue)",
            "new1_frame=\(new1Frame.rawValue)",
            "new2_frame=\(new2Frame.rawValue)",
        ]
        return " " + tokens.joined(separator: " ")
    }
}

enum RehearsalSendDiagSource: String, CaseIterable, Equatable {
    case wait
    case probe
}

enum RehearsalSendUnmetGate: String, CaseIterable, Equatable {
    case sheetOpen = "sheet_open"
    case createFailed = "create_failed"
    case chatBack = "chat_back"
    case composerCleared = "composer_cleared"
    case marker
    case unknown
}

enum RehearsalSendTraceGate: String, CaseIterable, Equatable {
    case sheetOpen = "sheet_open"
    case createFailed = "create_failed"
    case chatBack = "chat_back"
    case composerCleared = "composer_cleared"
    case marker
    case ready
    case unknown
}

enum RehearsalComposerValueState: String, CaseIterable, Equatable {
    case nilValue = "nil"
    case empty
    case text
    case nonText = "non_text"
    case unknown
}

enum RehearsalComposerPlaceholderState: String, CaseIterable, Equatable {
    case absent
    case present
    case unknown
}

enum RehearsalComposerLenBucket: String, CaseIterable, Equatable {
    case zero = "0"
    case small = "1-9"
    case medium = "10-39"
    case large = "40+"
    case unknown

    static func bucket(utf8ByteCount: Int) -> RehearsalComposerLenBucket {
        if utf8ByteCount <= 0 { return .zero }
        if utf8ByteCount <= 9 { return .small }
        if utf8ByteCount <= 39 { return .medium }
        return .large
    }
}

enum RehearsalComposerLenExact: String, CaseIterable, Equatable {
    case zero = "0"
    case one = "1"
    case two = "2"
    case three = "3"
    case fourPlus = "4+"
    case unknown

    static func exact(utf8ByteCount: Int) -> RehearsalComposerLenExact {
        if utf8ByteCount <= 0 { return .zero }
        if utf8ByteCount == 1 { return .one }
        if utf8ByteCount == 2 { return .two }
        if utf8ByteCount == 3 { return .three }
        return .fourPlus
    }
}

enum RehearsalComposerMatchKind: String, CaseIterable, Equatable {
    case textView = "text_view"
    case textField = "text_field"
    case noMatch = "none"
    case ambiguous
}

/// Closed classification of `send_message`'s strict decisive composer-cleared check, emitted on
/// EVERY `step=send_message` record immediately after any send/composer/issue diagnostic group
/// and before any optional `issues_before=...`. Always `unknown` on `skipped`, `test_issue`,
/// `not_hittable`, or when no strict poll cleanly reached the composer check.
enum RehearsalComposerEmptyBy: String, CaseIterable, Equatable {
    case nilValue = "nil"
    case empty
    case placeholder
    case whitespace
    case notEmpty = "not_empty"
    case unknown

    var isEmpty: Bool {
        switch self {
        case .nilValue, .empty, .placeholder, .whitespace:
            return true
        case .notEmpty, .unknown:
            return false
        }
    }
}

/// Closed diagnostic group appended to `send_message failed/no_bubble` ONLY when
/// `source == .probe && firstUnmet == .composerCleared`, immediately after `send_trace=...`
/// and before any optional `issues_before=...`. Never prints, interpolates, or stores raw AX text.
struct RehearsalSendComposerDiagnostic: Equatable {
    let valueState: RehearsalComposerValueState
    let placeholderState: RehearsalComposerPlaceholderState
    let equalsAXPlaceholder: RehearsalTriState
    let matchesKnownChatPlaceholder: RehearsalTriState
    let equalsDraft: RehearsalTriState
    let valueContainsMarker: RehearsalTriState
    let composerLen: RehearsalComposerLenBucket
    let valueWhitespaceOnly: RehearsalTriState
    let valueLenExact: RehearsalComposerLenExact
    let matchKind: RehearsalComposerMatchKind?

    static let allUnknown = RehearsalSendComposerDiagnostic(
        valueState: .unknown,
        placeholderState: .unknown,
        equalsAXPlaceholder: .unknown,
        matchesKnownChatPlaceholder: .unknown,
        equalsDraft: .unknown,
        valueContainsMarker: .unknown,
        composerLen: .unknown,
        valueWhitespaceOnly: .unknown,
        valueLenExact: .unknown,
        matchKind: nil
    )

    /// Pure in-memory evaluator deriving all closed fields from a single guarded read of
    /// `box.value` and a single guarded read of `box.placeholderValue`.
    /// - `nil` / `non_text` / `unknown` value => all value comparisons, `composer_len`,
    ///   `value_whitespace_only`, and `value_len_exact` are `.unknown`.
    /// - `empty` value => `composer_len=0`, `value_whitespace_only=true`, `value_len_exact=0`,
    ///   `matches_known_chat_placeholder=false`, `equals_draft=false`, `value_contains_marker=false`;
    ///   `equals_ax_placeholder` is `.false` iff non-empty placeholder was positively read, else `.unknown`.
    /// - `equals_ax_placeholder` is `.true`/`.false` ONLY when value is a `String` AND a non-empty
    ///   AX placeholder was positively read (`absent`/`unknown` placeholder => `.unknown`).
    static func evaluate(
        valueReadSucceeded: Bool,
        stringValue: String?,
        hasNonTextValue: Bool,
        placeholderReadSucceeded: Bool,
        axPlaceholder: String?,
        draft: String,
        marker: String,
        matchesKnownChatPlaceholderText: (String) -> Bool,
        containsCaseInsensitive: (String, String) -> Bool,
        isWhitespaceOrZeroWidthOnly: (String) -> Bool,
        matchKind: RehearsalComposerMatchKind?
    ) -> RehearsalSendComposerDiagnostic {
        let placeholderState: RehearsalComposerPlaceholderState
        let nonEmptyPlaceholder: String?
        if !placeholderReadSucceeded {
            placeholderState = .unknown
            nonEmptyPlaceholder = nil
        } else if let axPlaceholder, !axPlaceholder.isEmpty {
            placeholderState = .present
            nonEmptyPlaceholder = axPlaceholder
        } else {
            placeholderState = .absent
            nonEmptyPlaceholder = nil
        }

        guard valueReadSucceeded else {
            return RehearsalSendComposerDiagnostic(
                valueState: .unknown,
                placeholderState: placeholderState,
                equalsAXPlaceholder: .unknown,
                matchesKnownChatPlaceholder: .unknown,
                equalsDraft: .unknown,
                valueContainsMarker: .unknown,
                composerLen: .unknown,
                valueWhitespaceOnly: .unknown,
                valueLenExact: .unknown,
                matchKind: matchKind
            )
        }

        if let stringValue {
            if stringValue.isEmpty {
                let equalsAX: RehearsalTriState = nonEmptyPlaceholder != nil ? .false : .unknown
                return RehearsalSendComposerDiagnostic(
                    valueState: .empty,
                    placeholderState: placeholderState,
                    equalsAXPlaceholder: equalsAX,
                    matchesKnownChatPlaceholder: .false,
                    equalsDraft: .false,
                    valueContainsMarker: .false,
                    composerLen: .zero,
                    valueWhitespaceOnly: .true,
                    valueLenExact: .zero,
                    matchKind: matchKind
                )
            }
            let utf8Bytes = stringValue.utf8.count
            let equalsAX: RehearsalTriState = nonEmptyPlaceholder.map {
                stringValue.utf8.elementsEqual($0.utf8) ? .true : .false
            } ?? .unknown
            let matchesKnown: RehearsalTriState = matchesKnownChatPlaceholderText(stringValue) ? .true : .false
            let eqDraft: RehearsalTriState = stringValue.utf8.elementsEqual(draft.utf8) ? .true : .false
            let hasMarker: RehearsalTriState = (!marker.isEmpty && containsCaseInsensitive(stringValue, marker)) ? .true : .false
            let wsOnly: RehearsalTriState = isWhitespaceOrZeroWidthOnly(stringValue) ? .true : .false
            return RehearsalSendComposerDiagnostic(
                valueState: .text,
                placeholderState: placeholderState,
                equalsAXPlaceholder: equalsAX,
                matchesKnownChatPlaceholder: matchesKnown,
                equalsDraft: eqDraft,
                valueContainsMarker: hasMarker,
                composerLen: RehearsalComposerLenBucket.bucket(utf8ByteCount: utf8Bytes),
                valueWhitespaceOnly: wsOnly,
                valueLenExact: RehearsalComposerLenExact.exact(utf8ByteCount: utf8Bytes),
                matchKind: matchKind
            )
        }

        return RehearsalSendComposerDiagnostic(
            valueState: hasNonTextValue ? .nonText : .nilValue,
            placeholderState: placeholderState,
            equalsAXPlaceholder: .unknown,
            matchesKnownChatPlaceholder: .unknown,
            equalsDraft: .unknown,
            valueContainsMarker: .unknown,
            composerLen: .unknown,
            valueWhitespaceOnly: .unknown,
            valueLenExact: .unknown,
            matchKind: matchKind
        )
    }

    /// Classifies `composer_match_kind` from the two `chatComposer` counts (`textViewCount`,
    /// `textFieldCount`). Returns `nil` (omitted on wire) on invalid counts or dynamic kind
    /// conflict with the already-located element's kind (`locatedKind`).
    static func classifyMatchKind(
        textViewCount: Int,
        textFieldCount: Int,
        locatedKind: RehearsalComposerMatchKind? = nil
    ) -> RehearsalComposerMatchKind? {
        guard textViewCount >= 0, textFieldCount >= 0 else { return nil }
        let total = textViewCount + textFieldCount
        if total == 0 {
            return .noMatch
        }
        if total > 1 {
            return .ambiguous
        }
        let observed: RehearsalComposerMatchKind = textViewCount == 1 ? .textView : .textField
        if let locatedKind,
           (locatedKind == .textView || locatedKind == .textField),
           locatedKind != observed
        {
            return nil
        }
        return observed
    }

    var suffix: String {
        var out = " value_state=\(valueState.rawValue)"
            + " placeholder_state=\(placeholderState.rawValue)"
            + " equals_ax_placeholder=\(equalsAXPlaceholder.rawValue)"
            + " matches_known_chat_placeholder=\(matchesKnownChatPlaceholder.rawValue)"
            + " equals_draft=\(equalsDraft.rawValue)"
            + " value_contains_marker=\(valueContainsMarker.rawValue)"
            + " composer_len=\(composerLen.rawValue)"
            + " value_whitespace_only=\(valueWhitespaceOnly.rawValue)"
            + " value_len_exact=\(valueLenExact.rawValue)"
        if let matchKind {
            out += " composer_match_kind=\(matchKind.rawValue)"
        }
        return out
    }
}

/// Closed diagnostic group emitted inline ONLY on `step=send_message result=failed detail=no_bubble`,
/// immediately after `detail=no_bubble` and before any optional `issues_before=...`.
/// Never contains raw text; `marker_static` is AX `staticTexts` count saturated at 9 (not proof of
/// a chat bubble or server delivery); unlocated composer is always `.unknown` (never `.false`).
struct RehearsalSendMessageDiagnostic: Equatable {
    let source: RehearsalSendDiagSource
    let sheetVisible: RehearsalTriState
    let chatBack: RehearsalTriState
    let composerEmpty: RehearsalTriState
    let markerCount: Int?
    let createFailed: RehearsalTriState
    let trace5: RehearsalSendTraceGate
    let trace15: RehearsalSendTraceGate
    let trace30: RehearsalSendTraceGate
    let composerDiagnostic: RehearsalSendComposerDiagnostic?

    init(
        source: RehearsalSendDiagSource,
        sheetVisible: RehearsalTriState,
        chatBack: RehearsalTriState,
        composerEmpty: RehearsalTriState,
        markerCount: Int?,
        createFailed: RehearsalTriState,
        trace5: RehearsalSendTraceGate,
        trace15: RehearsalSendTraceGate,
        trace30: RehearsalSendTraceGate,
        composerDiagnostic: RehearsalSendComposerDiagnostic? = nil
    ) {
        self.source = source
        self.sheetVisible = sheetVisible
        self.chatBack = chatBack
        self.composerEmpty = composerEmpty
        self.markerCount = markerCount
        self.createFailed = createFailed
        self.trace5 = trace5
        self.trace15 = trace15
        self.trace30 = trace30
        self.composerDiagnostic = composerDiagnostic
    }

    /// Evaluates the closed trace gate for one independent read-only sample following the decisive
    /// wait's exact gate priority: `create_failed > sheet_open > chat_back > composer_cleared > marker > ready`.
    /// If any earlier gate is `.unknown`, later gates must not be blamed (returning `.unknown`),
    /// with the sole exception that positive `create_failed == .true` always wins immediately.
    static func classifyTraceGate(
        createFailed: RehearsalTriState,
        sheetVisible: RehearsalTriState,
        chatBack: RehearsalTriState,
        composerEmpty: RehearsalTriState,
        markerCount: Int?
    ) -> RehearsalSendTraceGate {
        if createFailed == .true {
            return .createFailed
        }
        guard createFailed == .false else {
            return .unknown
        }
        switch sheetVisible {
        case .true:
            return .sheetOpen
        case .unknown:
            return .unknown
        case .false:
            break
        }
        switch chatBack {
        case .false:
            return .chatBack
        case .unknown:
            return .unknown
        case .true:
            break
        }
        switch composerEmpty {
        case .false:
            return .composerCleared
        case .unknown:
            return .unknown
        case .true:
            break
        }
        guard let markerCount else {
            return .unknown
        }
        return markerCount >= 1 ? .ready : .marker
    }

    /// Maps the final failed snapshot's fields to `first_unmet`; if a boundary diagnostic probe
    /// observed all gates `.ready` after the decisive wait already failed, reports `.unknown`
    /// without ever turning the failure into a pass.
    static func classifyFirstUnmet(
        createFailed: RehearsalTriState,
        sheetVisible: RehearsalTriState,
        chatBack: RehearsalTriState,
        composerEmpty: RehearsalTriState,
        markerCount: Int?
    ) -> RehearsalSendUnmetGate {
        switch classifyTraceGate(
            createFailed: createFailed,
            sheetVisible: sheetVisible,
            chatBack: chatBack,
            composerEmpty: composerEmpty,
            markerCount: markerCount
        ) {
        case .createFailed: return .createFailed
        case .sheetOpen: return .sheetOpen
        case .chatBack: return .chatBack
        case .composerCleared: return .composerCleared
        case .marker: return .marker
        case .ready, .unknown: return .unknown
        }
    }

    /// Factory for an irrevocable `create_failed` early exit from the decisive wait (`source=wait`):
    /// guarantees `create_failed=true`, `first_unmet=create_failed`, all other final fields `unknown`,
    /// and `30:unknown` without performing any extra wait or probe.
    static func earlyCreateFailed(
        trace5: RehearsalSendTraceGate,
        trace15: RehearsalSendTraceGate
    ) -> RehearsalSendMessageDiagnostic {
        RehearsalSendMessageDiagnostic(
            source: .wait,
            sheetVisible: .unknown,
            chatBack: .unknown,
            composerEmpty: .unknown,
            markerCount: nil,
            createFailed: .true,
            trace5: trace5,
            trace15: trace15,
            trace30: .unknown
        )
    }

    /// Factory for a normal 30s timeout (`source=probe`): derives BOTH `30:<gate>` and final
    /// `first_unmet` from the exact same final boundary snapshot evaluation. Attaches the
    /// `composerDiagnostic` group ONLY when `trace30 == .composerCleared` (defaulting to
    /// `.allUnknown` if omitted so all mandatory fields stay present).
    static func fromTimeoutProbe(
        sheetVisible: RehearsalTriState,
        chatBack: RehearsalTriState,
        composerEmpty: RehearsalTriState,
        markerCount: Int?,
        createFailed: RehearsalTriState,
        trace5: RehearsalSendTraceGate,
        trace15: RehearsalSendTraceGate,
        composerDiagnostic: RehearsalSendComposerDiagnostic? = nil
    ) -> RehearsalSendMessageDiagnostic {
        let clampedCount = markerCount.map(RehearsalRecordFormatter.clampSendMarkerCount)
        let trace30 = classifyTraceGate(
            createFailed: createFailed,
            sheetVisible: sheetVisible,
            chatBack: chatBack,
            composerEmpty: composerEmpty,
            markerCount: clampedCount
        )
        let resolvedComposerDiag: RehearsalSendComposerDiagnostic? =
            trace30 == .composerCleared ? (composerDiagnostic ?? .allUnknown) : nil
        return RehearsalSendMessageDiagnostic(
            source: .probe,
            sheetVisible: sheetVisible,
            chatBack: chatBack,
            composerEmpty: composerEmpty,
            markerCount: clampedCount,
            createFailed: createFailed,
            trace5: trace5,
            trace15: trace15,
            trace30: trace30,
            composerDiagnostic: resolvedComposerDiag
        )
    }

    var firstUnmet: RehearsalSendUnmetGate {
        Self.classifyFirstUnmet(
            createFailed: createFailed,
            sheetVisible: sheetVisible,
            chatBack: chatBack,
            composerEmpty: composerEmpty,
            markerCount: markerCount
        )
    }

    var suffix: String {
        let countToken = markerCount.map { "\(RehearsalRecordFormatter.clampSendMarkerCount($0))" } ?? "unknown"
        let composerSuffix = (source == .probe && firstUnmet == .composerCleared)
            ? (composerDiagnostic ?? .allUnknown).suffix
            : ""
        return " source=\(source.rawValue)"
            + " sheet_visible=\(sheetVisible.rawValue)"
            + " chat_back=\(chatBack.rawValue)"
            + " composer_empty=\(composerEmpty.rawValue)"
            + " marker_static=\(countToken)"
            + " create_failed=\(createFailed.rawValue)"
            + " first_unmet=\(firstUnmet.rawValue)"
            + " send_trace=5:\(trace5.rawValue),15:\(trace15.rawValue),30:\(trace30.rawValue)"
            + composerSuffix
    }
}

/// Authoritative production `[rehearsal]` step-record formatter called directly by
/// `ReviewRehearsalUITests.step(...)` and by the standalone Swift fixture generator.
enum RehearsalScreenOrientation: String, CaseIterable, Equatable {
    case portrait
    case landscape
    case unknown

    /// Derives orientation strictly from a valid finite non-empty App/window AX frame
    /// (never from `UIScreen`, outer iPad bounds, or `XCUIDevice.orientation`).
    static func fromFrame(width: Double, height: Double) -> RehearsalScreenOrientation {
        guard width.isFinite, height.isFinite, width > 0, height > 0 else { return .unknown }
        if width < height { return .portrait }
        if width > height { return .landscape }
        return .unknown
    }
}

/// Real failure stage inside `step(.accountAndData)` so `first_unmet` reflects the actual unmet
/// gate at failure time rather than inferring an earlier gate from post-failure reads.
enum RehearsalAccountFailureStage: Equatable {
    case switchInstance
    case avatar
    case accountSheetRow
    case privacyConfirm
    case strictIssue
    case unknown
}

/// Closed `first_unmet` token for failed `account_and_data` records.
enum RehearsalAccountEntryFirstUnmet: String, CaseIterable, Equatable {
    case switchInstance = "switch_instance"
    case avatar
    case accountSheet = "account_sheet"
    case entry
    case unknown
}

/// Closed per-field unknown attribution for `account_and_data` failure diagnostics.
/// `known` corresponds exclusively to non-unknown field values; the remaining four tokens
/// correspond exclusively to `unknown` field values.
enum RehearsalAccountFieldReason: String, CaseIterable, Equatable {
    case known
    case budgetExhausted = "budget_exhausted"
    case lateIssue = "late_issue"
    case queryError = "query_error"
    case notAttempted = "not_attempted"
}

/// Ordered 15-field attribution tuple matching the exact 15 `account_and_data` diagnostic fields
/// (`switch_instance_exists` through `first_unmet`).
struct RehearsalAccountUnknownReasons: Equatable {
    let switchInstanceExists: RehearsalAccountFieldReason
    let switchInstanceHittable: RehearsalAccountFieldReason
    let avatarExists: RehearsalAccountFieldReason
    let avatarHittable: RehearsalAccountFieldReason
    let accountSheetOpen: RehearsalAccountFieldReason
    let entryExists: RehearsalAccountFieldReason
    let entryHittable: RehearsalAccountFieldReason
    let entryEnabled: RehearsalAccountFieldReason
    let entryInWindow: RehearsalAccountFieldReason
    let windowCount: RehearsalAccountFieldReason
    let windowValidCount: RehearsalAccountFieldReason
    let sheetPresent: RehearsalAccountFieldReason
    let keyboardUp: RehearsalAccountFieldReason
    let orientation: RehearsalAccountFieldReason
    let firstUnmet: RehearsalAccountFieldReason

    static let allNotAttempted = RehearsalAccountUnknownReasons(
        switchInstanceExists: .notAttempted,
        switchInstanceHittable: .notAttempted,
        avatarExists: .notAttempted,
        avatarHittable: .notAttempted,
        accountSheetOpen: .notAttempted,
        entryExists: .notAttempted,
        entryHittable: .notAttempted,
        entryEnabled: .notAttempted,
        entryInWindow: .notAttempted,
        windowCount: .notAttempted,
        windowValidCount: .notAttempted,
        sheetPresent: .notAttempted,
        keyboardUp: .notAttempted,
        orientation: .notAttempted,
        firstUnmet: .notAttempted
    )
}

/// Closed diagnostic group emitted ONLY on `step=account_and_data result=failed`
/// (`not_hittable`, `not_found`, and `test_issue`, immediately after `detail=...` or
/// `stepIssue` and before any optional `issues_before=...`). Never prints coordinates or raw text.
struct RehearsalAccountAndDataDiagnostic: Equatable {
    let switchInstanceExists: RehearsalTriState
    let switchInstanceHittable: RehearsalTriState
    let avatarExists: RehearsalTriState
    let avatarHittable: RehearsalTriState
    let accountSheetOpen: RehearsalTriState
    let entryExists: RehearsalTriState
    let entryHittable: RehearsalTriState
    let entryEnabled: RehearsalTriState
    let entryInWindow: RehearsalTriState
    let windowCount: Int?
    let windowValidCount: Int?
    let sheetPresent: RehearsalTriState
    let keyboardUp: RehearsalTriState
    let orientation: RehearsalScreenOrientation
    let firstUnmet: RehearsalAccountEntryFirstUnmet
    let unknownReasons: RehearsalAccountUnknownReasons
    let actionTimeStrictIssue: Bool

    init(
        switchInstanceExists: RehearsalTriState,
        switchInstanceHittable: RehearsalTriState,
        avatarExists: RehearsalTriState,
        avatarHittable: RehearsalTriState,
        accountSheetOpen: RehearsalTriState,
        entryExists: RehearsalTriState,
        entryHittable: RehearsalTriState,
        entryEnabled: RehearsalTriState,
        entryInWindow: RehearsalTriState,
        windowCount: Int?,
        windowValidCount: Int?,
        sheetPresent: RehearsalTriState,
        keyboardUp: RehearsalTriState,
        orientation: RehearsalScreenOrientation,
        firstUnmet: RehearsalAccountEntryFirstUnmet,
        unknownReasons: RehearsalAccountUnknownReasons? = nil,
        actionTimeStrictIssue: Bool = false
    ) {
        self.switchInstanceExists = switchInstanceExists
        self.switchInstanceHittable = switchInstanceHittable
        self.avatarExists = avatarExists
        self.avatarHittable = avatarHittable
        self.accountSheetOpen = accountSheetOpen
        self.entryExists = entryExists
        self.entryHittable = entryHittable
        self.entryEnabled = entryEnabled
        self.entryInWindow = entryInWindow
        self.windowCount = windowCount
        self.windowValidCount = windowValidCount
        self.sheetPresent = sheetPresent
        self.keyboardUp = keyboardUp
        self.orientation = orientation
        self.firstUnmet = firstUnmet
        self.actionTimeStrictIssue = actionTimeStrictIssue
        if let unknownReasons {
            self.unknownReasons = unknownReasons
        } else {
            func defaultReason(isKnown: Bool) -> RehearsalAccountFieldReason {
                isKnown ? .known : .notAttempted
            }
            self.unknownReasons = RehearsalAccountUnknownReasons(
                switchInstanceExists: defaultReason(isKnown: switchInstanceExists != .unknown),
                switchInstanceHittable: defaultReason(isKnown: switchInstanceHittable != .unknown),
                avatarExists: defaultReason(isKnown: avatarExists != .unknown),
                avatarHittable: defaultReason(isKnown: avatarHittable != .unknown),
                accountSheetOpen: defaultReason(isKnown: accountSheetOpen != .unknown),
                entryExists: defaultReason(isKnown: entryExists != .unknown),
                entryHittable: defaultReason(isKnown: entryHittable != .unknown),
                entryEnabled: defaultReason(isKnown: entryEnabled != .unknown),
                entryInWindow: defaultReason(isKnown: entryInWindow != .unknown),
                windowCount: defaultReason(isKnown: windowCount.map { $0 >= 0 } ?? false),
                windowValidCount: defaultReason(isKnown: windowValidCount.map { $0 >= 0 } ?? false),
                sheetPresent: defaultReason(isKnown: sheetPresent != .unknown),
                keyboardUp: defaultReason(isKnown: keyboardUp != .unknown),
                orientation: defaultReason(isKnown: orientation != .unknown),
                firstUnmet: defaultReason(isKnown: firstUnmet != .unknown)
            )
        }
    }

    static let allUnknown = RehearsalAccountAndDataDiagnostic(
        switchInstanceExists: .unknown,
        switchInstanceHittable: .unknown,
        avatarExists: .unknown,
        avatarHittable: .unknown,
        accountSheetOpen: .unknown,
        entryExists: .unknown,
        entryHittable: .unknown,
        entryEnabled: .unknown,
        entryInWindow: .unknown,
        windowCount: nil,
        windowValidCount: nil,
        sheetPresent: .unknown,
        keyboardUp: .unknown,
        orientation: .unknown,
        firstUnmet: .unknown,
        unknownReasons: .allNotAttempted
    )

    /// Fallback when `step(.accountAndData)` never entered its body due to a between-steps strict
    /// issue (all 14 probes `not_attempted`; `first_unmet` forced to `unknown` / `late_issue`).
    static let allUnknownBetweenSteps = RehearsalAccountAndDataDiagnostic(
        switchInstanceExists: .unknown,
        switchInstanceHittable: .unknown,
        avatarExists: .unknown,
        avatarHittable: .unknown,
        accountSheetOpen: .unknown,
        entryExists: .unknown,
        entryHittable: .unknown,
        entryEnabled: .unknown,
        entryInWindow: .unknown,
        windowCount: nil,
        windowValidCount: nil,
        sheetPresent: .unknown,
        keyboardUp: .unknown,
        orientation: .unknown,
        firstUnmet: .unknown,
        unknownReasons: RehearsalAccountUnknownReasons(
            switchInstanceExists: .notAttempted,
            switchInstanceHittable: .notAttempted,
            avatarExists: .notAttempted,
            avatarHittable: .notAttempted,
            accountSheetOpen: .notAttempted,
            entryExists: .notAttempted,
            entryHittable: .notAttempted,
            entryEnabled: .notAttempted,
            entryInWindow: .notAttempted,
            windowCount: .notAttempted,
            windowValidCount: .notAttempted,
            sheetPresent: .notAttempted,
            keyboardUp: .notAttempted,
            orientation: .notAttempted,
            firstUnmet: .lateIssue
        )
    )

    static func formatCount(_ count: Int?) -> String {
        guard let count, count >= 0 else { return "unknown" }
        return "\(min(9, count))"
    }

    /// Pure classifier for pre-probe short-circuiting (`late_issue` before `budget_exhausted`).
    static func classifyPreProbeSkip(
        outerIssueCount: Int,
        snapshotEntryIssues: Int,
        now: Double,
        deadline: Double
    ) -> RehearsalAccountFieldReason? {
        if outerIssueCount != snapshotEntryIssues {
            return .lateIssue
        }
        if !now.isFinite || !deadline.isFinite || now >= deadline {
            return .budgetExhausted
        }
        return nil
    }

    /// Pure classifier for an executed isolated `runDiagnosticObservation` probe:
    /// 1) `hadDiagnosticIssue` -> `.queryError` (takes priority over timeout on THAT probe),
    /// 2) `outerIssueCount != snapshotEntryIssues` -> `.lateIssue`,
    /// 3) `timedOut` (`now >= deadline` or compound mid-probe expiry) -> `.budgetExhausted`,
    /// 4) otherwise `.known`.
    static func classifyPostProbeOutcome(
        hadDiagnosticIssue: Bool,
        outerIssueCount: Int,
        snapshotEntryIssues: Int,
        timedOut: Bool
    ) -> RehearsalAccountFieldReason {
        if hadDiagnosticIssue {
            return .queryError
        }
        if outerIssueCount != snapshotEntryIssues {
            return .lateIssue
        }
        if timedOut {
            return .budgetExhausted
        }
        return .known
    }

    /// Derives `entry_in_window` reason when element or reference geometry is missing/invalid
    /// (empty/non-finite geometry returned cleanly from AX is explicitly classified `.queryError`).
    static func deriveEntryInWindowReason(
        value: RehearsalTriState,
        elementFrameReason: RehearsalAccountFieldReason,
        referenceFrameReason: RehearsalAccountFieldReason
    ) -> RehearsalAccountFieldReason {
        guard value == .unknown else { return .known }
        if elementFrameReason != .known { return elementFrameReason }
        if referenceFrameReason != .known { return referenceFrameReason }
        return .queryError
    }

    /// Derives `orientation` reason: valid non-square frame -> `.known`, valid square frame
    /// (premise valid but neither portrait nor landscape) -> `.notAttempted`, missing/invalid
    /// reference frame -> `referenceFrameReason`.
    static func deriveOrientationReason(
        value: RehearsalScreenOrientation,
        referenceFrameValid: Bool,
        referenceFrameReason: RehearsalAccountFieldReason
    ) -> RehearsalAccountFieldReason {
        guard value == .unknown else { return .known }
        if referenceFrameValid { return .notAttempted }
        return referenceFrameReason == .known ? .queryError : referenceFrameReason
    }

    /// Pure boolean intersection of valid finite non-empty element and reference window frames.
    /// Returns `.unknown` whenever either rect is missing, non-finite, or empty (`<= 0`).
    static func frameIntersectsWindow(
        elementMinX: Double,
        elementMinY: Double,
        elementWidth: Double,
        elementHeight: Double,
        windowMinX: Double,
        windowMinY: Double,
        windowWidth: Double,
        windowHeight: Double
    ) -> RehearsalTriState {
        guard elementMinX.isFinite, elementMinY.isFinite,
              elementWidth.isFinite, elementHeight.isFinite,
              elementWidth > 0, elementHeight > 0,
              windowMinX.isFinite, windowMinY.isFinite,
              windowWidth.isFinite, windowHeight.isFinite,
              windowWidth > 0, windowHeight > 0 else {
            return .unknown
        }
        let overlapMinX = max(elementMinX, windowMinX)
        let overlapMaxX = min(elementMinX + elementWidth, windowMinX + windowWidth)
        let overlapMinY = max(elementMinY, windowMinY)
        let overlapMaxY = min(elementMinY + elementHeight, windowMinY + windowHeight)
        return (overlapMaxX > overlapMinX && overlapMaxY > overlapMinY) ? .true : .false
    }

    /// Maps the actual failure stage (plus independent `account_sheet_open` evidence when failing
    /// on the post-tap `"Account and data"` row) to `first_unmet`. Never attributes a later failure
    /// back to an earlier pre-sheet gate, and returns `.unknown` whenever evidence is insufficient.
    static func resolveFirstUnmet(
        stage: RehearsalAccountFailureStage,
        accountSheetOpen: RehearsalTriState
    ) -> RehearsalAccountEntryFirstUnmet {
        switch stage {
        case .switchInstance:
            return .switchInstance
        case .avatar:
            return .avatar
        case .accountSheetRow:
            switch accountSheetOpen {
            case .false:
                return .accountSheet
            case .true:
                return .entry
            case .unknown:
                return .unknown
            }
        case .privacyConfirm:
            return .entry
        case .strictIssue, .unknown:
            return .unknown
        }
    }

    static func resolveFirstUnmetReason(
        stage: RehearsalAccountFailureStage,
        accountSheetOpen: RehearsalTriState,
        accountSheetOpenReason: RehearsalAccountFieldReason,
        sawLateOuterIssue: Bool = false
    ) -> RehearsalAccountFieldReason {
        switch stage {
        case .switchInstance, .avatar, .privacyConfirm:
            return .known
        case .accountSheetRow:
            if accountSheetOpen == .unknown {
                return accountSheetOpenReason == .known ? .notAttempted : accountSheetOpenReason
            }
            return .known
        case .strictIssue:
            // An original strict issue during the action happened before the snapshot and is not
            // late to it (`not_attempted` unless a subsequent outer issue arrived mid-snapshot).
            return sawLateOuterIssue ? .lateIssue : .notAttempted
        case .unknown:
            return .notAttempted
        }
    }

    /// Formats the 15-field diagnostic suffix plus `account_unknowns=<15 comma-separated reasons>`.
    /// Enforces `known` <-> non-unknown and non-`known` <-> unknown structurally. When `detail` is
    /// `test_issue` (`forcingUnknownFirstUnmet == true`):
    /// - Preserves `first_unmet=unknown` + `not_attempted` when the locked stage was already
    ///   action-time `strictIssue` with no late invalidation;
    /// - Otherwise resets ONLY `first_unmet` to `unknown` + `late_issue` (covering both between-
    ///   steps strict issues and late outer promotions of a known-stage snapshot) while preserving
    ///   all 14 other observed values and their original unknown reasons.
    func suffix(forcingUnknownFirstUnmet: Bool) -> String {
        let effectiveFirstUnmet: RehearsalAccountEntryFirstUnmet =
            forcingUnknownFirstUnmet ? .unknown : firstUnmet
        func align(_ isKnown: Bool, _ raw: RehearsalAccountFieldReason) -> String {
            if isKnown {
                return RehearsalAccountFieldReason.known.rawValue
            }
            return (raw == .known ? RehearsalAccountFieldReason.notAttempted : raw).rawValue
        }
        let firstUnmetReason: String
        if forcingUnknownFirstUnmet {
            if actionTimeStrictIssue && unknownReasons.firstUnmet == .notAttempted {
                firstUnmetReason = RehearsalAccountFieldReason.notAttempted.rawValue
            } else {
                firstUnmetReason = RehearsalAccountFieldReason.lateIssue.rawValue
            }
        } else {
            firstUnmetReason = align(effectiveFirstUnmet != .unknown, unknownReasons.firstUnmet)
        }
        let reasonsList = [
            align(switchInstanceExists != .unknown, unknownReasons.switchInstanceExists),
            align(switchInstanceHittable != .unknown, unknownReasons.switchInstanceHittable),
            align(avatarExists != .unknown, unknownReasons.avatarExists),
            align(avatarHittable != .unknown, unknownReasons.avatarHittable),
            align(accountSheetOpen != .unknown, unknownReasons.accountSheetOpen),
            align(entryExists != .unknown, unknownReasons.entryExists),
            align(entryHittable != .unknown, unknownReasons.entryHittable),
            align(entryEnabled != .unknown, unknownReasons.entryEnabled),
            align(entryInWindow != .unknown, unknownReasons.entryInWindow),
            align(windowCount.map { $0 >= 0 } ?? false, unknownReasons.windowCount),
            align(windowValidCount.map { $0 >= 0 } ?? false, unknownReasons.windowValidCount),
            align(sheetPresent != .unknown, unknownReasons.sheetPresent),
            align(keyboardUp != .unknown, unknownReasons.keyboardUp),
            align(orientation != .unknown, unknownReasons.orientation),
            firstUnmetReason,
        ].joined(separator: ",")
        return " switch_instance_exists=\(switchInstanceExists.rawValue)"
            + " switch_instance_hittable=\(switchInstanceHittable.rawValue)"
            + " avatar_exists=\(avatarExists.rawValue)"
            + " avatar_hittable=\(avatarHittable.rawValue)"
            + " account_sheet_open=\(accountSheetOpen.rawValue)"
            + " entry_exists=\(entryExists.rawValue)"
            + " entry_hittable=\(entryHittable.rawValue)"
            + " entry_enabled=\(entryEnabled.rawValue)"
            + " entry_in_window=\(entryInWindow.rawValue)"
            + " window_count=\(Self.formatCount(windowCount))"
            + " window_valid_count=\(Self.formatCount(windowValidCount))"
            + " sheet_present=\(sheetPresent.rawValue)"
            + " keyboard_up=\(keyboardUp.rawValue)"
            + " orientation=\(orientation.rawValue)"
            + " first_unmet=\(effectiveFirstUnmet.rawValue)"
            + " account_unknowns=\(reasonsList)"
    }

    var suffix: String {
        suffix(forcingUnknownFirstUnmet: false)
    }
}

enum RehearsalSendNotHittableTarget: String, CaseIterable, Equatable {
    case composer
    case sendButton = "send_button"
}

enum RehearsalSendBy: String, CaseIterable, Equatable {
    case hittable
    case coordinate
}

enum RehearsalSendTapMetric: Equatable {
    case unknown
    case pt(Int)

    static let minPt = 0
    static let maxPt = 2_000

    static func rounded(_ raw: Double) -> RehearsalSendTapMetric {
        guard raw.isFinite else { return .unknown }
        let value = raw.rounded()
        guard value.isFinite,
              value >= Double(minPt),
              value <= Double(maxPt) else {
            return .unknown
        }
        return .pt(Int(value))
    }

    var rawValue: String {
        switch self {
        case .unknown:
            return "unknown"
        case .pt(let n):
            return "\(min(Self.maxPt, max(Self.minPt, n)))"
        }
    }
}

enum RehearsalSendBeforeTapShot: String, CaseIterable, Equatable {
    case ok
    case withheld
}

/// Closed 10-field Send tap geometry + frame-settling + before-tap-screenshot group emitted on
/// `step=send_message` whenever `result == .failed` or `send_by == .coordinate`.
/// All integer point metrics are bounded to `0...2000` (rounded to 1pt) or `unknown`.
struct RehearsalSendTapGeometry: Equatable {
    let sendTapX: RehearsalSendTapMetric
    let sendTapY: RehearsalSendTapMetric
    let sendFrameX: RehearsalSendTapMetric
    let sendFrameY: RehearsalSendTapMetric
    let sendFrameW: RehearsalSendTapMetric
    let sendFrameH: RehearsalSendTapMetric
    let windowW: RehearsalSendTapMetric
    let windowH: RehearsalSendTapMetric
    let sendFrameSettled: RehearsalTriState
    let sendBeforeTapShot: RehearsalSendBeforeTapShot

    static func allUnknown(
        beforeTapShot: RehearsalSendBeforeTapShot = .withheld
    ) -> RehearsalSendTapGeometry {
        RehearsalSendTapGeometry(
            sendTapX: .unknown,
            sendTapY: .unknown,
            sendFrameX: .unknown,
            sendFrameY: .unknown,
            sendFrameW: .unknown,
            sendFrameH: .unknown,
            windowW: .unknown,
            windowH: .unknown,
            sendFrameSettled: .unknown,
            sendBeforeTapShot: beforeTapShot
        )
    }

    static func fromFrames(
        buttonMinX: Double?,
        buttonMinY: Double?,
        buttonWidth: Double?,
        buttonHeight: Double?,
        windowWidth: Double?,
        windowHeight: Double?,
        settled: RehearsalTriState,
        beforeTapShot: RehearsalSendBeforeTapShot
    ) -> RehearsalSendTapGeometry {
        let tapX: RehearsalSendTapMetric
        let tapY: RehearsalSendTapMetric
        let frameX: RehearsalSendTapMetric
        let frameY: RehearsalSendTapMetric
        let frameW: RehearsalSendTapMetric
        let frameH: RehearsalSendTapMetric
        if let bx = buttonMinX, let by = buttonMinY, let bw = buttonWidth, let bh = buttonHeight,
           bx.isFinite, by.isFinite, bw.isFinite, bh.isFinite, bw > 0, bh > 0,
           (bx + bw).isFinite, (by + bh).isFinite
        {
            let rawTapX = RehearsalSendTapMetric.rounded(bx + bw / 2.0)
            let rawTapY = RehearsalSendTapMetric.rounded(by + bh / 2.0)
            if rawTapX != .unknown, rawTapY != .unknown {
                tapX = rawTapX
                tapY = rawTapY
            } else {
                tapX = .unknown
                tapY = .unknown
            }
            frameX = RehearsalSendTapMetric.rounded(bx)
            frameY = RehearsalSendTapMetric.rounded(by)
            frameW = RehearsalSendTapMetric.rounded(bw)
            frameH = RehearsalSendTapMetric.rounded(bh)
        } else {
            tapX = .unknown
            tapY = .unknown
            frameX = .unknown
            frameY = .unknown
            frameW = .unknown
            frameH = .unknown
        }

        let winW: RehearsalSendTapMetric
        let winH: RehearsalSendTapMetric
        if let ww = windowWidth, let wh = windowHeight, ww.isFinite, wh.isFinite, ww > 0, wh > 0 {
            let rawW = RehearsalSendTapMetric.rounded(ww)
            let rawH = RehearsalSendTapMetric.rounded(wh)
            if rawW != .unknown, rawH != .unknown {
                winW = rawW
                winH = rawH
            } else {
                winW = .unknown
                winH = .unknown
            }
        } else {
            winW = .unknown
            winH = .unknown
        }

        return RehearsalSendTapGeometry(
            sendTapX: tapX,
            sendTapY: tapY,
            sendFrameX: frameX,
            sendFrameY: frameY,
            sendFrameW: frameW,
            sendFrameH: frameH,
            windowW: winW,
            windowH: winH,
            sendFrameSettled: settled,
            sendBeforeTapShot: beforeTapShot
        )
    }

    func withBeforeTapShot(_ shot: RehearsalSendBeforeTapShot) -> RehearsalSendTapGeometry {
        RehearsalSendTapGeometry(
            sendTapX: sendTapX,
            sendTapY: sendTapY,
            sendFrameX: sendFrameX,
            sendFrameY: sendFrameY,
            sendFrameW: sendFrameW,
            sendFrameH: sendFrameH,
            windowW: windowW,
            windowH: windowH,
            sendFrameSettled: sendFrameSettled,
            sendBeforeTapShot: shot
        )
    }

    var suffix: String {
        let effectiveTapX: RehearsalSendTapMetric = (sendTapX != .unknown && sendTapY != .unknown) ? sendTapX : .unknown
        let effectiveTapY: RehearsalSendTapMetric = (sendTapX != .unknown && sendTapY != .unknown) ? sendTapY : .unknown
        let effectiveWinW: RehearsalSendTapMetric = (windowW != .unknown && windowH != .unknown) ? windowW : .unknown
        let effectiveWinH: RehearsalSendTapMetric = (windowW != .unknown && windowH != .unknown) ? windowH : .unknown
        return " send_tap_x=\(effectiveTapX.rawValue)"
            + " send_tap_y=\(effectiveTapY.rawValue)"
            + " send_frame_x=\(sendFrameX.rawValue)"
            + " send_frame_y=\(sendFrameY.rawValue)"
            + " send_frame_w=\(sendFrameW.rawValue)"
            + " send_frame_h=\(sendFrameH.rawValue)"
            + " window_w=\(effectiveWinW.rawValue)"
            + " window_h=\(effectiveWinH.rawValue)"
            + " send_frame_settled=\(sendFrameSettled.rawValue)"
            + " send_before_tap_shot=\(sendBeforeTapShot.rawValue)"
    }
}

enum RehearsalSendNotHittableStage: String, CaseIterable, Equatable {
    case composerInspect = "composer_inspect"
    case composerTap = "composer_tap"
    case composerDraft = "composer_draft"
    case sendTap = "send_tap"

    var target: RehearsalSendNotHittableTarget {
        switch self {
        case .composerInspect, .composerTap, .composerDraft:
            return .composer
        case .sendTap:
            return .sendButton
        }
    }
}

enum RehearsalSendComposerCount: String, CaseIterable, Equatable {
    case zero = "0"
    case one = "1"
    case ambiguous
    case unknown

    static func classify(_ count: Int?) -> RehearsalSendComposerCount {
        guard let count, count >= 0 else { return .unknown }
        if count == 0 { return .zero }
        if count == 1 { return .one }
        return .ambiguous
    }
}

/// Ordered 12-field attribution tuple matching the probed fields of `RehearsalSendNotHittableDiagnostic`
/// (`exists` through `scroll_needed`). Reuses `RehearsalAccountFieldReason`.
struct RehearsalSendNotHittableUnknownReasons: Equatable {
    let exists: RehearsalAccountFieldReason
    let hittable: RehearsalAccountFieldReason
    let enabled: RehearsalAccountFieldReason
    let inWindow: RehearsalAccountFieldReason
    let inViewport: RehearsalAccountFieldReason
    let keyboardUp: RehearsalAccountFieldReason
    let coveredByKeyboard: RehearsalAccountFieldReason
    let coveredByTabbar: RehearsalAccountFieldReason
    let coveredByCards: RehearsalAccountFieldReason
    let composerCount: RehearsalAccountFieldReason
    let homeCardsPresent: RehearsalAccountFieldReason
    let scrollNeeded: RehearsalAccountFieldReason

    static let allNotAttempted = RehearsalSendNotHittableUnknownReasons(
        exists: .notAttempted,
        hittable: .notAttempted,
        enabled: .notAttempted,
        inWindow: .notAttempted,
        inViewport: .notAttempted,
        keyboardUp: .notAttempted,
        coveredByKeyboard: .notAttempted,
        coveredByTabbar: .notAttempted,
        coveredByCards: .notAttempted,
        composerCount: .notAttempted,
        homeCardsPresent: .notAttempted,
        scrollNeeded: .notAttempted
    )
}

/// Closed diagnostic group emitted ONLY on `step=send_message result=failed detail=not_hittable`,
/// immediately after `detail=not_hittable` and before `composer_empty_by=unknown` and any optional
/// `issues_before=...`. Never prints coordinates, labels, or raw text.
struct RehearsalSendNotHittableDiagnostic: Equatable {
    let stage: RehearsalSendNotHittableStage
    let exists: RehearsalTriState
    let hittable: RehearsalTriState
    let enabled: RehearsalTriState
    let inWindow: RehearsalTriState
    let inViewport: RehearsalTriState
    let keyboardUp: RehearsalTriState
    let coveredByKeyboard: RehearsalTriState
    let coveredByTabbar: RehearsalTriState
    let coveredByCards: RehearsalTriState
    let composerCount: RehearsalSendComposerCount
    let homeCardsPresent: RehearsalTriState
    let scrollNeeded: RehearsalTriState
    let unknownReasons: RehearsalSendNotHittableUnknownReasons

    var target: RehearsalSendNotHittableTarget { stage.target }

    init(
        stage: RehearsalSendNotHittableStage,
        exists: RehearsalTriState,
        hittable: RehearsalTriState,
        enabled: RehearsalTriState,
        inWindow: RehearsalTriState,
        inViewport: RehearsalTriState,
        keyboardUp: RehearsalTriState,
        coveredByKeyboard: RehearsalTriState,
        coveredByTabbar: RehearsalTriState,
        coveredByCards: RehearsalTriState,
        composerCount: RehearsalSendComposerCount,
        homeCardsPresent: RehearsalTriState,
        scrollNeeded: RehearsalTriState,
        unknownReasons: RehearsalSendNotHittableUnknownReasons? = nil
    ) {
        self.stage = stage
        self.exists = exists
        self.hittable = hittable
        self.enabled = enabled
        self.inWindow = inWindow
        self.inViewport = inViewport
        self.keyboardUp = keyboardUp
        self.coveredByKeyboard = coveredByKeyboard
        self.coveredByTabbar = coveredByTabbar
        self.coveredByCards = coveredByCards
        self.composerCount = composerCount
        self.homeCardsPresent = homeCardsPresent
        self.scrollNeeded = scrollNeeded
        if let unknownReasons {
            self.unknownReasons = unknownReasons
        } else {
            func defaultReason(isKnown: Bool) -> RehearsalAccountFieldReason {
                isKnown ? .known : .notAttempted
            }
            self.unknownReasons = RehearsalSendNotHittableUnknownReasons(
                exists: defaultReason(isKnown: exists != .unknown),
                hittable: defaultReason(isKnown: hittable != .unknown),
                enabled: defaultReason(isKnown: enabled != .unknown),
                inWindow: defaultReason(isKnown: inWindow != .unknown),
                inViewport: defaultReason(isKnown: inViewport != .unknown),
                keyboardUp: defaultReason(isKnown: keyboardUp != .unknown),
                coveredByKeyboard: defaultReason(isKnown: coveredByKeyboard != .unknown),
                coveredByTabbar: defaultReason(isKnown: coveredByTabbar != .unknown),
                coveredByCards: defaultReason(isKnown: coveredByCards != .unknown),
                composerCount: defaultReason(isKnown: composerCount != .unknown),
                homeCardsPresent: defaultReason(isKnown: homeCardsPresent != .unknown),
                scrollNeeded: defaultReason(isKnown: scrollNeeded != .unknown)
            )
        }
    }

    static func allUnknown(stage: RehearsalSendNotHittableStage) -> RehearsalSendNotHittableDiagnostic {
        RehearsalSendNotHittableDiagnostic(
            stage: stage,
            exists: .unknown,
            hittable: .unknown,
            enabled: .unknown,
            inWindow: .unknown,
            inViewport: .unknown,
            keyboardUp: .unknown,
            coveredByKeyboard: .unknown,
            coveredByTabbar: .unknown,
            coveredByCards: .unknown,
            composerCount: .unknown,
            homeCardsPresent: .unknown,
            scrollNeeded: .unknown,
            unknownReasons: .allNotAttempted
        )
    }

    /// Pure finite positive rect overlap check (open-interval intersection on both X and Y).
    static func framesIntersect(
        ax: Double, ay: Double, aw: Double, ah: Double,
        bx: Double, by: Double, bw: Double, bh: Double
    ) -> RehearsalTriState {
        let aMaxX = ax + aw
        let aMaxY = ay + ah
        let bMaxX = bx + bw
        let bMaxY = by + bh
        guard ax.isFinite, ay.isFinite, aw.isFinite, ah.isFinite,
              bx.isFinite, by.isFinite, bw.isFinite, bh.isFinite,
              aMaxX.isFinite, aMaxY.isFinite, bMaxX.isFinite, bMaxY.isFinite,
              aw > 0, ah > 0, bw > 0, bh > 0 else {
            return .unknown
        }
        let overlapsX = ax < bMaxX && aMaxX > bx
        let overlapsY = ay < bMaxY && aMaxY > by
        return (overlapsX && overlapsY) ? .true : .false
    }

    /// Pure check whether an element's bottom edge (`elementMinY + elementHeight`) extends past
    /// the window's bottom edge (`windowMinY + windowHeight`).
    static func frameScrollNeeded(
        elementMinY: Double, elementHeight: Double,
        windowMinY: Double, windowHeight: Double
    ) -> RehearsalTriState {
        let elemMaxY = elementMinY + elementHeight
        let winMaxY = windowMinY + windowHeight
        guard elementMinY.isFinite, elementHeight.isFinite,
              windowMinY.isFinite, windowHeight.isFinite,
              elemMaxY.isFinite, winMaxY.isFinite,
              elementHeight > 0, windowHeight > 0 else {
            return .unknown
        }
        return elemMaxY > winMaxY ? .true : .false
    }

    /// Pure check whether an element's frame lies completely within the WebView visible viewport
    /// frame (within `tolerancePt` on all four edges). Returns `.unknown` whenever either rect is
    /// missing, non-finite, or empty (`<= 0`).
    static func frameContainedInViewport(
        elementMinX: Double, elementMinY: Double, elementWidth: Double, elementHeight: Double,
        viewportMinX: Double, viewportMinY: Double, viewportWidth: Double, viewportHeight: Double,
        tolerancePt: Double = 1.0
    ) -> RehearsalTriState {
        let elMaxX = elementMinX + elementWidth
        let elMaxY = elementMinY + elementHeight
        let vpMaxX = viewportMinX + viewportWidth
        let vpMaxY = viewportMinY + viewportHeight
        guard elementMinX.isFinite, elementMinY.isFinite, elementWidth.isFinite, elementHeight.isFinite,
              viewportMinX.isFinite, viewportMinY.isFinite, viewportWidth.isFinite, viewportHeight.isFinite,
              elMaxX.isFinite, elMaxY.isFinite, vpMaxX.isFinite, vpMaxY.isFinite,
              tolerancePt.isFinite, tolerancePt >= 0,
              elementWidth > 0, elementHeight > 0, viewportWidth > 0, viewportHeight > 0 else {
            return .unknown
        }
        let contained = elementMinX >= viewportMinX - tolerancePt
            && elementMinY >= viewportMinY - tolerancePt
            && elMaxX <= vpMaxX + tolerancePt
            && elMaxY <= vpMaxY + tolerancePt
        return contained ? .true : .false
    }

    /// Multi-source conservative keyboard coverage check combining:
    /// (a) `app.keyboards` frame intersection when available, and
    /// (b) the WebView visible bottom edge (`KeyboardViewportLayoutController` shrinks WebView's
    ///     bottom constraint to the keyboard/QuickPath-intro panel top, so `element.maxY >
    ///     viewport.maxY + tolerancePt` while the keyboard is up — or while the viewport is shrunk
    ///     by >= 100pt relative to the window even if a system QuickPath intro sheet hides
    ///     `app.keyboards` — proves keyboard clipping).
    /// Returns `.true` if ANY source proves overlap/clipping, `.false` only when sources agree no
    /// overlap exists, and `.unknown` conservatively when neither proves overlap and a needed
    /// frame could not be read.
    static func isCoveredByKeyboard(
        elementMinX: Double, elementMinY: Double, elementWidth: Double, elementHeight: Double,
        keyboardUp: RehearsalTriState,
        keyboardMinX: Double?, keyboardMinY: Double?, keyboardWidth: Double?, keyboardHeight: Double?,
        viewportMinY: Double?, viewportHeight: Double?,
        windowMinY: Double?, windowHeight: Double?,
        tolerancePt: Double = 1.0
    ) -> RehearsalTriState {
        let elMaxX = elementMinX + elementWidth
        let elMaxY = elementMinY + elementHeight
        let validElement = elementMinX.isFinite && elementMinY.isFinite
            && elementWidth.isFinite && elementHeight.isFinite
            && elMaxX.isFinite && elMaxY.isFinite
            && elementWidth > 0 && elementHeight > 0
            && tolerancePt.isFinite && tolerancePt >= 0

        let viewportMaxY: Double?
        if let vpY = viewportMinY, let vpH = viewportHeight,
           vpY.isFinite, vpH.isFinite, vpH > 0, (vpY + vpH).isFinite
        {
            viewportMaxY = vpY + vpH
        } else {
            viewportMaxY = nil
        }

        let windowMaxY: Double?
        if let winY = windowMinY, let winH = windowHeight,
           winY.isFinite, winH.isFinite, winH > 0, (winY + winH).isFinite
        {
            windowMaxY = winY + winH
        } else {
            windowMaxY = nil
        }

        let clippedBelowViewport: RehearsalTriState
        if validElement, let vpMaxY = viewportMaxY {
            clippedBelowViewport = elMaxY > vpMaxY + tolerancePt ? .true : .false
        } else {
            clippedBelowViewport = .unknown
        }

        let viewportHasKeyboardInset: Bool
        if let vpMaxY = viewportMaxY, let winMaxY = windowMaxY {
            viewportHasKeyboardInset = (winMaxY - vpMaxY) >= 100.0
        } else {
            viewportHasKeyboardInset = false
        }

        switch keyboardUp {
        case .false:
            if clippedBelowViewport == .true && viewportHasKeyboardInset {
                return .true
            }
            return .false
        case .unknown:
            if clippedBelowViewport == .true && viewportHasKeyboardInset {
                return .true
            }
            return .unknown
        case .true:
            guard validElement else { return .unknown }
            let kbHit: RehearsalTriState
            if let kx = keyboardMinX, let ky = keyboardMinY, let kw = keyboardWidth, let kh = keyboardHeight {
                kbHit = framesIntersect(
                    ax: elementMinX, ay: elementMinY, aw: elementWidth, ah: elementHeight,
                    bx: kx, by: ky, bw: kw, bh: kh
                )
            } else {
                kbHit = .unknown
            }
            if kbHit == .true || clippedBelowViewport == .true {
                return .true
            }
            if kbHit == .false && clippedBelowViewport == .false {
                return .false
            }
            return .unknown
        }
    }

    static func deriveDerivedReason(
        value: RehearsalTriState,
        primaryReason: RehearsalAccountFieldReason,
        secondaryReason: RehearsalAccountFieldReason
    ) -> RehearsalAccountFieldReason {
        RehearsalAccountAndDataDiagnostic.deriveEntryInWindowReason(
            value: value,
            elementFrameReason: primaryReason,
            referenceFrameReason: secondaryReason
        )
    }

    /// Pure-Foundation gate for `send_message`'s single center-coordinate tap fallback on the
    /// `home_composer` path: returns `true` ONLY when `send_tap` proves `exists=true`,
    /// `hittable=false`, `enabled=true`, `in_window=true`, `in_viewport=true`,
    /// `covered_by_keyboard=false`, `covered_by_tabbar=false`, `covered_by_cards=false`, and every
    /// underlying reading is strictly `.known` (zero `unknown`, `budget_exhausted`, `late_issue`,
    /// `query_error`, or `not_attempted`).
    var allowsSendCoordinateFallback: Bool {
        stage == .sendTap
            && exists == .true
            && hittable == .false
            && enabled == .true
            && inWindow == .true
            && inViewport == .true
            && keyboardUp != .unknown
            && coveredByKeyboard == .false
            && coveredByTabbar == .false
            && coveredByCards == .false
            && homeCardsPresent != .unknown
            && unknownReasons.exists == .known
            && unknownReasons.hittable == .known
            && unknownReasons.enabled == .known
            && unknownReasons.inWindow == .known
            && unknownReasons.inViewport == .known
            && unknownReasons.keyboardUp == .known
            && unknownReasons.coveredByKeyboard == .known
            && unknownReasons.coveredByTabbar == .known
            && unknownReasons.coveredByCards == .known
            && unknownReasons.homeCardsPresent == .known
    }

    var suffix: String {
        func normalizeReason(_ isUnknown: Bool, _ reason: RehearsalAccountFieldReason) -> RehearsalAccountFieldReason {
            if !isUnknown { return .known }
            return reason == .known ? .queryError : reason
        }
        let reasonsList = [
            normalizeReason(exists == .unknown, unknownReasons.exists),
            normalizeReason(hittable == .unknown, unknownReasons.hittable),
            normalizeReason(enabled == .unknown, unknownReasons.enabled),
            normalizeReason(inWindow == .unknown, unknownReasons.inWindow),
            normalizeReason(inViewport == .unknown, unknownReasons.inViewport),
            normalizeReason(keyboardUp == .unknown, unknownReasons.keyboardUp),
            normalizeReason(coveredByKeyboard == .unknown, unknownReasons.coveredByKeyboard),
            normalizeReason(coveredByTabbar == .unknown, unknownReasons.coveredByTabbar),
            normalizeReason(coveredByCards == .unknown, unknownReasons.coveredByCards),
            normalizeReason(composerCount == .unknown, unknownReasons.composerCount),
            normalizeReason(homeCardsPresent == .unknown, unknownReasons.homeCardsPresent),
            normalizeReason(scrollNeeded == .unknown, unknownReasons.scrollNeeded),
        ].map(\.rawValue).joined(separator: ",")
        return " target=\(target.rawValue)"
            + " send_stage=\(stage.rawValue)"
            + " exists=\(exists.rawValue)"
            + " hittable=\(hittable.rawValue)"
            + " enabled=\(enabled.rawValue)"
            + " in_window=\(inWindow.rawValue)"
            + " in_viewport=\(inViewport.rawValue)"
            + " keyboard_up=\(keyboardUp.rawValue)"
            + " covered_by_keyboard=\(coveredByKeyboard.rawValue)"
            + " covered_by_tabbar=\(coveredByTabbar.rawValue)"
            + " covered_by_cards=\(coveredByCards.rawValue)"
            + " composer_count=\(composerCount.rawValue)"
            + " home_cards_present=\(homeCardsPresent.rawValue)"
            + " scroll_needed=\(scrollNeeded.rawValue)"
            + " send_unknowns=\(reasonsList)"
    }
}

enum RehearsalRecordFormatter {
    static let maxMilliseconds = 999_999
    static let maxAXIssues = 99
    static let maxIssuesBefore = 99
    static let maxOpenConversationCount = 9
    static let maxSendMarkerCount = 9
    static let maxDiagMetric = 999

    static func clampMilliseconds(_ ms: Int) -> Int {
        min(maxMilliseconds, max(0, ms))
    }

    static func clampIssuesBefore(_ count: Int) -> Int {
        min(maxIssuesBefore, max(0, count))
    }

    static func clampOpenConversationCount(_ count: Int) -> Int {
        min(maxOpenConversationCount, max(0, count))
    }

    static func clampSendMarkerCount(_ count: Int) -> Int {
        min(maxSendMarkerCount, max(0, count))
    }

    static func clampDiagMetric(_ value: Int) -> Int {
        min(maxDiagMetric, max(0, value))
    }

    /// Maps the independent secondary non-user bubble signal on an `agent_reply` timeout to its
    /// closed failure detail: `.false` -> `no_reply`, `.true` -> `no_echo`, `.unknown` -> `ax_unread`.
    static func agentReplyTimeoutDetail(agentBubble: RehearsalAgentBubble) -> RehearsalDetail {
        switch agentBubble {
        case .false:
            return .noReply
        case .true:
            return .noEcho
        case .unknown:
            return .axUnread
        }
    }

    static func formatRecord(
        step: RehearsalStep,
        result: RehearsalResult,
        ms: Int,
        detail: RehearsalDetail,
        observation: RehearsalOpenInstanceObservation? = nil,
        openConversationEntry: RehearsalConversationEntry? = nil,
        openConversationDiagnostic: RehearsalOpenConversationDiagnostic? = nil,
        sendMessageDiagnostic: RehearsalSendMessageDiagnostic? = nil,
        sendNotHittableDiagnostic: RehearsalSendNotHittableDiagnostic? = nil,
        sendComposerEmptyBy: RehearsalComposerEmptyBy? = nil,
        sendBy: RehearsalSendBy? = nil,
        sendTapGeometry: RehearsalSendTapGeometry? = nil,
        accountAndDataDiagnostic: RehearsalAccountAndDataDiagnostic? = nil,
        stepIssue: RehearsalStepIssueDiagnostic? = nil,
        agentBubble: RehearsalAgentBubble? = nil,
        issuesBefore: Int? = nil
    ) -> String {
        let clampedMs = clampMilliseconds(ms)
        let suffix: String
        if step == .openInstance, result != .skipped, let observation {
            suffix = observation.suffix
        } else if step == .openConversation,
                  result == .passed,
                  detail == .ok,
                  let openConversationEntry {
            suffix = " entry=\(openConversationEntry.rawValue)"
        } else if step == .openConversation,
                  result == .failed,
                  detail == .newConversationUnavailable,
                  let openConversationDiagnostic {
            suffix = openConversationDiagnostic.suffix
        } else if step == .sendMessage,
                  result == .failed,
                  detail == .noBubble,
                  let sendMessageDiagnostic {
            suffix = sendMessageDiagnostic.suffix
        } else if step == .sendMessage,
                  result == .failed,
                  detail == .notHittable {
            let effectiveNotHittableDiag = sendNotHittableDiagnostic ?? .allUnknown(stage: .composerInspect)
            suffix = effectiveNotHittableDiag.suffix
        } else if step == .accountAndData, result == .failed {
            let issueSuffix = (detail == .testIssue ? stepIssue?.suffix : nil) ?? ""
            let effectiveAccountDiag = accountAndDataDiagnostic ?? .allUnknownBetweenSteps
            suffix = issueSuffix + effectiveAccountDiag.suffix(forcingUnknownFirstUnmet: detail == .testIssue)
        } else if step != .openInstance, result == .failed, detail == .testIssue {
            let issueSuffix = stepIssue?.suffix ?? ""
            let bubbleSuffix = (step == .agentReply ? agentBubble.map { " agent_bubble=\($0.rawValue)" } : nil) ?? ""
            suffix = issueSuffix + bubbleSuffix
        } else if step == .agentReply, result != .skipped, let agentBubble {
            suffix = " agent_bubble=\(agentBubble.rawValue)"
        } else {
            suffix = ""
        }
        let sendEmptyBySuffix: String
        let sendBySuffix: String
        let sendTapGeometrySuffix: String
        if step == .sendMessage {
            let forcedUnknown = result == .skipped
                || (result == .failed && (detail == .testIssue || detail == .notHittable))
                || (result == .failed && detail == .noBubble && sendMessageDiagnostic?.source == .wait)
            let effectiveEmptyBy: RehearsalComposerEmptyBy = forcedUnknown ? .unknown : (sendComposerEmptyBy ?? .unknown)
            sendEmptyBySuffix = " composer_empty_by=\(effectiveEmptyBy.rawValue)"
            if result != .skipped {
                let effectiveSendBy: RehearsalSendBy = (result == .failed && detail == .notHittable)
                    ? .hittable
                    : (sendBy ?? .hittable)
                sendBySuffix = " send_by=\(effectiveSendBy.rawValue)"
                if result == .failed || effectiveSendBy == .coordinate {
                    let effectiveGeometry = sendTapGeometry ?? .allUnknown()
                    sendTapGeometrySuffix = effectiveGeometry.suffix
                } else {
                    sendTapGeometrySuffix = ""
                }
            } else {
                sendBySuffix = ""
                sendTapGeometrySuffix = ""
            }
        } else {
            sendEmptyBySuffix = ""
            sendBySuffix = ""
            sendTapGeometrySuffix = ""
        }
        let issuesBeforeSuffix = issuesBefore.map { " issues_before=\(clampIssuesBefore($0))" } ?? ""
        return "[rehearsal] step=\(step.rawValue) result=\(result.rawValue) ms=\(clampedMs) detail=\(detail.rawValue)\(suffix)\(sendEmptyBySuffix)\(sendBySuffix)\(sendTapGeometrySuffix)\(issuesBeforeSuffix)"
    }
}

/// Closed saturated strict-issue count emitted on the private `[rehearsal-completion]` receipt
/// from `XCTestObservation.testCaseDidFinish(_:)` for `testReviewerPath()` (after `defer`
/// termination, `tearDown`, and all non-expected `didRecord(XCTIssue)` callbacks). Uses the
/// saturated `max` of ordinary `issueCount` and observed non-expected `didRecord` count (never
/// summed) and stays independent of screenshot side-effect markers.
enum RehearsalCompletionStrictIssues: String, CaseIterable, Equatable {
    case zero = "0"
    case one = "1"
    case multiple

    static func combinedCount(ordinaryCount: Int, observedDidRecordCount: Int) -> Int {
        max(0, max(ordinaryCount, observedDidRecordCount))
    }

    init(count: Int) {
        if count <= 0 {
            self = .zero
        } else if count == 1 {
            self = .one
        } else {
            self = .multiple
        }
    }

    init(ordinaryCount: Int, observedDidRecordCount: Int) {
        self.init(count: Self.combinedCount(
            ordinaryCount: ordinaryCount,
            observedDidRecordCount: observedDidRecordCount
        ))
    }

    var logLine: String {
        "[rehearsal-completion] strict_issues=\(rawValue)"
    }
}
// END REHEARSAL RECORD FORMATTER

/// Pure-Foundation normalizer and stdout formatter for `testReviewerPath()`'s launch portrait
/// window measurement, mirroring `SendProbeUITests.measureScreen`: accepts only finite positive
/// portrait point dimensions in `1...4096` with `width < height` after `Double.rounded()`.
struct RehearsalPortraitWindow: Equatable {
    enum ProbeStepResult: Equatable {
        case frame(width: Double, height: Double)
        case missing
        case transientAXIssue
        case strictIssue
    }

    enum WindowListResult: Equatable {
        case loaded(Int)
        case transientAXIssue
        case strictIssue
    }

    enum SelectionOutcome: Equatable {
        case measured(RehearsalPortraitWindow)
        case notReady
        case stoppedByStrictIssue
    }

    let width: Int
    let height: Int

    static let minDimension = 1
    static let maxDimension = 4096
    static let maxWindowEnumeration = 8

    static func normalize(width rawWidth: Double, height rawHeight: Double) -> RehearsalPortraitWindow? {
        guard rawWidth.isFinite, rawHeight.isFinite else { return nil }
        let w = rawWidth.rounded()
        let h = rawHeight.rounded()
        guard w.isFinite, h.isFinite,
              (Double(minDimension)...Double(maxDimension)).contains(w),
              (Double(minDimension)...Double(maxDimension)).contains(h),
              w < h else {
            return nil
        }
        return RehearsalPortraitWindow(width: Int(w), height: Int(h))
    }

    /// Selects the first valid portrait `1...4096` measurement from the App's own AX geometry:
    /// samples `app.frame` first, then falls back to bounded enumeration (`<= maxWindowEnumeration`)
    /// of `app.windows`. Preserves the first valid portrait frame without inspecting later windows,
    /// distinguishes invalid frames / whitelisted transient AX issues (continue) from strict issues
    /// (stop immediately), and never uses outer iPad bounds, `UIScreen`, or `XCUIDevice`.
    static func selectLaunchWindow(
        readAppFrame: () -> ProbeStepResult,
        loadWindows: () -> WindowListResult,
        readWindowAt: (Int) -> ProbeStepResult,
        hasTime: () -> Bool
    ) -> SelectionOutcome {
        guard hasTime() else { return .notReady }
        switch readAppFrame() {
        case .strictIssue:
            return .stoppedByStrictIssue
        case .frame(let w, let h):
            if let valid = normalize(width: w, height: h) {
                return .measured(valid)
            }
        case .missing, .transientAXIssue:
            break
        }
        guard hasTime() else { return .notReady }
        let count: Int
        switch loadWindows() {
        case .strictIssue:
            return .stoppedByStrictIssue
        case .transientAXIssue:
            return .notReady
        case .loaded(let n):
            count = min(max(0, n), maxWindowEnumeration)
        }
        for idx in 0..<count {
            guard hasTime() else { return .notReady }
            switch readWindowAt(idx) {
            case .strictIssue:
                return .stoppedByStrictIssue
            case .frame(let w, let h):
                if let valid = normalize(width: w, height: h) {
                    return .measured(valid)
                }
            case .missing, .transientAXIssue:
                continue
            }
        }
        return .notReady
    }

    var logLine: String {
        "[rehearsal-window] screen_w=\(width) screen_h=\(height)"
    }
}

/// Pure-Foundation secure-field gate, 8 MiB PNG validation, mutually exclusive
/// `<state> <bucket>\n` `screens.status` sidecar state machine, and atomic runner-private
/// publisher for `testReviewerPath()` failure screenshots (`previous_step.png` staged in memory
/// after `agent_reply` passes, `account_step_failed.png` captured immediately after
/// `account_and_data` fails). Never emits stdout lines or `XCTAttachment`s.
enum RehearsalFailureScreenshots {
    enum FailurePair: Equatable {
        case account
        case send

        var firstFilename: String {
            switch self {
            case .account: return RehearsalFailureScreenshots.previousStepFilename
            case .send: return RehearsalFailureScreenshots.sendBeforeTapFilename
            }
        }

        var secondFilename: String {
            switch self {
            case .account: return RehearsalFailureScreenshots.accountStepFailedFilename
            case .send: return RehearsalFailureScreenshots.sendAfterTapFilename
            }
        }
    }

    static let previousStepFilename = "previous_step.png"
    static let accountStepFailedFilename = "account_step_failed.png"
    static let sendBeforeTapFilename = "send_before_tap.png"
    static let sendAfterTapFilename = "send_after_tap.png"
    static let allImageFilenames: [String] = [
        previousStepFilename,
        accountStepFailedFilename,
        sendBeforeTapFilename,
        sendAfterTapFilename,
    ]
    static let statusFilename = "screens.status"
    static let strictIssueMarkerLine = "[rehearsal-screenshot-issue] strict=true"
    static let maxImageBytes = 8 * 1024 * 1024
    static let pngSignature: [UInt8] = [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]

    enum SecureFieldCheck: Equatable {
        case count(Int)
        case unreadable
    }

    enum SizeBucket: String, CaseIterable, Equatable {
        case lt256k
        case k256To1m = "256k-1m"
        case m1To2m = "1m-2m"
        case m2To8m = "2m-8m"
        case gt8m
        case unknown
    }

    enum Status: String, CaseIterable, Equatable {
        case ready
        case secureFieldPresent = "secure_field_present"
        case secureFieldUnreadable = "secure_field_unreadable"
        case captureNil = "capture_nil"
        case pngSignature = "png_signature"
        case pngTooLarge = "png_too_large"
        case pngEmpty = "png_empty"
        case publicationUnverified = "publication_unverified"
    }

    struct StatusReceipt: Equatable {
        let status: Status
        let bucket: SizeBucket

        var fileLine: String { "\(status.rawValue) \(bucket.rawValue)\n" }
    }

    enum ShotResult: Equatable {
        case captured(Data)
        case failed(StatusReceipt)
    }

    struct PublishPlan: Equatable {
        let receipt: StatusReceipt
        let previousStepPNG: Data?
        let accountStepFailedPNG: Data?

        var status: Status { receipt.status }
        var bucket: SizeBucket { receipt.bucket }
    }

    /// Reads `REHEARSAL_SCREENS_DIR` (unprefixed by XCTest from
    /// `TEST_RUNNER_REHEARSAL_SCREENS_DIR`) with `TEST_RUNNER_REHEARSAL_SCREENS_DIR` fallback.
    static func resolveDirectoryPath(environment: [String: String]) -> String? {
        if let direct = environment["REHEARSAL_SCREENS_DIR"], !direct.isEmpty {
            return direct
        }
        if let prefixed = environment["TEST_RUNNER_REHEARSAL_SCREENS_DIR"], !prefixed.isEmpty {
            return prefixed
        }
        return nil
    }

    /// KiB/MiB size buckets: `[0, 256 KiB)`, `[256 KiB, 1 MiB)`, `[1, 2 MiB)`, `[2, 8 MiB]`, `> 8 MiB`.
    static func bucket(forByteCount count: Int) -> SizeBucket {
        guard count >= 0 else { return .unknown }
        if count < 256 * 1024 { return .lt256k }
        if count < 1 * 1024 * 1024 { return .k256To1m }
        if count < 2 * 1024 * 1024 { return .m1To2m }
        if count <= maxImageBytes { return .m2To8m }
        return .gt8m
    }

    /// Valid PNG must start with the 8-byte PNG signature, contain at least 1 byte of body
    /// (`count > 8`), and not exceed 8 MiB (`8_388_608` bytes).
    static func isValidPNG(_ data: Data) -> Bool {
        data.count > pngSignature.count
            && data.count <= maxImageBytes
            && data.starts(with: pngSignature)
    }

    /// Gates a single screenshot at its own point in time strictly on
    /// `app.secureTextFields.count == 0` before calling `readPNG`:
    /// - unreadable / negative count -> `secure_field_unreadable unknown` (no PNG read)
    /// - positive count -> `secure_field_present unknown` (no PNG read)
    /// - `nil` -> `capture_nil unknown`
    /// - `data.count == 0` -> `png_empty lt256k`
    /// - `data.count > 8 MiB` (checked before signature) -> `png_too_large gt8m`
    /// - missing/incomplete signature OR signature-only with no body -> `png_signature <bucket>`
    static func evaluateShot(
        secureFieldCheck: SecureFieldCheck,
        readPNG: () -> Data?
    ) -> ShotResult {
        switch secureFieldCheck {
        case .unreadable:
            return .failed(StatusReceipt(status: .secureFieldUnreadable, bucket: .unknown))
        case .count(let n):
            guard n >= 0 else {
                return .failed(StatusReceipt(status: .secureFieldUnreadable, bucket: .unknown))
            }
            if n > 0 {
                return .failed(StatusReceipt(status: .secureFieldPresent, bucket: .unknown))
            }
        }
        guard let data = readPNG() else {
            return .failed(StatusReceipt(status: .captureNil, bucket: .unknown))
        }
        if data.isEmpty {
            return .failed(StatusReceipt(status: .pngEmpty, bucket: .lt256k))
        }
        if data.count > maxImageBytes {
            return .failed(StatusReceipt(status: .pngTooLarge, bucket: .gt8m))
        }
        if !data.starts(with: pngSignature) || data.count <= pngSignature.count {
            return .failed(StatusReceipt(status: .pngSignature, bucket: bucket(forByteCount: data.count)))
        }
        return .captured(data)
    }

    /// Combines the staged `previous_step` shot (nil treated as `capture_nil unknown`) and
    /// `account_step_failed` shot into a mutually exclusive `screens.status` + PNG publish plan:
    /// - Both valid PNGs -> `ready <max bucket>` with the pair.
    /// - Otherwise zero PNGs, prioritizing `secure_field_present unknown` >
    ///   `secure_field_unreadable unknown` > `account_step_failed` failure receipt >
    ///   `previous_step` failure receipt.
    static func makePublishPlan(
        previous: ShotResult?,
        accountFailed: ShotResult
    ) -> PublishPlan {
        let effectivePrevious: ShotResult = previous
            ?? .failed(StatusReceipt(status: .captureNil, bucket: .unknown))

        func normalizeShot(_ shot: ShotResult) -> ShotResult {
            switch shot {
            case .captured(let d):
                return evaluateShot(secureFieldCheck: .count(0), readPNG: { d })
            case .failed:
                return shot
            }
        }

        let normPrev = normalizeShot(effectivePrevious)
        let normFailed = normalizeShot(accountFailed)

        if case .captured(let prevData) = normPrev,
           case .captured(let failedData) = normFailed
        {
            let maxBucket = bucket(forByteCount: max(prevData.count, failedData.count))
            return PublishPlan(
                receipt: StatusReceipt(status: .ready, bucket: maxBucket),
                previousStepPNG: prevData,
                accountStepFailedPNG: failedData
            )
        }

        let receipts: [StatusReceipt] = [normPrev, normFailed].compactMap {
            if case .failed(let r) = $0 { return r }
            return nil
        }
        let chosen: StatusReceipt
        if receipts.contains(where: { $0.status == .secureFieldPresent }) {
            chosen = StatusReceipt(status: .secureFieldPresent, bucket: .unknown)
        } else if receipts.contains(where: { $0.status == .secureFieldUnreadable }) {
            chosen = StatusReceipt(status: .secureFieldUnreadable, bucket: .unknown)
        } else if case .failed(let failedReceipt) = normFailed {
            chosen = failedReceipt
        } else if case .failed(let prevReceipt) = normPrev {
            chosen = prevReceipt
        } else {
            chosen = StatusReceipt(status: .captureNil, bucket: .unknown)
        }
        return PublishPlan(receipt: chosen, previousStepPNG: nil, accountStepFailedPNG: nil)
    }

    /// Atomically publishes valid PNG pair and `<state> <bucket>\n` `screens.status` into
    /// `directoryPath`. Removes any stale PNGs of those two fixed names first; if either PNG write
    /// fails, removes all PNGs and emits `publication_unverified unknown\n` (never `capture_nil`).
    /// On directory/status I/O failure removes all PNGs and returns `nil` with zero stdout output.
    @discardableResult
    static func publish(
        plan: PublishPlan,
        toDirectory directoryPath: String,
        pair: FailurePair = .account
    ) -> StatusReceipt? {
        guard !directoryPath.isEmpty else { return nil }
        let fm = FileManager.default
        let dirURL = URL(fileURLWithPath: directoryPath, isDirectory: true)
        let prevURL = dirURL.appendingPathComponent(pair.firstFilename)
        let failedURL = dirURL.appendingPathComponent(pair.secondFilename)
        let statusURL = dirURL.appendingPathComponent(statusFilename)

        func removeAllPNGs() {
            for filename in allImageFilenames {
                try? fm.removeItem(at: dirURL.appendingPathComponent(filename))
            }
        }

        do {
            try fm.createDirectory(at: dirURL, withIntermediateDirectories: true)
        } catch {
            return nil
        }
        removeAllPNGs()
        try? fm.removeItem(at: statusURL)

        var wrotePrev = false
        var wroteFailed = false
        if plan.status == .ready {
            if let prevData = plan.previousStepPNG, isValidPNG(prevData) {
                do {
                    try prevData.write(to: prevURL, options: .atomic)
                    wrotePrev = true
                } catch {
                    try? fm.removeItem(at: prevURL)
                }
            }
            if let failedData = plan.accountStepFailedPNG, isValidPNG(failedData) {
                do {
                    try failedData.write(to: failedURL, options: .atomic)
                    wroteFailed = true
                } catch {
                    try? fm.removeItem(at: failedURL)
                }
            }
        }

        let effectiveReceipt: StatusReceipt
        if plan.status == .ready {
            if wrotePrev && wroteFailed {
                effectiveReceipt = plan.receipt
            } else {
                removeAllPNGs()
                effectiveReceipt = StatusReceipt(status: .publicationUnverified, bucket: .unknown)
            }
        } else {
            removeAllPNGs()
            effectiveReceipt = plan.receipt
        }

        do {
            try Data(effectiveReceipt.fileLine.utf8).write(to: statusURL, options: .atomic)
            return effectiveReceipt
        } catch {
            removeAllPNGs()
            try? fm.removeItem(at: statusURL)
            return nil
        }
    }
}

/// Pure-Foundation best-effort checkpoint scheduler for `send_message` (`+5`, `+15`, `+30`).
/// Each nominal checkpoint has a short 2s monotonic window (`[5, 7]`, `[15, 17]`, `[30, 32]`).
/// In-wait checkpoints (`+5`, `+15`) are derived strictly from clean pending polls of the original
/// decisive `awaitCondition(30)` wait (zero extra AX reads and zero `XCTExpectFailure` while
/// pass-eligible): a checkpoint is captured ONLY when the strict poll BOTH starts and finishes
/// within that checkpoint's bounded window. Any slow poll that exceeds its window leaves that slot
/// as `.unknown` without ever mislabeling a later poll as an earlier checkpoint.
struct RehearsalSendTraceScheduler: Equatable {
    enum Checkpoint: Equatable {
        case t5
        case t15
    }

    static let checkpointStartWindowSeconds: TimeInterval = 2

    private(set) var t5Done = false
    private(set) var t15Done = false
    private(set) var gate5: RehearsalSendTraceGate = .unknown
    private(set) var gate15: RehearsalSendTraceGate = .unknown

    /// Called at the start of a strict decisive poll inside `awaitCondition(30)`. Permanently
    /// marks any skipped checkpoint window as missed (`unknown`) and returns `.t5` / `.t15` only
    /// if `startElapsed` falls inside that checkpoint's bounded start window.
    mutating func beginStrictPollCheckpoint(startElapsed: TimeInterval) -> Checkpoint? {
        guard startElapsed.isFinite, startElapsed >= 0 else { return nil }
        if startElapsed > 5 + Self.checkpointStartWindowSeconds {
            t5Done = true
        }
        if startElapsed > 15 + Self.checkpointStartWindowSeconds {
            t15Done = true
        }
        if startElapsed >= 30 {
            t5Done = true
            t15Done = true
            return nil
        }
        if startElapsed >= 15, startElapsed <= 15 + Self.checkpointStartWindowSeconds, !t15Done {
            t5Done = true
            t15Done = true
            return .t15
        }
        if startElapsed >= 5, startElapsed <= 5 + Self.checkpointStartWindowSeconds, !t5Done {
            t5Done = true
            return .t5
        }
        return nil
    }

    /// Called ONLY when a clean strict poll ends still pending (not passed, not `create_failed`,
    /// no strict issue). Records `firstUnmetGate` ONLY if `endElapsed` is still within the same
    /// checkpoint's bounded window; if the poll exceeded that window, leaves the slot `.unknown`
    /// rather than claiming instantaneous evidence or relabeling the poll as another checkpoint.
    mutating func finishPendingStrictPoll(
        _ checkpoint: Checkpoint?,
        endElapsed: TimeInterval,
        firstUnmetGate: RehearsalSendTraceGate
    ) {
        guard let checkpoint, endElapsed.isFinite, firstUnmetGate != .ready else { return }
        switch checkpoint {
        case .t5:
            if endElapsed >= 5, endElapsed <= 5 + Self.checkpointStartWindowSeconds {
                gate5 = firstUnmetGate
            }
        case .t15:
            if endElapsed >= 15, endElapsed <= 15 + Self.checkpointStartWindowSeconds {
                gate15 = firstUnmetGate
            }
        }
    }

    /// Returns `true` only when the 30s timeout boundary is reached within its 2s start window
    /// (`[30, 32]`). If a slow synchronous decisive AX poll returns well after 30s (`> 32s`),
    /// returns `false` so callers emit an all-unknown timeout snapshot (`30:unknown`) instead of
    /// mislabeling an arbitrarily late probe as `+30`.
    func canStartTimeoutBoundaryProbe(elapsed: TimeInterval) -> Bool {
        elapsed.isFinite && elapsed >= 30 && elapsed <= 30 + Self.checkpointStartWindowSeconds
    }
}

/// Pure-Foundation stability timer and shared-deadline gate used directly by `open_instance`'s
/// main wait loop (extractable for Darwin fixture tests without XCTest).
struct RehearsalOpenInstanceStability {
    private(set) var deadline: TimeInterval
    let requiredStableSeconds: TimeInterval
    private(set) var stableLanding: String?
    private(set) var stableSince: TimeInterval?

    init(deadline: TimeInterval, requiredStableSeconds: TimeInterval) {
        self.deadline = deadline
        self.requiredStableSeconds = requiredStableSeconds
    }

    /// Extends the wait deadline so time spent on the native AI-service consent sheet
    /// is never counted as a slow opening.
    mutating func extendDeadline(by seconds: TimeInterval) {
        guard seconds.isFinite, seconds > 0, deadline.isFinite else { return }
        deadline += seconds
    }

    /// Returns `true` strictly before `deadline`.
    func hasBudget(at now: TimeInterval) -> Bool {
        now.isFinite && deadline.isFinite && now < deadline
    }

    /// Resets the continuous stability streak (called on bad AX samples, non-workbench screens,
    /// loading/awaiting overlays, consent/error screens, strict issues, or deadline expiry).
    mutating func reset() {
        stableLanding = nil
        stableSince = nil
    }

    /// Records a clean sample completed at `now`. Returns the settled landing token only when
    /// `now` is still strictly before `deadline`, `landing` is non-nil, neither `loading` nor
    /// `awaiting` is true, and the same landing has held continuously for `requiredStableSeconds`.
    mutating func recordCleanSample(
        landing: String?,
        loading: Bool,
        awaiting: Bool,
        at now: TimeInterval
    ) -> String? {
        guard hasBudget(at: now), requiredStableSeconds.isFinite, requiredStableSeconds >= 0 else {
            reset()
            return nil
        }
        guard let landing, !loading, !awaiting else {
            reset()
            return nil
        }
        if stableLanding != landing {
            stableLanding = landing
            stableSince = now
        } else if stableSince == nil {
            stableSince = now
        }
        if let since = stableSince, now - since >= requiredStableSeconds {
            return landing
        }
        return nil
    }

    /// Returns `true` only when a strict OAuth Continue verification/tap is still before `deadline`.
    func canTapStrictContinue(at now: TimeInterval) -> Bool {
        hasBudget(at: now)
    }
}
extension RehearsalInstancePredicates.HomeComposerInspectionOutcome: Equatable where Element: Equatable {}

// END REHEARSAL INSTANCE PREDICATES

/// Exactly one review run, on a new simulator. XCTest's own output is private to the runner;
/// the workflow publishes only the report's typed records.
/// Known limit: a hung XCUITest accessibility snapshot is bounded only by XCTest's own timeout
/// and the workflow's 12-minute step cap.
final class ReviewRehearsalUITests: RealGateUITestCase {
    override var capturesScreenshots: Bool { false }

    private typealias Step = RehearsalStep
    private typealias Detail = RehearsalDetail
    private typealias Result = RehearsalResult
    private typealias Outcome = (Result, Detail)
    private typealias OpenLanding = RehearsalOpenLanding
    private typealias NavKind = RehearsalNavKind
    private typealias LandingFingerprint = RehearsalLandingFingerprint
    private typealias AccountSignedIn = RehearsalAccountSignedIn
    private typealias OpenIssuePhase = RehearsalOpenIssuePhase
    private typealias OpenIssueType = RehearsalOpenIssueType
    private typealias ConsentOutcome = RehearsalConsentOutcome
    private typealias ObservationStatus = RehearsalObservationStatus
    private typealias OpenInstanceObservation = RehearsalOpenInstanceObservation
    private typealias OpenConversationDiagnostic = RehearsalOpenConversationDiagnostic

    private struct OAuthConsentTrace {
        var shown = false
        var tapped = false

        func outcome(reachedStableWorkbench: Bool) -> ConsentOutcome {
            guard shown else { return .notShown }
            return (tapped && reachedStableWorkbench) ? .passed : .notPassed
        }
    }

    private struct PostIssueReadState {
        var cancelTapped = false
        var accountTapped = false
        var sawAuthorizedList = false
        var navigatedByObservation: Bool { cancelTapped || accountTapped }
    }

    private static let demoEmail = "demo@avibe.bot"
    private static let host = "demo-app.avibe.bot"
    private static let done = "Done"
    private static let launchLanguage = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
    // Low-priority failure fingerprint budget: short per-read cap, cumulative cross-round cap,
    // and reserve kept on the shared 12s post-failure deadline for Account observation / re-reads.
    private static let fingerprintReadCap: TimeInterval = 2
    private static let fingerprintTotalCap: TimeInterval = 3
    private static let fingerprintAccountReserve: TimeInterval = 6
    // Public XCTest predicate query against XCElementSnapshot's keyboard-focus attribute
    // (no private selector or KVC call). If focus cannot be proven, typing is skipped.
    private static let keyboardFocusPredicate = NSPredicate(format: "hasKeyboardFocus == true")
    private var failed = false
    private var passedOpenWithIssue = false
    private var issueCount = 0
    private var lastStepEndIssueCount = 0
    private var activeStep: Step?
    private var activeStepIssueBaseline: Int?
    private var activeObservationScope: ObservationScope?
    private var activeOpenIssuePhase: OpenIssuePhase?
    private var activeOpenIssueCallsite: RehearsalOpenIssueCallsite = .other
    private var runFirstIssue = RehearsalRunFirstIssueLatch()
    private var firstStepStrictIssue: StrictIssueSummary?
    private var pendingBetweenStepsStrictIssue: StrictIssueSummary?
    private var firstOpenStrictIssue: FirstOpenStrictIssue?
    private var completionObserver: ReviewerPathCompletionObserver?

    /// Identity-scoped `XCTestObservation` registered ONLY on entry to `testReviewerPath()` (never
    /// in `testPasswordPreflight()`). Counts non-expected `testCase(_:didRecord issue: XCTIssue)`
    /// callbacks without inspecting issue text (ignoring `XCTExpectedFailure`), then on
    /// `testCaseDidFinish(_:)` unregisters itself and emits the single private
    /// `[rehearsal-completion] strict_issues=0|1|multiple` receipt using
    /// `max(owner.issueCount, observedIssueCount)`.
    private final class ReviewerPathCompletionObserver: NSObject, XCTestObservation, @unchecked Sendable {
        private let lock = NSLock()
        private weak var owner: ReviewRehearsalUITests?
        private var observedIssueCount = 0
        private var finished = false

        init(owner: ReviewRehearsalUITests) {
            self.owner = owner
            super.init()
        }

        func testCase(_ testCase: XCTestCase, didRecord issue: XCTIssue) {
            let _ = issue // Never read or print issue text.
            lock.lock()
            defer { lock.unlock() }
            guard !finished, let owner, testCase === owner else { return }
            observedIssueCount += 1
        }

        func testCaseDidFinish(_ testCase: XCTestCase) {
            let payload: (owner: ReviewRehearsalUITests, line: String)?
            lock.lock()
            if !finished, let owner, testCase === owner {
                finished = true
                let receipt = RehearsalCompletionStrictIssues(
                    ordinaryCount: owner.issueCount,
                    observedDidRecordCount: observedIssueCount
                )
                payload = (owner, receipt.logLine)
            } else {
                payload = nil
            }
            lock.unlock()
            guard let payload else { return }
            XCTestObservationCenter.shared.removeTestObserver(self)
            payload.owner.completionObserver = nil
            print(payload.line)
        }
    }

    private struct StrictIssueSummary {
        let type: OpenIssueType
        let issueClass: RehearsalOpenIssueClass
        let line: RehearsalIssueLine
        let inTestFile: RehearsalIssueInTestFile
        let rawType: RehearsalIssueRawType
        let rawValue: RehearsalIssueRawValue
        let severity: RehearsalIssueSeverity
        let isFailure: RehearsalTriState
        let callsite: RehearsalOpenIssueCallsite
    }

    private struct FirstOpenStrictIssue {
        let phase: OpenIssuePhase
        let type: OpenIssueType
        let issueClass: RehearsalOpenIssueClass
        let line: RehearsalIssueLine
        let inTestFile: RehearsalIssueInTestFile
        let rawType: RehearsalIssueRawType
        let rawValue: RehearsalIssueRawValue
        let severity: RehearsalIssueSeverity
        let isFailure: RehearsalTriState
        let callsite: RehearsalOpenIssueCallsite
    }

    private func withOpenIssueCallsite<T>(_ callsite: RehearsalOpenIssueCallsite, _ body: () -> T) -> T {
        let previous = activeOpenIssueCallsite
        activeOpenIssueCallsite = callsite
        defer { activeOpenIssueCallsite = previous }
        return body()
    }

    private enum ObservationScope {
        case diagnostic(IssueFlag)
        case mainPageSample(MainSampleTracker)
        case screenshotSideEffect(MainSampleTracker)
    }

    private final class IssueFlag: @unchecked Sendable {
        var raised = false
    }

    private final class MainSampleTracker: @unchecked Sendable {
        private let lock = NSLock()
        private var _toleratedIssueSeen = false
        private var _matcherStrictCount = 0
        private var _recordOverrideStrictCount = 0
        private var _firstStrictIssue: StrictIssueSummary?

        var toleratedIssueSeen: Bool {
            lock.lock()
            defer { lock.unlock() }
            return _toleratedIssueSeen
        }

        var strictIssueSeen: Bool {
            lock.lock()
            defer { lock.unlock() }
            return _matcherStrictCount > 0 || _recordOverrideStrictCount > 0
        }

        var shouldContinue: Bool {
            lock.lock()
            defer { lock.unlock() }
            return !_toleratedIssueSeen && _matcherStrictCount == 0 && _recordOverrideStrictCount == 0
        }

        func markTolerated() {
            lock.lock()
            _toleratedIssueSeen = true
            lock.unlock()
        }

        func markStrictFromMatcher(_ summary: StrictIssueSummary) {
            lock.lock()
            _matcherStrictCount += 1
            if _firstStrictIssue == nil { _firstStrictIssue = summary }
            lock.unlock()
        }

        func markStrictFromRecordOverride(_ summary: StrictIssueSummary) -> StrictIssueSummary {
            lock.lock()
            defer { lock.unlock() }
            _recordOverrideStrictCount += 1
            let first = _firstStrictIssue ?? summary
            _firstStrictIssue = first
            return first
        }

        /// Conservatively reconciles the two strict-issue channels using
        /// `max(_matcherStrictCount, _recordOverrideStrictCount)`: each `record(_:)` call already
        /// incremented `issueCount` once, so returning `max(0, matcher - recordOverride)` avoids
        /// double-counting one overlapping issue while never collapsing >=2 matcher-only or
        /// partially bypassed issues into 1. Preserves `_firstStrictIssue` unchanged.
        func missedStrictIssueSummary() -> (missedCount: Int, first: StrictIssueSummary?) {
            lock.lock()
            defer { lock.unlock() }
            let missed = max(0, _matcherStrictCount - _recordOverrideStrictCount)
            return (missed, _firstStrictIssue)
        }
    }

    private static func mapIssueType(_ type: XCTIssue.IssueType) -> OpenIssueType {
        // Map all six public Apple `XCTIssue.IssueType` cases verbatim. Never alias a future
        // `@unknown default` case onto one of the six known types or `.none`: emit `.unknownType`
        // (`unknown_type`) while keeping the hard `test_issue` failure and `issue_class`; `.none`
        // is reserved exclusively for non-`test_issue` records with no strict issue.
        switch type {
        case .assertionFailure:
            return .assertion
        case .thrownError:
            return .thrown
        case .system:
            return .system
        case .uncaughtException:
            return .uncaught
        case .unmatchedExpectedFailure:
            return .unmatchedExpected
        case .performanceRegression:
            return .performance
        @unknown default:
            return .unknownType
        }
    }

    private func summarizeStrictIssue(_ issue: XCTIssue) -> StrictIssueSummary {
        let type = Self.mapIssueType(issue.type)
        let issueClass = RehearsalInstancePredicates.classifyOpenIssueClass(
            compactDescription: issue.compactDescription,
            detailedDescription: issue.detailedDescription,
            isAssertionFailure: type == .assertion
        )
        // Read only `sourceCodeContext.location` (`lineNumber` and `fileURL.lastPathComponent`),
        // `issue.type.rawValue`, and Xcode 26+/27.2 XCTest `issue.severity.rawValue` /
        // `issue.isFailure` in-process; never access `callStack` or emit URL/basename/text.
        let location = issue.sourceCodeContext.location
        let line = RehearsalInstancePredicates.normalizeIssueLine(location?.lineNumber)
        let inTestFile = RehearsalInstancePredicates.classifyIssueInTestFile(fileURL: location?.fileURL)
        let rawInt = Int(issue.type.rawValue)
        let rawType = RehearsalInstancePredicates.normalizeIssueRawType(rawInt)
        let rawValue = RehearsalInstancePredicates.normalizeIssueRawValue(rawInt)
        let severity = RehearsalInstancePredicates.normalizeIssueSeverity(Int(issue.severity.rawValue))
        let isFailure = RehearsalInstancePredicates.normalizeIssueIsFailure(issue.isFailure)
        return StrictIssueSummary(
            type: type,
            issueClass: issueClass,
            line: line,
            inTestFile: inTestFile,
            rawType: rawType,
            rawValue: rawValue,
            severity: severity,
            isFailure: isFailure,
            callsite: activeOpenIssueCallsite
        )
    }

    private static func isToleratedOpenInstanceAXIssue(_ issue: XCTIssue) -> Bool {
        // Require `.system` + exact anchored AX snapshot / UI-query timeout prefix in-process only.
        // Never tolerate assertions, thrown errors, unknown types, generic timeouts, or app crashes.
        guard issue.type == .system else { return false }
        return RehearsalInstancePredicates.isToleratedAXSnapshotCompactDescription(issue.compactDescription)
    }

    private func recordStrictIssue(_ summary: @autoclosure () -> StrictIssueSummary, count: Int = 1) {
        guard count > 0 else { return }
        issueCount += count
        let needRunFirst = runFirstIssue.first == nil
        let needStepFirst = activeStep != nil && firstStepStrictIssue == nil
        let needBetweenFirst = activeStep == nil && pendingBetweenStepsStrictIssue == nil
        let needOpenFirst = firstOpenStrictIssue == nil && activeOpenIssuePhase != nil
        guard needRunFirst || needStepFirst || needBetweenFirst || needOpenFirst else { return }
        let first = summary()
        if needRunFirst {
            let firstStep = RehearsalFirstIssueStep(step: activeStep)
            let firstPhase: RehearsalFirstIssuePhase
            if activeStep == .openInstance {
                firstPhase = activeOpenIssuePhase.map(RehearsalFirstIssuePhase.init(openPhase:)) ?? .stepFinalize
            } else if activeStep != nil {
                firstPhase = .stepBody
            } else {
                firstPhase = .betweenSteps
            }
            runFirstIssue.recordIfFirst(RehearsalRunFirstIssueRecord(
                step: firstStep,
                phase: firstPhase,
                type: first.type,
                issueClass: first.issueClass,
                rawType: first.rawType,
                rawValue: first.rawValue,
                severity: first.severity,
                isFailure: first.isFailure
            ))
        }
        if needStepFirst {
            firstStepStrictIssue = first
        } else if needBetweenFirst {
            pendingBetweenStepsStrictIssue = first
        }
        if needOpenFirst, let phase = activeOpenIssuePhase {
            firstOpenStrictIssue = FirstOpenStrictIssue(
                phase: phase,
                type: first.type,
                issueClass: first.issueClass,
                line: first.line,
                inTestFile: first.inTestFile,
                rawType: first.rawType,
                rawValue: first.rawValue,
                severity: first.severity,
                isFailure: first.isFailure,
                callsite: first.callsite
            )
        }
    }

    override func record(_ issue: XCTIssue) {
        switch activeObservationScope {
        case .none:
            recordStrictIssue(summarizeStrictIssue(issue))
        case .diagnostic(let flag):
            flag.raised = true
        case .mainPageSample(let tracker):
            if Self.isToleratedOpenInstanceAXIssue(issue) {
                tracker.markTolerated()
            } else {
                let first = tracker.markStrictFromRecordOverride(summarizeStrictIssue(issue))
                recordStrictIssue(first)
            }
        case .screenshotSideEffect(let tracker):
            // Preserve strict XCTest delivery via `super.record(issue)` (never swallowed by
            // `issueMatcher` when non-whitelisted), without mutating `issueCount`, `runFirstIssue`,
            // or the locked step outcome so screenshot reads never corrupt original failure evidence.
            if Self.isToleratedOpenInstanceAXIssue(issue) {
                tracker.markTolerated()
            } else {
                _ = tracker.markStrictFromRecordOverride(summarizeStrictIssue(issue))
            }
        }
        super.record(issue)
    }

    /// Run through the same secure field query and typeText call as sign-in, but on a local
    /// WebKit fixture with no submit button, credentials or network. The receipt checks that
    /// WebKit actually received the synthetic text before the workflow inspects XCTest's records.
    func testPasswordPreflight() {
        let env = ProcessInfo.processInfo.environment
        guard let marker = env["REHEARSAL_PREFLIGHT_MARKER"],
              (32...1024).contains(marker.utf16.count),
              marker.unicodeScalars.allSatisfy({ $0.isASCII && (0x20...0x7E).contains($0.value) }) else {
            XCTFail("Missing or invalid synthetic marker")
            return
        }
        let fixture = XCUIApplication(bundleIdentifier: "bot.avibe.ios.sheet-fixture")
        fixture.launchArguments = Self.launchLanguage
        // Pass only the expected length to the fixture, never the synthetic marker.
        fixture.launchEnvironment = [
            "AVIBE_FIXTURE_PASSWORD_PREFLIGHT": "1",
            "AVIBE_FIXTURE_PASSWORD_PREFLIGHT_LENGTH": String(marker.utf16.count),
        ]
        fixture.launch()
        defer { fixture.terminate() }
        let web = fixture.webViews.firstMatch
        guard typeSecureText(marker, in: web, app: fixture),
              text("Secure input received", in: web).waitForExistence(timeout: 15) else {
            XCTFail("Synthetic secure input did not complete")
            return
        }
        print("[rehearsal] synthetic_input=received")
        if env["REHEARSAL_PREFLIGHT_EXPECT_FAILURE"] == "1" {
            print("[rehearsal] synthetic_case=expected_failure")
            XCTFail("Expected synthetic failure case")
        }
    }

    func testReviewerPath() {
        print("[rehearsal-lifecycle] event=test_entered")
        let observer = ReviewerPathCompletionObserver(owner: self)
        completionObserver = observer
        XCTestObservationCenter.shared.addTestObserver(observer)
        continueAfterFailure = true // Convert a recorded XCTest issue to a closed step failure.
        runFirstIssue.reset()
        firstStepStrictIssue = nil
        pendingBetweenStepsStrictIssue = nil
        activeStep = nil
        let env = ProcessInfo.processInfo.environment
        let screensDirPath = RehearsalFailureScreenshots.resolveDirectoryPath(environment: env)
        var previousStepShot: RehearsalFailureScreenshots.ShotResult?
        var emittedScreenshotStrictIssueMarker = false
        func emitScreenshotStrictIssueMarkerOnce() {
            guard !emittedScreenshotStrictIssueMarker else { return }
            emittedScreenshotStrictIssueMarker = true
            print(RehearsalFailureScreenshots.strictIssueMarkerLine)
        }
        let app = XCUIApplication(bundleIdentifier: avibeBundleID)
        let web = app.webViews.firstMatch
        let marker = "rehearsal-" + UUID().uuidString.lowercased().prefix(8)
        var launched = false
        defer { if launched { app.terminate() } }

        step(.signinPassword) {
            let baseline = activeStepIssueBaseline ?? issueCount
            guard let password = env["REHEARSAL_PASSWORD"], !password.isEmpty else {
                return (.failed, .config)
            }
            app.launchArguments = Self.launchLanguage
            app.launch() // Do not put credentials in the App's launch environment.
            print("[rehearsal-lifecycle] event=app_launch_returned")
            launched = true
            guard issueCount == baseline else { return (.failed, .testIssue) }
            guard app.wait(for: .runningForeground, timeout: 30) else {
                return issueCount == baseline ? (.failed, .notHittable) : (.failed, .testIssue)
            }
            guard issueCount == baseline else { return (.failed, .testIssue) }
            recordLaunchPortraitWindow(in: app, baseline: baseline)
            guard issueCount == baseline else { return (.failed, .testIssue) }
            return signIn(app, web: web, password: password)
        }
        step(.listInstance) {
            awaitCondition(30) { text("Where shall we begin?", in: web).exists && instanceRow(in: web) != nil }
                ? (.passed, .ok) : (.failed, .notFound)
        }
        var openObservation: OpenInstanceObservation?
        var settledOpenLanding: OpenLanding?
        var passedWithIssueCount: Int?
        step(
            .openInstance,
            observation: { outcome in
                let firstStep = runFirstIssue.first?.step ?? .unknown
                let firstPhase = runFirstIssue.first?.phase ?? .unknown
                let fallbackSummary = firstStepStrictIssue ?? pendingBetweenStepsStrictIssue
                if let obs = openObservation {
                    guard outcome.0 == .failed, outcome.1 == .testIssue,
                          obs.issuePhase == .none || (obs.issuePhase == .landingProbe && obs.landingReads == nil) else {
                        return obs
                    }
                    return obs.promotedForLateTestIssue(
                        issueType: firstOpenStrictIssue?.type ?? fallbackSummary?.type ?? .unknownType,
                        issueClass: firstOpenStrictIssue?.issueClass ?? fallbackSummary?.issueClass ?? .unrecognized,
                        issueLine: firstOpenStrictIssue?.line ?? fallbackSummary?.line ?? .absent,
                        issueInTestFile: firstOpenStrictIssue?.inTestFile ?? fallbackSummary?.inTestFile ?? .unknown,
                        issueRawType: firstOpenStrictIssue?.rawType ?? fallbackSummary?.rawType ?? .other,
                        issueRawValue: firstOpenStrictIssue?.rawValue ?? fallbackSummary?.rawValue ?? .absent,
                        issueSeverity: firstOpenStrictIssue?.severity ?? fallbackSummary?.severity ?? .unknown,
                        issueIsFailure: firstOpenStrictIssue?.isFailure ?? fallbackSummary?.isFailure ?? .unknown,
                        issueCallsite: firstOpenStrictIssue?.callsite ?? fallbackSummary?.callsite ?? .other,
                        issueFirstStep: firstStep,
                        issueFirstPhase: firstPhase
                    )
                }
                guard outcome.0 == .failed, outcome.1 == .testIssue else { return nil }
                return OpenInstanceObservation(
                    issuePhase: .stepFinalize,
                    issueType: firstOpenStrictIssue?.type ?? fallbackSummary?.type ?? .unknownType,
                    issueClass: firstOpenStrictIssue?.issueClass ?? fallbackSummary?.issueClass ?? .unrecognized,
                    issueLine: firstOpenStrictIssue?.line ?? fallbackSummary?.line ?? .absent,
                    issueInTestFile: firstOpenStrictIssue?.inTestFile ?? fallbackSummary?.inTestFile ?? .unknown,
                    issueRawType: firstOpenStrictIssue?.rawType ?? fallbackSummary?.rawType ?? .other,
                    issueRawValue: firstOpenStrictIssue?.rawValue ?? fallbackSummary?.rawValue ?? .absent,
                    issueSeverity: firstOpenStrictIssue?.severity ?? fallbackSummary?.severity ?? .unknown,
                    issueIsFailure: firstOpenStrictIssue?.isFailure ?? fallbackSummary?.isFailure ?? .unknown,
                    issueCallsite: firstOpenStrictIssue?.callsite ?? fallbackSummary?.callsite ?? .other,
                    issueFirstStep: firstStep,
                    issueFirstPhase: firstPhase,
                    axIssues: 0,
                    consentTapped: false,
                    consentOutcome: .notShown,
                    rowTapReturned: false,
                    postTapNav: .unknown,
                    landingReads: nil,
                    landing: nil,
                    accountSignedIn: nil,
                    observation: nil,
                    fingerprint: nil
                )
            },
            acceptedIssueCountForPassedWithIssue: { passedWithIssueCount }
        ) {
            let beforeTapIssues = issueCount
            firstOpenStrictIssue = nil
            passedWithIssueCount = nil
            activeOpenIssuePhase = .rowLookup
            activeOpenIssueCallsite = .other
            defer {
                activeOpenIssuePhase = nil
                activeOpenIssueCallsite = .other
            }

            var consent = OAuthConsentTrace()
            var axIssues = 0
            var tapInitiated = false
            var rowTapReturned = false
            _ = awaitCondition(30) {
                guard let row = instanceRow(in: web, onlineOnly: true), hittable(row) else { return false }
                guard issueCount == beforeTapIssues else { return false }
                activeOpenIssuePhase = .tap
                tapInitiated = true
                withOpenIssueCallsite(.rowTap) {
                    row.tap()
                }
                // Synchronous return of `row.tap()` only proves the call returned, not that the tap succeeded.
                rowTapReturned = true
                return true
            }
            guard tapInitiated else {
                let hadIssue = issueCount != beforeTapIssues
                let phase: OpenIssuePhase = hadIssue ? (firstOpenStrictIssue?.phase ?? .rowLookup) : .none
                let issueType: OpenIssueType = hadIssue ? (firstOpenStrictIssue?.type ?? .unknownType) : .none
                let issueClass: RehearsalOpenIssueClass? = hadIssue ? (firstOpenStrictIssue?.issueClass ?? .unrecognized) : nil
                openObservation = OpenInstanceObservation(
                    issuePhase: phase,
                    issueType: issueType,
                    issueClass: issueClass,
                    issueLine: hadIssue ? (firstOpenStrictIssue?.line ?? .absent) : nil,
                    issueInTestFile: hadIssue ? (firstOpenStrictIssue?.inTestFile ?? .unknown) : nil,
                    issueRawType: hadIssue ? (firstOpenStrictIssue?.rawType ?? .other) : nil,
                    issueRawValue: hadIssue ? (firstOpenStrictIssue?.rawValue ?? .absent) : nil,
                    issueSeverity: hadIssue ? (firstOpenStrictIssue?.severity ?? .unknown) : nil,
                    issueIsFailure: hadIssue ? (firstOpenStrictIssue?.isFailure ?? .unknown) : nil,
                    issueCallsite: hadIssue ? (firstOpenStrictIssue?.callsite ?? .other) : nil,
                    issueFirstStep: hadIssue ? (runFirstIssue.first?.step ?? .unknown) : nil,
                    issueFirstPhase: hadIssue ? (runFirstIssue.first?.phase ?? .unknown) : nil,
                    axIssues: 0,
                    consentTapped: false,
                    consentOutcome: .notShown,
                    rowTapReturned: false,
                    postTapNav: .unknown,
                    landingReads: nil,
                    landing: nil,
                    accountSignedIn: nil,
                    observation: nil,
                    fingerprint: nil
                )
                return hadIssue ? (.failed, .testIssue) : (.failed, .notHittable)
            }

            var enteredLandingProbe = false
            let openDeadline = ProcessInfo.processInfo.systemUptime + 60
            let settledWorkbench: OpenLanding?
            if issueCount == beforeTapIssues {
                activeOpenIssuePhase = .landingProbe
                enteredLandingProbe = true
                settledWorkbench = waitForOpenInstanceWorkbench(
                    app,
                    deadline: openDeadline,
                    consent: &consent,
                    axIssues: &axIssues
                )
            } else {
                settledWorkbench = nil
            }

            if let settledWorkbench, issueCount == beforeTapIssues {
                let consentOutcome = consent.outcome(reachedStableWorkbench: true)
                if consentOutcome == .notPassed {
                    // OAuth consent was observed without tapping Continue, yet Workbench
                    // later stabilized on its own: fail closed without reading Account or
                    // tapping anything further, while truthfully reporting stable Workbench.
                    let fpDeadline = ProcessInfo.processInfo.systemUptime + Self.fingerprintReadCap
                    let fpRead = runDiagnosticObservation(fallback: Optional<LandingFingerprint>.none) { flag in
                        readLandingFingerprint(in: app, web: web, deadline: fpDeadline, issueFlag: flag)
                    }
                    openObservation = OpenInstanceObservation(
                        issuePhase: .none,
                        issueType: .none,
                        issueClass: nil,
                        axIssues: axIssues,
                        consentTapped: consent.tapped,
                        consentOutcome: .notPassed,
                        rowTapReturned: rowTapReturned,
                        postTapNav: rowTapReturned ? .leftList : .unknown,
                        landingReads: nil,
                        landing: settledWorkbench,
                        accountSignedIn: nil,
                        observation: .valid,
                        fingerprint: fpRead.hadIssue ? nil : fpRead.value
                    )
                    return (.failed, .wrongLanding)
                }
                settledOpenLanding = settledWorkbench
                openObservation = OpenInstanceObservation(
                    issuePhase: .none,
                    issueType: .none,
                    issueClass: nil,
                    axIssues: axIssues,
                    consentTapped: consent.tapped,
                    consentOutcome: consentOutcome,
                    rowTapReturned: rowTapReturned,
                    postTapNav: rowTapReturned ? .leftList : .unknown,
                    landingReads: nil,
                    landing: settledWorkbench,
                    accountSignedIn: nil,
                    observation: nil,
                    fingerprint: nil
                )
                return (.passed, .ok)
            }

            let hadIssue = issueCount != beforeTapIssues
            let phase: OpenIssuePhase = hadIssue
                ? (firstOpenStrictIssue?.phase ?? (enteredLandingProbe ? .landingProbe : .tap))
                : .none
            let issueType: OpenIssueType = hadIssue ? (firstOpenStrictIssue?.type ?? .unknownType) : .none
            let issueClass: RehearsalOpenIssueClass? = hadIssue ? (firstOpenStrictIssue?.issueClass ?? .unrecognized) : nil
            let issueLine: RehearsalIssueLine? = hadIssue ? (firstOpenStrictIssue?.line ?? .absent) : nil
            let issueInTestFile: RehearsalIssueInTestFile? = hadIssue ? (firstOpenStrictIssue?.inTestFile ?? .unknown) : nil
            let issueRawType: RehearsalIssueRawType? = hadIssue ? (firstOpenStrictIssue?.rawType ?? .other) : nil
            let issueRawValue: RehearsalIssueRawValue? = hadIssue ? (firstOpenStrictIssue?.rawValue ?? .absent) : nil
            let issueSeverity: RehearsalIssueSeverity? = hadIssue ? (firstOpenStrictIssue?.severity ?? .unknown) : nil
            let issueIsFailure: RehearsalTriState? = hadIssue ? (firstOpenStrictIssue?.isFailure ?? .unknown) : nil
            let issueCallsite: RehearsalOpenIssueCallsite? = hadIssue ? (firstOpenStrictIssue?.callsite ?? .other) : nil
            let issueFirstStep: RehearsalFirstIssueStep? = hadIssue ? (runFirstIssue.first?.step ?? .unknown) : nil
            let issueFirstPhase: RehearsalFirstIssuePhase? = hadIssue ? (runFirstIssue.first?.phase ?? .unknown) : nil

            // After a single strict `landing_probe` issue from a read-only sampling callsite
            // (already delivered to XCTest unabsorbed), attempt one fresh read-only 3s stability
            // window within the same shared `openDeadline` (no old samples, no Continue tap, no
            // login/account actions). Lock the only permitted issue count to `beforeTapIssues + 1`
            // end-to-end so no second out-of-band issue can ever be absorbed into a late baseline.
            let expectedRecoveryIssueCount = beforeTapIssues + 1
            if hadIssue,
               issueCount == expectedRecoveryIssueCount,
               phase == .landingProbe,
               firstOpenStrictIssue?.callsite.isRecoverableReadOnlySample == true,
               (!consent.shown || consent.tapped)
            {
                if let recoveredWorkbench = waitForPostIssueStableWorkbench(
                    app,
                    deadline: openDeadline,
                    expectedIssueCount: expectedRecoveryIssueCount,
                    consent: &consent,
                    axIssues: &axIssues
                ) {
                    let consentOutcome = consent.outcome(reachedStableWorkbench: true)
                    if issueCount == expectedRecoveryIssueCount,
                       (consent.tapped && consentOutcome == .passed)
                        || (!consent.tapped && consentOutcome == .notShown)
                    {
                        passedWithIssueCount = expectedRecoveryIssueCount
                        settledOpenLanding = recoveredWorkbench
                        openObservation = OpenInstanceObservation(
                            issuePhase: .landingProbe,
                            issueType: issueType,
                            issueClass: issueClass,
                            issueLine: issueLine,
                            issueInTestFile: issueInTestFile,
                            issueRawType: issueRawType,
                            issueRawValue: issueRawValue,
                            issueSeverity: issueSeverity,
                            issueIsFailure: issueIsFailure,
                            issueCallsite: issueCallsite,
                            issueFirstStep: issueFirstStep,
                            issueFirstPhase: issueFirstPhase,
                            axIssues: axIssues,
                            consentTapped: consent.tapped,
                            consentOutcome: consentOutcome,
                            rowTapReturned: rowTapReturned,
                            postTapNav: rowTapReturned ? .leftList : .unknown,
                            landingReads: nil,
                            landing: recoveredWorkbench,
                            accountSignedIn: nil,
                            observation: .valid,
                            fingerprint: nil
                        )
                        return (.passedWithIssue, .testIssue)
                    }
                }
            }

            // Single read-only post-tap navigation check on the untouched failure screen before any
            // post-failure Cancel/Account observation can navigate. Never taps, waits, switches
            // consent, or alters the already-established failure.
            let postTapNav: RehearsalPostTapNav = rowTapReturned
                ? observePostTapNavOnce(in: app, web: web)
                : .unknown

            // The open already failed (`wrong_landing` or `test_issue`). Isolate extra read-only
            // observations in narrow non-strict XCTExpectFailure scopes so diagnostic AX issues
            // cannot overwrite `wrong_landing` with `test_issue` or alter the recorded `issue_phase`.
            let landingReads: Int?
            let landing: OpenLanding
            let signedIn: AccountSignedIn?
            let observation: ObservationStatus
            let fingerprint: LandingFingerprint?
            if hadIssue && phase == .landingProbe {
                let multi = observeLandingProbePostIssue(in: app, web: web, consent: &consent)
                landingReads = multi.reads
                landing = multi.landing
                signedIn = multi.signedIn
                observation = multi.observation
                fingerprint = multi.fingerprint
            } else {
                var readState = PostIssueReadState()
                var fingerprintBudget = Self.fingerprintReadCap
                let single = observePostFailureOnce(
                    in: app,
                    web: web,
                    allowWorkbench: hadIssue,
                    deadline: ProcessInfo.processInfo.systemUptime + 12,
                    fingerprintBudgetRemaining: &fingerprintBudget,
                    deferCancelWhileUnread: false,
                    state: &readState
                )
                if single.landing == .consentPage { consent.shown = true }
                landingReads = nil
                landing = single.landing
                signedIn = single.signedIn
                observation = single.observation
                fingerprint = single.fingerprint
            }
            openObservation = OpenInstanceObservation(
                issuePhase: phase,
                issueType: issueType,
                issueClass: issueClass,
                issueLine: issueLine,
                issueInTestFile: issueInTestFile,
                issueRawType: issueRawType,
                issueRawValue: issueRawValue,
                issueSeverity: issueSeverity,
                issueIsFailure: issueIsFailure,
                issueCallsite: issueCallsite,
                issueFirstStep: issueFirstStep,
                issueFirstPhase: issueFirstPhase,
                axIssues: axIssues,
                consentTapped: consent.tapped,
                consentOutcome: consent.outcome(reachedStableWorkbench: false),
                rowTapReturned: rowTapReturned,
                postTapNav: postTapNav,
                landingReads: landingReads,
                landing: landing,
                accountSignedIn: signedIn,
                observation: observation,
                fingerprint: fingerprint
            )
            return hadIssue ? (.failed, .testIssue) : (.failed, .wrongLanding)
        }
        var openConversationEntry: RehearsalConversationEntry?
        var openConversationDiag: OpenConversationDiagnostic?
        step(
            .openConversation,
            openConversationEntry: { outcome in
                guard outcome.0 == .passed, outcome.1 == .ok else { return nil }
                return openConversationEntry
            },
            openConversationDiagnostic: { outcome in
                guard outcome.0 == .failed, outcome.1 == .newConversationUnavailable else { return nil }
                return openConversationDiag
            }
        ) {
            let baseline = activeStepIssueBaseline ?? issueCount
            let landingBy = RehearsalOpenConversationLandingBy(openLanding: settledOpenLanding)
            let result = openNewConversation(in: app, web: web, baseline: baseline, landingBy: landingBy)
            openConversationEntry = result.entry
            openConversationDiag = result.diagnostic
            return result.outcome
        }
        var sendMessageDiag: RehearsalSendMessageDiagnostic?
        var sendNotHittableDiag: RehearsalSendNotHittableDiagnostic?
        var sendComposerEmptyBy: RehearsalComposerEmptyBy = .unknown
        var sendBy: RehearsalSendBy = .hittable
        var sendTapGeometry: RehearsalSendTapGeometry = .allUnknown()
        var sendBeforeTapShot: RehearsalFailureScreenshots.ShotResult?
        var sendFailureCaptureDone = false
        func currentBeforeTapShotStatus() -> RehearsalSendBeforeTapShot {
            if case .captured = sendBeforeTapShot {
                return .ok
            }
            return .withheld
        }
        func captureSendBeforeTapShotIfEnabled() {
            guard screensDirPath != nil else {
                sendBeforeTapShot = nil
                sendTapGeometry = sendTapGeometry.withBeforeTapShot(.withheld)
                return
            }
            sendBeforeTapShot = captureGuardedScreenshot(
                in: app,
                onStrictIssue: emitScreenshotStrictIssueMarkerOnce
            )
            sendTapGeometry = sendTapGeometry.withBeforeTapShot(currentBeforeTapShotStatus())
        }
        func publishSendFailureScreenshotsIfNeeded() {
            guard !sendFailureCaptureDone else { return }
            sendFailureCaptureDone = true
            let stagedBefore = sendBeforeTapShot
            sendBeforeTapShot = nil
            guard let screensDirPath, !screensDirPath.isEmpty else { return }
            let afterShot = captureGuardedScreenshot(
                in: app,
                onStrictIssue: emitScreenshotStrictIssueMarkerOnce
            )
            let plan = RehearsalFailureScreenshots.makePublishPlan(
                previous: stagedBefore,
                accountFailed: afterShot
            )
            RehearsalFailureScreenshots.publish(plan: plan, toDirectory: screensDirPath, pair: .send)
        }
        step(
            .sendMessage,
            sendMessageDiagnostic: { outcome in
                guard outcome.0 == .failed, outcome.1 == .noBubble else { return nil }
                return sendMessageDiag
            },
            sendNotHittableDiagnostic: { outcome in
                guard outcome.0 == .failed, outcome.1 == .notHittable else { return nil }
                return sendNotHittableDiag
            },
            sendComposerEmptyBy: { outcome in
                if outcome.0 == .skipped
                    || (outcome.0 == .failed && (outcome.1 == .testIssue || outcome.1 == .notHittable))
                {
                    return .unknown
                }
                return sendComposerEmptyBy
            },
            sendBy: { outcome in
                guard outcome.0 != .skipped else { return nil }
                return (outcome.0 == .failed && outcome.1 == .notHittable) ? .hittable : sendBy
            },
            sendTapGeometry: { outcome in
                let effectiveSendBy: RehearsalSendBy = (outcome.0 == .failed && outcome.1 == .notHittable) ? .hittable : sendBy
                guard outcome.0 == .failed || (outcome.0 == .passed && effectiveSendBy == .coordinate) else {
                    return nil
                }
                return sendTapGeometry
            },
            onFinalize: { outcome in
                if outcome.0 == .failed {
                    publishSendFailureScreenshotsIfNeeded()
                } else {
                    sendBeforeTapShot = nil
                }
            }
        ) {
            let baseline = activeStepIssueBaseline ?? issueCount
            func failNotHittable(
                stage: RehearsalSendNotHittableStage,
                target: XCUIElement?,
                sendRoot: XCUIElement
            ) -> Outcome {
                guard issueCount == baseline else {
                    publishSendFailureScreenshotsIfNeeded()
                    return (.failed, .testIssue)
                }
                publishSendFailureScreenshotsIfNeeded()
                sendNotHittableDiag = observeFailedSendNotHittable(
                    stage: stage,
                    entry: openConversationEntry,
                    targetElement: target,
                    sendRoot: sendRoot,
                    web: web,
                    app: app
                )
                return (.failed, .notHittable)
            }
            guard issueCount == baseline, let entry = openConversationEntry else {
                return failNotHittable(stage: .composerInspect, target: nil, sendRoot: web)
            }
            let box: XCUIElement
            let sendRoot: XCUIElement
            switch entry {
            case .homeComposer:
                let homeOutcome = inspectHomeComposer(in: web, shouldContinue: { issueCount == baseline })
                guard issueCount == baseline, case .ready(let homeBox) = homeOutcome else {
                    return failNotHittable(stage: .composerInspect, target: nil, sendRoot: web)
                }
                box = homeBox
                sendRoot = web
            case .plusSheet:
                guard let sheetState = inspectNewSessionSheet(in: web, shouldContinue: { issueCount == baseline }),
                      issueCount == baseline,
                      sheetState.isReady,
                      let sheetBox = sheetState.uniqueComposer else {
                    return failNotHittable(stage: .composerInspect, target: nil, sendRoot: web)
                }
                box = sheetBox
                // Freeze the proven unique sheet dialog as the Send root so an underlying `Send`
                // outside the dialog can never be tapped if the sheet's own `Send` is not yet ready;
                // only heading-only sheets (no dialog role) keep full-`web` Send lookup.
                sendRoot = sheetState.sheetDialog ?? web
            }
            guard issueCount == baseline,
                  markerCount(marker, in: web) == 0,
                  issueCount == baseline else {
                return failNotHittable(stage: .composerInspect, target: box, sendRoot: sendRoot)
            }
            if entry == .homeComposer {
                // Wait for async home cards (Get started / Tip of the day) to finish shifting
                // layout before tapping the composer. If the settled composer extends past the
                // WebView bottom edge before keyboard open, scroll once to bring it into view
                // (never coordinate tap; never scroll around Send).
                let settledFrame = waitForStableComposerFrame(box, within: 2.5, baseline: baseline)
                guard issueCount == baseline else { return (.failed, .testIssue) }
                if let settledFrame {
                    let alreadyHittable = hittable(box)
                    guard issueCount == baseline else { return (.failed, .testIssue) }
                    if !alreadyHittable {
                        let webFrame = web.frame
                        guard issueCount == baseline else { return (.failed, .testIssue) }
                        if validFrame(webFrame), settledFrame.maxY > webFrame.maxY {
                            web.swipeUp(velocity: .slow)
                            guard issueCount == baseline else { return (.failed, .testIssue) }
                            _ = waitForStableComposerFrame(box, within: 1.2, baseline: baseline)
                            guard issueCount == baseline else { return (.failed, .testIssue) }
                        }
                    }
                }
            }
            guard tap(box, within: 10, scroll: entry == .plusSheet ? web : nil, baseline: baseline),
                  issueCount == baseline else {
                return failNotHittable(stage: .composerTap, target: box, sendRoot: sendRoot)
            }
            let draft = "Hello! Please reply with the code \(marker)."
            box.typeText(draft)
            guard issueCount == baseline else { return (.failed, .testIssue) }
            guard awaitCondition(
                5,
                abort: { issueCount != baseline },
                { RehearsalInstancePredicates.exactDraftValue(draft).evaluate(with: box) }
            ), issueCount == baseline else {
                return failNotHittable(stage: .composerDraft, target: box, sendRoot: sendRoot)
            }
            // Capture initial `send_before_tap.png` right after typing finishes (refreshed again
            // right before any coordinate tap once the Send button frame settles).
            captureSendBeforeTapShotIfEnabled()
            // Deliberately no scrolling, keyboard dismissal, keyboard Return, or retry of Send.
            // On `home_composer`, if `tapSendOnce` fails only because XCUITest reports the unique
            // visible, enabled, unobstructed Send button as `isHittable == false`, wait up to 3s
            // for the Send button frame to settle (300ms consecutive reads), refresh the before-tap
            // screenshot, then allow ONE strictly guarded center-coordinate tap (`send_by=coordinate`)
            // and rely on downstream positive evidence (emptied composer / user bubble + agent reply).
            if tapSendOnce(in: sendRoot, within: 10, baseline: baseline) {
                guard issueCount == baseline else {
                    publishSendFailureScreenshotsIfNeeded()
                    return (.failed, .testIssue)
                }
                sendBy = .hittable
            } else {
                guard issueCount == baseline else {
                    publishSendFailureScreenshotsIfNeeded()
                    return (.failed, .testIssue)
                }
                if entry == .homeComposer {
                    let fallback = evaluateStrictHomeSendCoordinateFallback(
                        in: sendRoot,
                        web: web,
                        app: app,
                        baseline: baseline
                    )
                    sendTapGeometry = RehearsalSendTapGeometry.fromFrames(
                        buttonMinX: fallback.buttonFrame.map { Double($0.origin.x) },
                        buttonMinY: fallback.buttonFrame.map { Double($0.origin.y) },
                        buttonWidth: fallback.buttonFrame.map { Double($0.size.width) },
                        buttonHeight: fallback.buttonFrame.map { Double($0.size.height) },
                        windowWidth: fallback.windowFrame.map { Double($0.size.width) },
                        windowHeight: fallback.windowFrame.map { Double($0.size.height) },
                        settled: fallback.settled,
                        beforeTapShot: currentBeforeTapShotStatus()
                    )
                    guard issueCount == baseline else {
                        publishSendFailureScreenshotsIfNeeded()
                        return (.failed, .testIssue)
                    }
                    if let fallbackButton = fallback.button,
                       sendTapGeometry.sendTapX != .unknown,
                       sendTapGeometry.sendTapY != .unknown
                    {
                        // Refresh `send_before_tap.png` right after the Send button frame settles
                        // and immediately before dispatching the single coordinate tap.
                        captureSendBeforeTapShotIfEnabled()
                        guard issueCount == baseline else {
                            publishSendFailureScreenshotsIfNeeded()
                            return (.failed, .testIssue)
                        }
                        sendBy = .coordinate
                        fallbackButton.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
                        guard issueCount == baseline else {
                            publishSendFailureScreenshotsIfNeeded()
                            return (.failed, .testIssue)
                        }
                    } else {
                        return failNotHittable(stage: .sendTap, target: nil, sendRoot: sendRoot)
                    }
                } else {
                    return failNotHittable(stage: .sendTap, target: nil, sendRoot: sendRoot)
                }
            }
            let sendReturnedAt = ProcessInfo.processInfo.systemUptime
            var trace = RehearsalSendTraceScheduler()
            var createFailed = false
            // Keep the original strict `awaitCondition(30)` wait with zero `XCTExpectFailure` and
            // zero extra AX reads while pass-eligible. In-wait `+5`/`+15` trace slots are derived
            // purely from the first unmet branch of a clean pending strict poll whose start and end
            // both lie within that checkpoint's bounded 2s monotonic window.
            let sent = awaitCondition(30, abort: { issueCount != baseline }) {
                guard issueCount == baseline else { return false }
                sendComposerEmptyBy = .unknown
                let checkpoint = trace.beginStrictPollCheckpoint(
                    startElapsed: ProcessInfo.processInfo.systemUptime - sendReturnedAt
                )
                func recordPending(_ gate: RehearsalSendTraceGate) -> Bool {
                    guard issueCount == baseline else { return false }
                    trace.finishPendingStrictPoll(
                        checkpoint,
                        endElapsed: ProcessInfo.processInfo.systemUptime - sendReturnedAt,
                        firstUnmetGate: gate
                    )
                    return false
                }
                if text(matching: RehearsalInstancePredicates.newSessionCreateFailedLabel, in: web).exists {
                    guard issueCount == baseline else { return false }
                    createFailed = true
                    return true
                }
                guard issueCount == baseline else { return false }
                if isNewSessionSheetVisible(in: web, shouldContinue: { issueCount == baseline }) {
                    return recordPending(.sheetOpen)
                }
                guard issueCount == baseline else { return false }
                if !web.buttons.matching(RehearsalInstancePredicates.chatBackLabel).firstMatch.exists {
                    return recordPending(.chatBack)
                }
                guard issueCount == baseline else { return false }
                guard let emptied = chatComposer(in: web, shouldContinue: { issueCount == baseline }) else {
                    // Unlocated composer is always `.unknown`, never `.composerCleared`.
                    return recordPending(.unknown)
                }
                guard issueCount == baseline else { return false }
                let rawComposerValue = emptied.value
                guard issueCount == baseline else { return false }
                let emptyBy = RehearsalInstancePredicates.classifySendComposerEmpty(
                    rawValue: rawComposerValue,
                    readAXPlaceholder: {
                        guard issueCount == baseline else { return nil }
                        return emptied.placeholderValue
                    }
                )
                guard issueCount == baseline else { return false }
                sendComposerEmptyBy = emptyBy
                if !emptyBy.isEmpty {
                    return recordPending(.composerCleared)
                }
                guard issueCount == baseline else { return false }
                // The Agent may have already replied before the next accessibility poll.
                if markerCount(marker, in: web) >= 1 && issueCount == baseline {
                    return true
                }
                return recordPending(.marker)
            }
            guard issueCount == baseline else { return (.failed, .testIssue) }
            if sent && !createFailed {
                return (.passed, .ok)
            }
            if createFailed {
                // Irrevocable early `create_failed`: stop immediately with `source=wait` and leave
                // unread snapshot fields and unreached checkpoints as `unknown` (no extra probe).
                sendMessageDiag = RehearsalSendMessageDiagnostic.earlyCreateFailed(
                    trace5: trace.gate5,
                    trace15: trace.gate15
                )
                return (.failed, .noBubble)
            }
            // Normal 30s timeout (failure is now irrevocably chosen): capture `send_after_tap.png`
            // BEFORE running the isolated `+30` boundary probe. Only run the `+30` probe if we
            // exited within its short 2s start window (`[30, 32]`). If a slow synchronous decisive
            // AX poll returned well after 30s, emit an all-unknown timeout snapshot (`30:unknown`)
            // instead of mislabeling an arbitrarily late read as `+30`.
            publishSendFailureScreenshotsIfNeeded()
            let timeoutElapsed = ProcessInfo.processInfo.systemUptime - sendReturnedAt
            if trace.canStartTimeoutBoundaryProbe(elapsed: timeoutElapsed) {
                let finalSample = probeSendMessageSnapshot(
                    in: web,
                    draft: draft,
                    marker: marker,
                    budgetSeconds: 4
                )
                sendMessageDiag = RehearsalSendMessageDiagnostic.fromTimeoutProbe(
                    sheetVisible: finalSample.sheetVisible,
                    chatBack: finalSample.chatBack,
                    composerEmpty: finalSample.composerEmpty,
                    markerCount: finalSample.markerCount,
                    createFailed: finalSample.createFailed,
                    trace5: trace.gate5,
                    trace15: trace.gate15,
                    composerDiagnostic: finalSample.composerDiagnostic
                )
            } else {
                sendMessageDiag = RehearsalSendMessageDiagnostic.fromTimeoutProbe(
                    sheetVisible: .unknown,
                    chatBack: .unknown,
                    composerEmpty: .unknown,
                    markerCount: nil,
                    createFailed: .unknown,
                    trace5: trace.gate5,
                    trace15: trace.gate15
                )
            }
            return (.failed, .noBubble)
        }
        step(
            .agentReply,
            agentBubble: { _ in .unknown },
            onFinalize: { outcome in
                guard outcome.0 == .passed, screensDirPath != nil else { return }
                previousStepShot = captureGuardedScreenshot(
                    in: app,
                    onStrictIssue: emitScreenshotStrictIssueMarkerOnce
                )
            }
        ) {
            let baseline = activeStepIssueBaseline ?? issueCount
            guard issueCount == baseline else { return (.failed, .testIssue) }
            if awaitCondition(120, abort: { issueCount != baseline }, { markerCount(marker, in: web) >= 2 && issueCount == baseline }) {
                return (.passed, .ok)
            }
            guard issueCount == baseline else { return (.failed, .testIssue) }
            // `ChatPage.tsx` currently renders user/agent/working/system rows as plain `<div>`s
            // without ARIA roles, labels, or ids, so XCUITest cannot reliably prove non-user
            // bubble presence/absence; fail closed as `agent_bubble=unknown` -> `ax_unread`.
            return (.failed, RehearsalRecordFormatter.agentReplyTimeoutDetail(agentBubble: .unknown))
        }
        step(.voiceConsent) {
            let baseline = activeStepIssueBaseline ?? issueCount
            guard issueCount == baseline else { return (.failed, .testIssue) }
            // A fresh simulator does not reset account consent. A hold with a grant can record.
            let consentState = env["REHEARSAL_VOICE_CONSENT_STATE"]
            if consentState == "granted" { return (.skipped, .consentGranted) }
            guard env["REHEARSAL_VOICE_CONSENT_PROBE"] == "true", consentState == "declined" else {
                return (.skipped, .consentStateUnproven)
            }
            guard let box = chatComposer(in: web, shouldContinue: { issueCount == baseline }),
                  issueCount == baseline,
                  isEmpty(box),
                  issueCount == baseline,
                  hittable(box),
                  issueCount == baseline else {
                return issueCount == baseline ? (.skipped, .unavailable) : (.failed, .testIssue)
            }
            box.press(forDuration: 1.2)
            guard issueCount == baseline else { return (.failed, .testIssue) }
            let consent = text(matching: RehearsalInstancePredicates.voiceConsentTitleLabel, in: web)
            guard consent.waitForExistence(timeout: 10), issueCount == baseline else {
                return issueCount == baseline ? (.skipped, .unavailable) : (.failed, .testIssue)
            }
            // Leave without tapping any dialog control. Relaunching with the same language
            // arguments restores the instance with the existing session; this is not a sign-out
            // or a consent answer.
            app.terminate()
            guard issueCount == baseline else { return (.failed, .testIssue) }
            app.launchArguments = Self.launchLanguage
            app.launch()
            guard issueCount == baseline,
                  app.wait(for: .runningForeground, timeout: 30),
                  issueCount == baseline else {
                return issueCount == baseline ? (.failed, .wrongLanding) : (.failed, .testIssue)
            }
            return waitForWorkbench(app) && issueCount == baseline ? (.passed, .ok) : (.failed, .wrongLanding)
        }
        var accountAndDataDiag: RehearsalAccountAndDataDiagnostic?
        var accountFailureCaptureDone = false
        func publishAccountFailureScreenshotsIfNeeded() {
            guard !accountFailureCaptureDone else { return }
            accountFailureCaptureDone = true
            let stagedPrevious = previousStepShot
            previousStepShot = nil
            guard let screensDirPath, !screensDirPath.isEmpty else { return }
            let failedShot = captureGuardedScreenshot(
                in: app,
                onStrictIssue: emitScreenshotStrictIssueMarkerOnce
            )
            let plan = RehearsalFailureScreenshots.makePublishPlan(
                previous: stagedPrevious,
                accountFailed: failedShot
            )
            RehearsalFailureScreenshots.publish(plan: plan, toDirectory: screensDirPath)
        }
        step(
            .accountAndData,
            accountAndDataDiagnostic: { outcome in
                guard outcome.0 == .failed else { return nil }
                return accountAndDataDiag ?? .allUnknownBetweenSteps
            },
            onFinalize: { outcome in
                if outcome.0 == .failed {
                    publishAccountFailureScreenshotsIfNeeded()
                } else {
                    previousStepShot = nil
                }
            }
        ) {
            let baseline = activeStepIssueBaseline ?? issueCount
            let avatar = web.buttons.matching(RehearsalInstancePredicates.accountAvatarLabel).firstMatch
            let accountContext = web.buttons.matching(RehearsalInstancePredicates.switchInstanceLabel).firstMatch
            func finishFailed(
                detail: Detail,
                stage: RehearsalAccountFailureStage,
                targetKind: AccountDiagTarget
            ) -> Outcome {
                let lockedOutcome: Outcome = issueCount == baseline ? (.failed, detail) : (.failed, .testIssue)
                let effectiveStage: RehearsalAccountFailureStage = lockedOutcome.1 == .testIssue ? .strictIssue : stage
                // Capture `account_step_failed.png` immediately after locking failure and BEFORE
                // the post-failure diagnostic AX queries run.
                publishAccountFailureScreenshotsIfNeeded()
                accountAndDataDiag = observeFailedAccountAndData(
                    stage: effectiveStage,
                    targetKind: targetKind,
                    avatar: avatar,
                    accountContext: accountContext,
                    in: app
                )
                return lockedOutcome
            }
            guard issueCount == baseline else {
                return finishFailed(detail: .testIssue, stage: .strictIssue, targetKind: .avatar)
            }
            let avatarHittable = hittable(avatar)
            guard issueCount == baseline else {
                return finishFailed(detail: .testIssue, stage: .strictIssue, targetKind: .avatar)
            }
            if !avatarHittable {
                _ = tap(web.buttons.matching(RehearsalInstancePredicates.chatBackLabel).firstMatch, within: 10, baseline: baseline)
                guard issueCount == baseline else {
                    return finishFailed(detail: .testIssue, stage: .strictIssue, targetKind: .avatar)
                }
            }
            var lastPreSheetStage: RehearsalAccountFailureStage = .unknown
            let preSheetReady = awaitCondition(
                15,
                abort: { issueCount != baseline },
                {
                    let contextReady = hittable(accountContext)
                    guard issueCount == baseline else { return false }
                    if !contextReady {
                        lastPreSheetStage = .switchInstance
                        return false
                    }
                    let avatarReady = hittable(avatar)
                    guard issueCount == baseline else { return false }
                    if !avatarReady {
                        lastPreSheetStage = .avatar
                        return false
                    }
                    return true
                }
            )
            guard preSheetReady, issueCount == baseline else {
                let targetKind: AccountDiagTarget = lastPreSheetStage == .switchInstance ? .switchInstance : .avatar
                return finishFailed(detail: .notHittable, stage: lastPreSheetStage, targetKind: targetKind)
            }
            guard tap(avatar, within: 15, baseline: baseline), issueCount == baseline else {
                return finishFailed(detail: .notHittable, stage: .avatar, targetKind: .avatar)
            }
            // Scroll the presented `#sheet-account` web view, not the runtime web view behind it.
            let accountSheet = app.webViews.containing(.button, identifier: "Account and data").firstMatch
            let row = accountSheet.buttons["Account and data"].firstMatch
            guard issueCount == baseline,
                  tap(row, within: 20, scroll: accountSheet, baseline: baseline),
                  issueCount == baseline else {
                return finishFailed(detail: .notFound, stage: .accountSheetRow, targetKind: .element(row))
            }
            let privacyButton = app.buttons["Privacy policy"].firstMatch
            let privacyConfirmed = awaitCondition(15, abort: { issueCount != baseline }) {
                privacyButton.exists && issueCount == baseline
            }
            guard privacyConfirmed, issueCount == baseline else {
                return finishFailed(detail: .notFound, stage: .privacyConfirm, targetKind: .element(privacyButton))
            }
            return (.passed, .ok)
        }
        step(.privacyPolicy) {
            let baseline = activeStepIssueBaseline ?? issueCount
            guard issueCount == baseline else { return (.failed, .testIssue) }
            // This is the native modal's toolbar, not a title from the webpage. Its host appears
            // once WKWebView reports a URL; no request URL or document text is read out.
            let bar = app.navigationBars["avibe.bot"].firstMatch
            let close = bar.buttons[Self.done].firstMatch
            let viewCount = app.webViews.count
            guard issueCount == baseline,
                  !bar.exists,
                  issueCount == baseline,
                  tap(app.buttons["Privacy policy"].firstMatch, within: 15, baseline: baseline),
                  issueCount == baseline else {
                return issueCount == baseline ? (.failed, .notHittable) : (.failed, .testIssue)
            }
            guard awaitCondition(
                20,
                abort: { issueCount != baseline },
                {
                    hittable(close)
                        && issueCount == baseline
                        && (app.webViews.count > viewCount || !app.buttons["Privacy policy"].firstMatch.exists && app.webViews.count > 0)
                        && issueCount == baseline
                }
            ), issueCount == baseline else {
                return issueCount == baseline ? (.failed, .notFound) : (.failed, .testIssue)
            }
            close.tap()
            guard issueCount == baseline else { return (.failed, .testIssue) }
            return awaitCondition(10, abort: { issueCount != baseline }) {
                !bar.exists && issueCount == baseline && app.buttons["Privacy policy"].firstMatch.exists && issueCount == baseline
            } && issueCount == baseline
                ? (.passed, .ok) : (issueCount == baseline ? (.failed, .notFound) : (.failed, .testIssue))
        }
        step(.deleteAccountEntry) {
            let baseline = activeStepIssueBaseline ?? issueCount
            guard issueCount == baseline else { return (.failed, .testIssue) }
            // Existence only. Never open this row, even on a simulator.
            let exists = app.buttons["Delete account"].firstMatch.waitForExistence(timeout: 10)
            guard issueCount == baseline else { return (.failed, .testIssue) }
            return exists ? (.passed, .ok) : (.failed, .notFound)
        }
    }

    private func step(
        _ step: Step,
        observation: (Outcome) -> OpenInstanceObservation? = { _ in nil },
        openConversationEntry: (Outcome) -> RehearsalConversationEntry? = { _ in nil },
        openConversationDiagnostic: (Outcome) -> OpenConversationDiagnostic? = { _ in nil },
        sendMessageDiagnostic: (Outcome) -> RehearsalSendMessageDiagnostic? = { _ in nil },
        sendNotHittableDiagnostic: (Outcome) -> RehearsalSendNotHittableDiagnostic? = { _ in nil },
        sendComposerEmptyBy: (Outcome) -> RehearsalComposerEmptyBy? = { _ in nil },
        sendBy: (Outcome) -> RehearsalSendBy? = { _ in nil },
        sendTapGeometry: (Outcome) -> RehearsalSendTapGeometry? = { _ in nil },
        accountAndDataDiagnostic: (Outcome) -> RehearsalAccountAndDataDiagnostic? = { _ in nil },
        agentBubble: (Outcome) -> RehearsalAgentBubble? = { _ in nil },
        acceptedIssueCountForPassedWithIssue: () -> Int? = { nil },
        onFinalize: (Outcome) -> Void = { _ in },
        _ run: () -> Outcome
    ) {
        let start = ProcessInfo.processInfo.systemUptime
        let before = issueCount
        let alreadyFailed = failed
        let recordIssuesBefore: Int? = passedOpenWithIssue ? before : nil
        let betweenStepsIssue = pendingBetweenStepsStrictIssue
        firstStepStrictIssue = nil
        var outcome: Outcome
        if alreadyFailed {
            outcome = (.skipped, .afterFailure)
        } else if before != lastStepEndIssueCount {
            // A strict XCTest issue arrived between steps: do not execute this step's UI action;
            // fail closed as `test_issue` and latch `failed = true` for all later steps.
            outcome = (.failed, .testIssue)
        } else {
            pendingBetweenStepsStrictIssue = nil
            activeStep = step
            activeStepIssueBaseline = before
            defer {
                activeStep = nil
                activeStepIssueBaseline = nil
            }
            outcome = run()
            let allowedPassedWithIssue = step == .openInstance
                && outcome.0 == .passedWithIssue
                && acceptedIssueCountForPassedWithIssue() == issueCount
            if issueCount != before && !allowedPassedWithIssue {
                outcome = (.failed, .testIssue)
            }
        }
        if outcome.0 == .passedWithIssue {
            passedOpenWithIssue = true
        }
        failed = failed || outcome.0 == .failed
        lastStepEndIssueCount = issueCount
        let ms = RehearsalRecordFormatter.clampMilliseconds(
            Int((ProcessInfo.processInfo.systemUptime - start) * 1_000)
        )
        let resolvedObservation = observation(outcome)
        pendingBetweenStepsStrictIssue = nil
        let stepIssue: RehearsalStepIssueDiagnostic?
        if step != .openInstance, outcome.0 == .failed, outcome.1 == .testIssue {
            let local = firstStepStrictIssue ?? betweenStepsIssue
            stepIssue = RehearsalStepIssueDiagnostic(
                issueType: local?.type ?? .unknownType,
                issueClass: local?.issueClass ?? .unrecognized,
                issueRawType: local?.rawType ?? .other,
                issueRawValue: local?.rawValue ?? .absent,
                issueSeverity: local?.severity ?? .unknown,
                issueIsFailure: local?.isFailure ?? .unknown,
                firstStep: runFirstIssue.first?.step ?? .unknown,
                firstPhase: runFirstIssue.first?.phase ?? .unknown
            )
        } else {
            stepIssue = nil
        }
        print(RehearsalRecordFormatter.formatRecord(
            step: step,
            result: outcome.0,
            ms: ms,
            detail: outcome.1,
            observation: resolvedObservation,
            openConversationEntry: openConversationEntry(outcome),
            openConversationDiagnostic: openConversationDiagnostic(outcome),
            sendMessageDiagnostic: sendMessageDiagnostic(outcome),
            sendNotHittableDiagnostic: sendNotHittableDiagnostic(outcome),
            sendComposerEmptyBy: sendComposerEmptyBy(outcome),
            sendBy: sendBy(outcome),
            sendTapGeometry: sendTapGeometry(outcome),
            accountAndDataDiagnostic: accountAndDataDiagnostic(outcome),
            stepIssue: stepIssue,
            agentBubble: agentBubble(outcome),
            issuesBefore: recordIssuesBefore
        ))
        onFinalize(outcome)
    }

    private func signIn(_ app: XCUIApplication, web: XCUIElement, password: String) -> Outcome {
        guard tap(web.buttons["Continue with email"].firstMatch, within: 90),
              tap(web.buttons["Sign in with password"].firstMatch, within: 25, scroll: web)
        else { return (.failed, .notHittable) }
        let email = web.textFields["Email"].firstMatch
        guard tap(email, within: 15) else { return (.failed, .notHittable) }
        email.typeText(Self.demoEmail)
        guard typeSecureText(password, in: web, app: app) else {
            return (.failed, .passwordFieldNotFocused)
        }
        guard tap(web.buttons["Sign in"].firstMatch, within: 15, scroll: web) else {
            return (.failed, .notHittable)
        }
        let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        return awaitCondition(60) {
            // Handle only the password-save interstitial, never accept or save anything.
            let save = springboard.alerts.matching(NSPredicate(format: "label CONTAINS[c] %@", "password")).firstMatch
            if let button = [save.buttons["Not Now"].firstMatch, save.buttons["Never for This Website"].firstMatch]
                .first(where: hittable) { button.tap() }
            if text("Time for a new password.", in: web).exists {
                let proceed = web.buttons["Continue"].firstMatch
                if hittable(proceed) { proceed.tap() }
            }
            return isOnInstancesOrEmptyScreen(in: web)
        } ? (.passed, .ok) : (.failed, .notSignedIn)
    }

    private func typeSecureText(_ value: String, in web: XCUIElement, app: XCUIApplication) -> Bool {
        let fields = web.secureTextFields.matching(identifier: "Password")
        var swipes = 0
        guard awaitCondition(15, {
            guard fields.count == 1, web.secureTextFields.count == 1 else { return false }
            let field = fields.firstMatch
            guard field.elementType == .secureTextField else { return false }
            if unobstructedHittable(field, in: app, web: web) { return true }
            if swipes < 3, field.exists {
                web.swipeUp(velocity: .slow)
                swipes += 1
            }
            return false
        }) else { return false }
        let field = fields.firstMatch
        guard fields.count == 1, web.secureTextFields.count == 1,
              field.elementType == .secureTextField,
              unobstructedHittable(field, in: app, web: web) else { return false }
        field.tap()
        // Wait for keyboard focus on the Password field (screens.tsx scrolls on focus) and fail
        // closed without typing on any doubt, so a password can never land in the Email field.
        guard awaitCondition(5, {
            fields.count == 1
                && web.secureTextFields.count == 1
                && fields.matching(Self.keyboardFocusPredicate).count == 1
                && web.textFields.matching(Self.keyboardFocusPredicate).count == 0
        }) else { return false }
        guard fields.count == 1,
              web.secureTextFields.count == 1,
              fields.matching(Self.keyboardFocusPredicate).count == 1,
              web.textFields.matching(Self.keyboardFocusPredicate).count == 0 else { return false }
        field.typeText(value)
        return true
    }

    private func instanceRow(in web: XCUIElement, onlineOnly: Bool = false) -> XCUIElement? {
        // InstanceListRow (`ui/src/mobile/InstanceList.tsx`) renders 2 text spans (name and subline:
        // `<host>`, `Shared by <owner> · <host>`, or `Offline · <host>`) plus an `aria-label="Online"`
        // dot when online. In iOS WebKit AX, `<button>` flattens those into its accessible label
        // ending with the host (proven by SendProbeUITests). Match the exact host at the end of the
        // row's label (or a child staticText ending with `· <host>` / equal to `<host>` if not
        // flattened), fail closed on ambiguity, and never read or print the label.
        let exactHost = NSRegularExpression.escapedPattern(for: Self.host)
        let hostLabel = NSPredicate(format: "label MATCHES[c] %@", "(?s)(?:.*(?:\\s|·))?\(exactHost)\\s*")
        let byLabel = web.buttons.matching(hostLabel)
        let labelCount = byLabel.count
        if labelCount > 1 { return nil }
        if labelCount == 1 {
            guard onlineOnly else { return byLabel.firstMatch }
            let onlineLabel = NSCompoundPredicate(andPredicateWithSubpredicates: [
                hostLabel,
                NSPredicate(format: "NOT (label MATCHES[c] %@) AND NOT (label CONTAINS[c] %@)",
                            "(?s).*Offline\\s*·\\s*\(exactHost)\\s*", "is offline"),
            ])
            return web.buttons.matching(onlineLabel).count == 1 ? byLabel.firstMatch : nil
        }

        let hostText = NSPredicate(format: "label ==[c] %@ OR label ENDSWITH[c] %@", Self.host, "· \(Self.host)")
        let byChild = web.buttons.containing(hostText)
        guard byChild.count == 1 else { return nil }
        let row = byChild.firstMatch
        if onlineOnly {
            let offlineText = NSPredicate(format: "label ==[c] %@ OR label CONTAINS[c] %@",
                                          "Offline · \(Self.host)", "is offline")
            guard row.staticTexts.matching(offlineText).count == 0 else { return nil }
        }
        return row
    }

    private enum OpenScreenState {
        case error
        case consent
        case signIn
        case welcomeOrList
        case workbenchMember
        case workbench
        case other
    }

    private func classifyOpenInstanceScreen(
        in app: XCUIApplication,
        web: XCUIElement,
        shouldContinue: () -> Bool = { true }
    ) -> OpenScreenState {
        // Priority: native failure -> web error -> OAuth consent -> sign-in/welcome/list ->
        // member tab-bar workbench (even when a MemberHome composer is also present) -> legacy
        // composer workbench.
        guard shouldContinue() else { return .other }
        if shows("listener-recovery-failure", in: app) { return .error }
        guard shouldContinue() else { return .other }
        if shows("runtime-open-timeout-notice", in: app) { return .error }
        guard shouldContinue() else { return .other }
        guard web.exists, shouldContinue() else { return .other }
        if hasWebOpenError(in: web) { return .error }
        guard shouldContinue() else { return .other }
        if hasOAuthConsentMarker(in: web) { return .consent }
        guard shouldContinue() else { return .other }
        if isWebLoginPage(in: web) { return .signIn }
        guard shouldContinue() else { return .other }
        if isOnInstancesOrEmptyScreen(in: web) { return .welcomeOrList }
        guard shouldContinue() else { return .other }
        if isBundledWelcomeScreen(in: web) { return .welcomeOrList }
        guard shouldContinue() else { return .other }
        if hasOtherSignInControls(in: web) { return .signIn }
        guard shouldContinue() else { return .other }
        if withOpenIssueCallsite(.navQuery, { memberTabBarCenterNewButton(in: web, shouldContinue: shouldContinue) }) != nil {
            return .workbenchMember
        }
        guard shouldContinue() else { return .other }
        if withOpenIssueCallsite(.composerQuery, { workbenchComposer(in: web, shouldContinue: shouldContinue) }) != nil {
            return .workbench
        }
        return .other
    }

    private func waitForWorkbench(_ app: XCUIApplication) -> Bool {
        var stableSince: TimeInterval?
        var signInSince: TimeInterval?
        var terminal = false
        var workbench = false
        let beforeIssues = issueCount
        _ = awaitCondition(60) {
            if acceptAIConsentIfPresent(in: app, captureScreenshot: false) {
                stableSince = nil
                signInSince = nil
                return false
            }
            let screen = classifyRehearsalScreen(in: app)
            guard issueCount == beforeIssues else { return false }
            let now = ProcessInfo.processInfo.systemUptime
            if screen == .error || shows("listener-recovery-failure", in: app) || shows("runtime-open-timeout-notice", in: app) {
                terminal = true
            } else if screen == .consent {
                terminal = true
            } else {
                let awaiting = shows("runtime-open-awaiting-user", in: app)
                signInSince = awaiting || screen == .signIn ? signInSince ?? now : nil
                terminal = signInSince.map { now - $0 >= GateEvidence.awaitingUserSeconds } ?? false
                let loading = ["runtime-open-progress", "listener-recovery-progress", "held-retry-progress", "runtime-skeleton"]
                    .contains { shows($0, in: app) }
                stableSince = screen == .workbench && !loading && !awaiting ? stableSince ?? now : nil
                workbench = stableSince.map { now - $0 >= GateEvidence.stableWorkbenchSeconds } ?? false
            }
            return terminal || workbench
        }
        return workbench && issueCount == beforeIssues
    }

    private enum OpenInstanceSample {
        case error
        case aiConsent
        case consent
        case regular(screen: OpenScreenState, awaiting: Bool, loading: Bool)
    }

    private func sampleOpenInstancePage(
        in app: XCUIApplication,
        web: XCUIElement,
        axIssues: inout Int
    ) -> (value: OpenInstanceSample?, discardedByAXIssue: Bool, hadStrictIssue: Bool) {
        runOpenInstancePageSample(axIssues: &axIssues) { tracker -> OpenInstanceSample? in
            let keepGoing = { tracker.shouldContinue }
            if withOpenIssueCallsite(.pageClassify, { shows("ai-consent-agree", in: app) }) {
                return .aiConsent
            }
            guard keepGoing() else { return nil }
            let screen = withOpenIssueCallsite(.pageClassify) {
                classifyOpenInstanceScreen(in: app, web: web, shouldContinue: keepGoing)
            }
            guard keepGoing() else { return nil }
            switch screen {
            case .error:
                return .error
            case .consent:
                return .consent
            case .signIn, .welcomeOrList, .workbenchMember, .workbench, .other:
                let awaiting = withOpenIssueCallsite(.awaiting) {
                    shows("runtime-open-awaiting-user", in: app)
                }
                guard keepGoing() else { return nil }
                let loading = withOpenIssueCallsite(.loading) {
                    ["runtime-open-progress", "listener-recovery-progress", "held-retry-progress", "runtime-skeleton"]
                        .contains { keepGoing() && shows($0, in: app) }
                }
                guard keepGoing() else { return nil }
                return .regular(screen: screen, awaiting: awaiting, loading: loading)
            }
        }
    }

    private func waitForOpenInstanceWorkbench(
        _ app: XCUIApplication,
        deadline: TimeInterval,
        consent: inout OAuthConsentTrace,
        axIssues: inout Int
    ) -> OpenLanding? {
        var stability = RehearsalOpenInstanceStability(
            deadline: deadline,
            requiredStableSeconds: GateEvidence.stableWorkbenchSeconds
        )
        var signInSince: TimeInterval?
        var consentTappedAt: TimeInterval?
        var leftConsentAfterTap = false
        var terminal = false
        var settledWorkbench: OpenLanding?
        let web = app.webViews.firstMatch
        let beforeIssues = issueCount
        while stability.hasBudget(at: ProcessInfo.processInfo.systemUptime)
            && issueCount == beforeIssues
            && !terminal
            && settledWorkbench == nil
        {
            let sampleRead = sampleOpenInstancePage(in: app, web: web, axIssues: &axIssues)
            guard !sampleRead.hadStrictIssue, issueCount == beforeIssues else {
                // Short-circuit immediately on any strict / non-whitelisted issue.
                stability.reset()
                signInSince = nil
                break
            }
            guard !sampleRead.discardedByAXIssue, let sample = sampleRead.value else {
                // Tolerated transient AX snapshot failure: discard the entire round (never update
                // landing or consent) and reset stability so bad samples cannot bridge 3s.
                stability.reset()
                signInSince = nil
                if stability.hasBudget(at: ProcessInfo.processInfo.systemUptime) {
                    Thread.sleep(forTimeInterval: 0.4)
                }
                continue
            }
            let now = ProcessInfo.processInfo.systemUptime
            guard stability.hasBudget(at: now) else {
                // A synchronous sample that completed at or past `deadline` must never pass
                // stability or trigger an OAuth Continue tap.
                stability.reset()
                break
            }
            switch sample {
            case .error:
                stability.reset()
                terminal = true
            case .aiConsent:
                // Native "Before you start" AI-service consent sheet: accept it outside
                // AX-tolerance and exclude its dwell time from `open_instance` stability.
                stability.reset()
                signInSince = nil
                let sheetStart = ProcessInfo.processInfo.systemUptime
                _ = acceptAIConsentIfPresent(in: app, captureScreenshot: false)
                stability.extendDeadline(by: ProcessInfo.processInfo.systemUptime - sheetStart)
            case .consent:
                stability.reset()
                signInSince = nil
                consent.shown = true
                if let tappedAt = consentTappedAt {
                    // Still there after the tap, or back again: Continue did not get through.
                    if leftConsentAfterTap || now - tappedAt > GateEvidence.consentSettleSeconds {
                        terminal = true
                    }
                } else {
                    // OAuth host check, unique Continue lookup, hittable check, safety
                    // re-verification, and the single Continue tap all remain strictly outside the
                    // AX tolerance scope (never crossing any controller tap), and every stage
                    // re-checks the same explicit wait `deadline` before tapping.
                    withOpenIssueCallsite(.consentRecheck) {
                        let hostMatches = consentNames(host: Self.host, in: web)
                        guard issueCount == beforeIssues,
                              stability.canTapStrictContinue(at: ProcessInfo.processInfo.systemUptime) else {
                            return
                        }
                        guard hostMatches else {
                            terminal = true
                            return
                        }
                        let continues = web.buttons.matching(NSPredicate(format: "label == %@", "Continue"))
                        let continueCount = continues.count
                        guard issueCount == beforeIssues,
                              stability.canTapStrictContinue(at: ProcessInfo.processInfo.systemUptime) else {
                            return
                        }
                        if continueCount > 1 {
                            terminal = true
                        } else if continueCount == 1 {
                            let button = continues.firstMatch
                            if hittable(button) {
                                guard issueCount == beforeIssues,
                                      stability.canTapStrictContinue(at: ProcessInfo.processInfo.systemUptime),
                                      web.exists,
                                      workbenchComposer(in: web) == nil,
                                      hasOAuthConsentMarker(in: web),
                                      consentNames(host: Self.host, in: web),
                                      continues.count == 1,
                                      hittable(button),
                                      issueCount == beforeIssues else {
                                    return
                                }
                                let tapNow = ProcessInfo.processInfo.systemUptime
                                guard stability.canTapStrictContinue(at: tapNow) else {
                                    return
                                }
                                consent.tapped = true
                                consentTappedAt = tapNow
                                button.tap()
                            }
                        }
                    }
                }
            case .regular(let screen, let awaiting, let loading):
                if consentTappedAt != nil { leftConsentAfterTap = true }
                signInSince = awaiting || screen == .signIn ? signInSince ?? now : nil
                terminal = signInSince.map { now - $0 >= GateEvidence.awaitingUserSeconds } ?? false
                let observedWorkbench: OpenLanding?
                switch screen {
                case .workbenchMember: observedWorkbench = .workbenchMember
                case .workbench: observedWorkbench = .workbench
                default: observedWorkbench = nil
                }
                if let settledRaw = stability.recordCleanSample(
                    landing: observedWorkbench?.rawValue,
                    loading: loading,
                    awaiting: awaiting,
                    at: now
                ) {
                    settledWorkbench = OpenLanding(rawValue: settledRaw)
                }
            }
            if !terminal && settledWorkbench == nil && issueCount == beforeIssues
                && stability.hasBudget(at: ProcessInfo.processInfo.systemUptime)
            {
                Thread.sleep(forTimeInterval: 0.4)
            }
        }
        return issueCount == beforeIssues ? settledWorkbench : nil
    }

    /// Starts a fresh 3-second read-only stability window within the same `open_instance` shared
    /// `deadline` after a strict issue from a read-only sampling callsite was recorded in
    /// `landing_probe`. Never reuses pre-issue samples, never taps Continue or any control, never
    /// restarts sign-in, and aborts immediately on deadline expiry, any second strict issue,
    /// product error, or OAuth consent.
    private func waitForPostIssueStableWorkbench(
        _ app: XCUIApplication,
        deadline: TimeInterval,
        expectedIssueCount: Int,
        consent: inout OAuthConsentTrace,
        axIssues: inout Int
    ) -> OpenLanding? {
        guard issueCount == expectedIssueCount, !consent.shown || consent.tapped else { return nil }
        var stability = RehearsalOpenInstanceStability(
            deadline: deadline,
            requiredStableSeconds: GateEvidence.stableWorkbenchSeconds
        )
        var signInSince: TimeInterval?
        var settledWorkbench: OpenLanding?
        let web = app.webViews.firstMatch
        guard issueCount == expectedIssueCount else { return nil }

        while stability.hasBudget(at: ProcessInfo.processInfo.systemUptime)
            && issueCount == expectedIssueCount
            && settledWorkbench == nil
        {
            let sampleRead = sampleOpenInstancePage(in: app, web: web, axIssues: &axIssues)
            guard !sampleRead.hadStrictIssue, issueCount == expectedIssueCount else {
                stability.reset()
                return nil
            }
            guard !sampleRead.discardedByAXIssue, let sample = sampleRead.value else {
                stability.reset()
                signInSince = nil
                if stability.hasBudget(at: ProcessInfo.processInfo.systemUptime) {
                    Thread.sleep(forTimeInterval: 0.4)
                }
                continue
            }
            let now = ProcessInfo.processInfo.systemUptime
            guard stability.hasBudget(at: now) else {
                stability.reset()
                return nil
            }
            switch sample {
            case .error:
                stability.reset()
                return nil
            case .aiConsent:
                stability.reset()
                return nil
            case .consent:
                stability.reset()
                consent.shown = true
                return nil
            case .regular(let screen, let awaiting, let loading):
                signInSince = awaiting || screen == .signIn ? signInSince ?? now : nil
                if let since = signInSince, now - since >= GateEvidence.awaitingUserSeconds {
                    stability.reset()
                    return nil
                }
                let observedWorkbench: OpenLanding?
                switch screen {
                case .workbenchMember: observedWorkbench = .workbenchMember
                case .workbench: observedWorkbench = .workbench
                default: observedWorkbench = nil
                }
                if let settledRaw = stability.recordCleanSample(
                    landing: observedWorkbench?.rawValue,
                    loading: loading,
                    awaiting: awaiting,
                    at: now
                ) {
                    settledWorkbench = OpenLanding(rawValue: settledRaw)
                }
            }
            if settledWorkbench == nil && issueCount == expectedIssueCount
                && stability.hasBudget(at: ProcessInfo.processInfo.systemUptime)
            {
                Thread.sleep(forTimeInterval: 0.4)
            }
        }
        guard issueCount == expectedIssueCount,
              let settledWorkbench,
              (!consent.shown || consent.tapped) else {
            return nil
        }
        return settledWorkbench
    }

    private func classifyRehearsalScreen(in app: XCUIApplication) -> GateScreen {
        // RealInstanceGateUITests.classifyGateScreen only recognises Main Bot placeholders
        // ("Message " / " is on it"). Recognise every real Workbench composer placeholder first
        // (keeping the same workbench-first classification order) before falling back.
        let web = app.webViews.firstMatch
        if web.exists, workbenchComposer(in: web) != nil {
            return .workbench
        }
        return classifyGateScreen(in: app)
    }

    private func shows(_ id: String, in app: XCUIApplication) -> Bool {
        app.descendants(matching: .any)[id].firstMatch.exists
    }

    private func isWebLoginPage(in web: XCUIElement) -> Bool {
        // avibe.bot web login markers (also used by FirstOpenRoundUITests); never on bundled pages.
        web.descendants(matching: .any).matching(
            NSPredicate(format: "label CONTAINS[c] %@", "Back to avibe.bot")
        ).firstMatch.exists
            || web.buttons["Sign up with email + password"].firstMatch.exists
    }

    private func isBundledWelcomeScreen(in web: XCUIElement) -> Bool {
        // Bundled `WelcomeHero` / `SignInWelcome` (rendered only when signed out).
        let welcomeText = NSPredicate(
            format: "label CONTAINS %@ OR label BEGINSWITH %@",
            "I’m Vibey", "Your AI partner"
        )
        return web.staticTexts.matching(welcomeText).firstMatch.exists
            && web.buttons["Continue with email"].firstMatch.exists
    }

    private func hasWebOpenError(in web: XCUIElement) -> Bool {
        // Matches `RealInstanceGateUITests.classifyGateScreen`'s `.error` web marker.
        web.staticTexts.matching(
            NSPredicate(format: "label CONTAINS %@", "Couldn’t open")
        ).firstMatch.exists
    }

    private func hasOtherSignInControls(in web: XCUIElement) -> Bool {
        web.buttons["Continue with email"].firstMatch.exists
            || web.buttons["Sign in with password"].firstMatch.exists
            || web.secureTextFields.firstMatch.exists
    }

    private func hasOAuthConsentMarker(in web: XCUIElement) -> Bool {
        // Matches `RealInstanceGateUITests.consentShown(in:)` via `GateEvidence.consentMarker`.
        web.staticTexts.matching(
            NSPredicate(format: "label CONTAINS[c] %@", GateEvidence.consentMarker)
        ).firstMatch.exists
    }

    private func hasReadableWebContent(in web: XCUIElement) -> Bool {
        // Positive existence-only evidence that the WebView exposes loaded AX content
        // (never reads raw labels or text).
        web.staticTexts.firstMatch.exists
            || web.buttons.firstMatch.exists
            || web.links.firstMatch.exists
            || web.textFields.firstMatch.exists
            || web.textViews.firstMatch.exists
    }

    private func classifyFailedOpenLanding(
        in app: XCUIApplication,
        web: XCUIElement,
        allowWorkbench: Bool = false
    ) -> OpenLanding {
        if shows("listener-recovery-failure", in: app) || shows("runtime-open-timeout-notice", in: app) {
            return .other
        }
        guard web.exists else { return .unread }
        if hasWebOpenError(in: web) { return .other }
        if hasOAuthConsentMarker(in: web) { return .consentPage }
        // Do not infer `sign_in_page` from `runtime-open-awaiting-user` alone: `AppModel` enters
        // `.awaitingUser` for any `.authentication` finish (including OIDC consent). Use actual
        // login/consent markers and positive page checks.
        if isWebLoginPage(in: web) { return .signInPage }
        if isOnInstancesOrEmptyScreen(in: web) || isBundledWelcomeScreen(in: web) { return .welcomeOrList }
        if hasOtherSignInControls(in: web) { return .signInPage }
        if allowWorkbench {
            if memberTabBarCenterNewButton(in: web) != nil { return .workbenchMember }
            if workbenchComposer(in: web) != nil { return .workbench }
        }
        return hasReadableWebContent(in: web) ? .other : .unread
    }

    /// Existence-only diagnostic fingerprint read in its own non-strict `XCTExpectFailure` scope.
    /// Bounded by a monotonic deadline checked before and after every synchronous AX query (noting
    /// an in-flight synchronous AX call cannot be preempted, only preventing any subsequent call).
    /// Any deadline expiry or AX issue returns `nil` so the whole group is omitted rather than
    /// misreporting `false`/`none`, emitting a partial snapshot, or corrupting `landing`/`account`.
    private func readLandingFingerprint(
        in app: XCUIApplication,
        web: XCUIElement,
        deadline: TimeInterval,
        issueFlag: IssueFlag
    ) -> LandingFingerprint? {
        func active() -> Bool {
            !issueFlag.raised && ProcessInfo.processInfo.systemUptime < deadline
        }

        guard active() else { return nil }
        let keyboardUp = app.keyboards.firstMatch.exists
        guard active() else { return nil }
        let listenerFailure = shows("listener-recovery-failure", in: app)
        guard active() else { return nil }
        let openTimeout = shows("runtime-open-timeout-notice", in: app)
        guard active() else { return nil }

        let webExists = web.exists
        guard active() else { return nil }
        guard webExists else {
            return LandingFingerprint(
                barKinds: [],
                navKinds: [],
                composerExists: false,
                keyboardUp: keyboardUp,
                listenerFailure: listenerFailure,
                openTimeout: openTimeout,
                webError: false
            )
        }

        let barCount = web.buttons.count
        guard active() else { return nil }
        var barKinds: [RehearsalBarKind] = []
        if barCount > 0 {
            for (token, predicate) in RehearsalInstancePredicates.barControls {
                guard active() else { return nil }
                if let kind = RehearsalBarKind(rawValue: token),
                   web.buttons.matching(predicate).firstMatch.exists {
                    barKinds.append(kind)
                }
                guard active() else { return nil }
            }
        }

        var navKinds: [NavKind] = []
        for (token, predicate) in RehearsalInstancePredicates.navControls {
            guard active() else { return nil }
            var exists = web.links.matching(predicate).firstMatch.exists
            guard active() else { return nil }
            if !exists {
                exists = web.buttons.matching(predicate).firstMatch.exists
                guard active() else { return nil }
            }
            if exists, let kind = NavKind(rawValue: token) {
                navKinds.append(kind)
            }
        }

        guard active() else { return nil }
        let composerExists = workbenchComposer(in: web, shouldContinue: active) != nil
        guard active() else { return nil }
        let webError = hasWebOpenError(in: web)
        guard active() else { return nil }

        return LandingFingerprint(
            barKinds: Array(barKinds.prefix(15)),
            navKinds: navKinds,
            composerExists: composerExists,
            keyboardUp: keyboardUp,
            listenerFailure: listenerFailure,
            openTimeout: openTimeout,
            webError: webError
        )
    }

    private func hasAuthorizedInstanceList(in web: XCUIElement) -> Bool {
        guard !isBundledWelcomeScreen(in: web),
              !text("Bring your work along.", in: web).exists,
              !text("Couldn’t load instances", in: web).exists else { return false }
        if instanceRow(in: web) != nil { return true }
        let currentButton = web.buttons.matching(NSPredicate(
            format: "label ENDSWITH %@ OR (label BEGINSWITH %@ AND label ENDSWITH %@)",
            ", current instance. Return to it", "Open ", " again"
        )).firstMatch
        return text("You’re in", in: web).exists && currentButton.exists
    }

    private func hasSignedInAccountSurface(in web: XCUIElement) -> Bool {
        // Presence checks only: never read account email or tap Sign out / Delete account.
        text("Signed in as", in: web).exists
            && web.buttons["Sign out on this device"].firstMatch.exists
            && web.buttons["Account and data"].firstMatch.exists
    }

    /// Captures one runner-private PNG screenshot strictly after verifying
    /// `app.secureTextFields.count == 0` at the capture instant, using `XCUIScreen.main.screenshot()`
    /// without adding any `XCTAttachment` or public record output. Uses `.screenshotSideEffect` with
    /// only the established transient AX whitelist so non-whitelisted strict issues remain delivered
    /// to XCTest unabsorbed (and emit the constant private `[rehearsal-screenshot-issue] strict=true`
    /// marker once via `onStrictIssue`) while never mutating `issueCount`, `runFirstIssue`, or step
    /// verdicts.
    private func captureGuardedScreenshot(
        in app: XCUIApplication,
        onStrictIssue: () -> Void
    ) -> RehearsalFailureScreenshots.ShotResult {
        let secureCheckSample = runScreenshotSideEffectRead(onStrictIssue: onStrictIssue) { tracker -> Int? in
            guard tracker.shouldContinue else { return nil }
            let count = app.secureTextFields.count
            guard tracker.shouldContinue else { return nil }
            return count
        }
        let secureCheck: RehearsalFailureScreenshots.SecureFieldCheck = secureCheckSample.map { .count($0) } ?? .unreadable
        return RehearsalFailureScreenshots.evaluateShot(secureFieldCheck: secureCheck) {
            runScreenshotSideEffectRead(onStrictIssue: onStrictIssue) { tracker -> Data? in
                guard tracker.shouldContinue else { return nil }
                let data = XCUIScreen.main.screenshot().pngRepresentation
                guard tracker.shouldContinue else { return nil }
                return data
            }
        }
    }

    private func runScreenshotSideEffectRead<T>(
        onStrictIssue: () -> Void,
        _ body: (MainSampleTracker) -> T?
    ) -> T? {
        let tracker = MainSampleTracker()
        let options = XCTExpectedFailure.Options()
        options.isStrict = false
        options.issueMatcher = { issue in
            if Self.isToleratedOpenInstanceAXIssue(issue) {
                tracker.markTolerated()
                return true
            }
            tracker.markStrictFromMatcher(self.summarizeStrictIssue(issue))
            return false
        }
        let continuing = continueAfterFailure
        continueAfterFailure = true
        defer { continueAfterFailure = continuing }
        let result = XCTExpectFailure(
            "rehearsal failure screenshot read tolerates only whitelisted transient AX snapshot issues",
            options: options
        ) {
            let previousScope = activeObservationScope
            activeObservationScope = .screenshotSideEffect(tracker)
            defer { activeObservationScope = previousScope }
            return body(tracker)
        }
        if tracker.strictIssueSeen {
            onStrictIssue()
            return nil
        }
        if tracker.toleratedIssueSeen {
            return nil
        }
        return result
    }

    private enum AccountDiagTarget {
        case switchInstance
        case avatar
        case element(XCUIElement)
    }

    /// Runs bounded, post-failure-only isolated AX reads for a failed `account_and_data` step.
    /// Every probe runs in its own `runDiagnosticObservation` under the existing 5s monotonic
    /// budget after the step outcome is already locked, attributing each `unknown` field strictly
    /// to `budget_exhausted`, `late_issue` (relative to `snapshotEntryIssues`), `query_error`
    /// (priority over timeout on the same probe; also empty/non-finite geometry), or
    /// `not_attempted`. Does not add AX calls, alter global `runDiagnosticObservation`, or erase
    /// already-confirmed reads when a later outer strict issue arrives.
    private func observeFailedAccountAndData(
        stage: RehearsalAccountFailureStage,
        targetKind: AccountDiagTarget,
        avatar: XCUIElement,
        accountContext: XCUIElement,
        in app: XCUIApplication
    ) -> RehearsalAccountAndDataDiagnostic {
        let snapshotEntryIssues = issueCount
        let deadline = ProcessInfo.processInfo.systemUptime + 5

        func probeValue<T>(
            reason: String,
            _ read: (IssueFlag, () -> Bool) -> T?
        ) -> (value: T?, reason: RehearsalAccountFieldReason) {
            let startNow = ProcessInfo.processInfo.systemUptime
            if let skipReason = RehearsalAccountAndDataDiagnostic.classifyPreProbeSkip(
                outerIssueCount: issueCount,
                snapshotEntryIssues: snapshotEntryIssues,
                now: startNow,
                deadline: deadline
            ) {
                return (nil, skipReason)
            }
            var sawBudgetExpiry = false
            let obs = runDiagnosticObservation(reason: reason, fallback: Optional<T>.none) { flag in
                func canContinue() -> Bool {
                    if flag.raised { return false }
                    if issueCount != snapshotEntryIssues { return false }
                    if ProcessInfo.processInfo.systemUptime >= deadline {
                        sawBudgetExpiry = true
                        return false
                    }
                    return true
                }
                guard canContinue() else { return nil }
                let value = read(flag, canContinue)
                guard canContinue() else { return nil }
                return value
            }
            let endNow = ProcessInfo.processInfo.systemUptime
            let timedOut = sawBudgetExpiry || endNow >= deadline
            let outcomeReason = RehearsalAccountAndDataDiagnostic.classifyPostProbeOutcome(
                hadDiagnosticIssue: obs.hadIssue,
                outerIssueCount: issueCount,
                snapshotEntryIssues: snapshotEntryIssues,
                timedOut: timedOut
            )
            if outcomeReason != .known {
                return (nil, outcomeReason)
            }
            guard let confirmed = obs.value else {
                return (nil, .queryError)
            }
            return (confirmed, .known)
        }

        func guardedTriState(
            reason: String,
            _ read: (IssueFlag, () -> Bool) -> Bool?
        ) -> (value: RehearsalTriState, reason: RehearsalAccountFieldReason) {
            let probe = probeValue(reason: reason, read)
            guard let boolVal = probe.value else {
                return (.unknown, probe.reason)
            }
            return (boolVal ? .true : .false, .known)
        }

        func isValidRect(_ rect: CGRect) -> Bool {
            Double(rect.origin.x).isFinite && Double(rect.origin.y).isFinite
                && Double(rect.size.width).isFinite && Double(rect.size.height).isFinite
                && rect.size.width > 0 && rect.size.height > 0
        }

        let switchInstanceExistsProbe = guardedTriState(
            reason: "account_and_data failure switch_instance exists probe"
        ) { _, _ in accountContext.exists }
        let switchInstanceHittableProbe = guardedTriState(
            reason: "account_and_data failure switch_instance hittable probe"
        ) { _, _ in accountContext.isHittable }
        let avatarExistsProbe = guardedTriState(
            reason: "account_and_data failure avatar exists probe"
        ) { _, _ in avatar.exists }
        let avatarHittableProbe = guardedTriState(
            reason: "account_and_data failure avatar hittable probe"
        ) { _, _ in avatar.isHittable }

        // Independent bundled Account sheet surface evidence (never equates to `"Account and data"`
        // button existence or `"Privacy policy"` existence). Checks deadline/flag/issue between
        // every AX call so an expired compound read is never treated as confirmed.
        let accountSheetOpenProbe = guardedTriState(
            reason: "account_and_data failure account sheet open probe"
        ) { _, canContinue in
            let signedInText = text("Signed in as", in: app).exists
            guard canContinue() else { return nil }
            if signedInText {
                let signOutBtn = app.buttons["Sign out on this device"].firstMatch.exists
                guard canContinue() else { return nil }
                if signOutBtn { return true }
            }
            let multipleWebViews = app.webViews.count > 1
            guard canContinue() else { return nil }
            if !multipleWebViews { return false }
            let accountDataTitle = app.staticTexts["Account and data"].firstMatch.exists
            guard canContinue() else { return nil }
            if !accountDataTitle { return false }
            let accountBackBtn = app.buttons["Account"].firstMatch.exists
            guard canContinue() else { return nil }
            return accountBackBtn
        }

        let targetElement: XCUIElement
        let entryExistsProbe: (value: RehearsalTriState, reason: RehearsalAccountFieldReason)
        let entryHittableProbe: (value: RehearsalTriState, reason: RehearsalAccountFieldReason)
        switch targetKind {
        case .switchInstance:
            targetElement = accountContext
            entryExistsProbe = switchInstanceExistsProbe
            entryHittableProbe = switchInstanceHittableProbe
        case .avatar:
            targetElement = avatar
            entryExistsProbe = avatarExistsProbe
            entryHittableProbe = avatarHittableProbe
        case .element(let element):
            targetElement = element
            entryExistsProbe = guardedTriState(
                reason: "account_and_data failure target exists probe"
            ) { _, _ in element.exists }
            entryHittableProbe = guardedTriState(
                reason: "account_and_data failure target hittable probe"
            ) { _, _ in element.isHittable }
        }
        let entryEnabledProbe = guardedTriState(
            reason: "account_and_data failure target enabled probe"
        ) { _, _ in targetElement.isEnabled }

        let rawElementFrameProbe = probeValue(
            reason: "account_and_data failure target frame probe"
        ) { _, _ -> CGRect? in
            targetElement.frame
        }
        let elementFrame: CGRect?
        let elementFrameReason: RehearsalAccountFieldReason
        if let rect = rawElementFrameProbe.value {
            if isValidRect(rect) {
                elementFrame = rect
                elementFrameReason = .known
            } else {
                elementFrame = nil
                elementFrameReason = .queryError
            }
        } else {
            elementFrame = nil
            elementFrameReason = rawElementFrameProbe.reason
        }

        let winProbe = probeValue(
            reason: "account_and_data failure window enumeration probe"
        ) { _, canContinue -> (count: Int, validCount: Int, firstValid: CGRect?)? in
            let windows = app.windows.allElementsBoundByIndex
            guard canContinue() else { return nil }
            var validCount = 0
            var firstValid: CGRect?
            for win in windows.prefix(9) {
                guard canContinue() else { return nil }
                let rect = win.frame
                guard canContinue() else { return nil }
                if isValidRect(rect) {
                    validCount += 1
                    if firstValid == nil {
                        firstValid = rect
                    }
                }
            }
            return (windows.count, validCount, firstValid)
        }
        let windowCount: Int? = winProbe.value?.count
        let windowValidCount: Int? = winProbe.value?.validCount
        let windowCountReason: RehearsalAccountFieldReason = winProbe.reason

        var referenceFrame: CGRect? = winProbe.value?.firstValid
        var referenceFrameReason: RehearsalAccountFieldReason = referenceFrame != nil ? .known : winProbe.reason
        if referenceFrame == nil {
            let appFrameProbe = probeValue(
                reason: "account_and_data failure app frame fallback probe"
            ) { _, _ -> CGRect? in
                app.frame
            }
            if let rect = appFrameProbe.value {
                if isValidRect(rect) {
                    referenceFrame = rect
                    referenceFrameReason = .known
                } else {
                    referenceFrameReason = .queryError
                }
            } else {
                referenceFrameReason = appFrameProbe.reason
            }
        }

        let entryInWindow: RehearsalTriState
        if let el = elementFrame, let ref = referenceFrame {
            entryInWindow = RehearsalAccountAndDataDiagnostic.frameIntersectsWindow(
                elementMinX: Double(el.origin.x),
                elementMinY: Double(el.origin.y),
                elementWidth: Double(el.size.width),
                elementHeight: Double(el.size.height),
                windowMinX: Double(ref.origin.x),
                windowMinY: Double(ref.origin.y),
                windowWidth: Double(ref.size.width),
                windowHeight: Double(ref.size.height)
            )
        } else {
            entryInWindow = .unknown
        }
        let entryInWindowReason = RehearsalAccountAndDataDiagnostic.deriveEntryInWindowReason(
            value: entryInWindow,
            elementFrameReason: elementFrameReason,
            referenceFrameReason: referenceFrameReason
        )

        let orientation: RehearsalScreenOrientation = referenceFrame.map {
            RehearsalScreenOrientation.fromFrame(width: Double($0.size.width), height: Double($0.size.height))
        } ?? .unknown
        let orientationReason = RehearsalAccountAndDataDiagnostic.deriveOrientationReason(
            value: orientation,
            referenceFrameValid: referenceFrame != nil,
            referenceFrameReason: referenceFrameReason
        )

        let sheetPresentProbe = guardedTriState(
            reason: "account_and_data failure sheet presence probe"
        ) { _, canContinue in
            let nativeSheet = app.sheets.firstMatch.exists
            guard canContinue() else { return nil }
            if nativeSheet { return true }
            let multiWeb = app.webViews.count > 1
            guard canContinue() else { return nil }
            return multiWeb
        }
        let keyboardUpProbe = guardedTriState(
            reason: "account_and_data failure keyboard presence probe"
        ) { _, _ in app.keyboards.firstMatch.exists }

        let firstUnmet = RehearsalAccountAndDataDiagnostic.resolveFirstUnmet(
            stage: stage,
            accountSheetOpen: accountSheetOpenProbe.value
        )
        let firstUnmetReason = RehearsalAccountAndDataDiagnostic.resolveFirstUnmetReason(
            stage: stage,
            accountSheetOpen: accountSheetOpenProbe.value,
            accountSheetOpenReason: accountSheetOpenProbe.reason,
            sawLateOuterIssue: issueCount != snapshotEntryIssues
        )

        return RehearsalAccountAndDataDiagnostic(
            switchInstanceExists: switchInstanceExistsProbe.value,
            switchInstanceHittable: switchInstanceHittableProbe.value,
            avatarExists: avatarExistsProbe.value,
            avatarHittable: avatarHittableProbe.value,
            accountSheetOpen: accountSheetOpenProbe.value,
            entryExists: entryExistsProbe.value,
            entryHittable: entryHittableProbe.value,
            entryEnabled: entryEnabledProbe.value,
            entryInWindow: entryInWindow,
            windowCount: windowCount,
            windowValidCount: windowValidCount,
            sheetPresent: sheetPresentProbe.value,
            keyboardUp: keyboardUpProbe.value,
            orientation: orientation,
            firstUnmet: firstUnmet,
            unknownReasons: RehearsalAccountUnknownReasons(
                switchInstanceExists: switchInstanceExistsProbe.reason,
                switchInstanceHittable: switchInstanceHittableProbe.reason,
                avatarExists: avatarExistsProbe.reason,
                avatarHittable: avatarHittableProbe.reason,
                accountSheetOpen: accountSheetOpenProbe.reason,
                entryExists: entryExistsProbe.reason,
                entryHittable: entryHittableProbe.reason,
                entryEnabled: entryEnabledProbe.reason,
                entryInWindow: entryInWindowReason,
                windowCount: windowCountReason,
                windowValidCount: windowCountReason,
                sheetPresent: sheetPresentProbe.reason,
                keyboardUp: keyboardUpProbe.reason,
                orientation: orientationReason,
                firstUnmet: firstUnmetReason
            ),
            actionTimeStrictIssue: stage == .strictIssue
        )
    }

    /// Measures the App's own portrait AX frame (`app.frame` first, then bounded fallback across
    /// `app.windows`, never outer iPad bounds, `UIScreen`, or `XCUIDevice`) right after launch
    /// returns and the app reaches foreground, before any login interaction or keyboard
    /// presentation. Emits at most one `[rehearsal-window] screen_w=<1..4096> screen_h=<1..4096>`
    /// line to private XCTest stdout and omits the line whenever no valid portrait frame is
    /// observed. Uses the exact whitelisted transient AX snapshot/timeout matcher (never a
    /// catch-all) so non-whitelisted issues immediately stop and remain strict failures.
    private func recordLaunchPortraitWindow(in app: XCUIApplication, baseline: Int) {
        guard issueCount == baseline else { return }
        let deadline = ProcessInfo.processInfo.systemUptime + 5
        while ProcessInfo.processInfo.systemUptime < deadline, issueCount == baseline {
            var loadedWindows: [XCUIElement] = []
            let selection = RehearsalPortraitWindow.selectLaunchWindow(
                readAppFrame: {
                    let sample = runWhitelistedLaunchWindowSample { tracker -> CGSize? in
                        guard tracker.shouldContinue else { return nil }
                        let size = app.frame.size
                        guard tracker.shouldContinue else { return nil }
                        return size
                    }
                    if sample.hadStrictIssue || issueCount != baseline {
                        return .strictIssue
                    }
                    guard let size = sample.value else {
                        return .transientAXIssue
                    }
                    return .frame(width: Double(size.width), height: Double(size.height))
                },
                loadWindows: {
                    let sample = runWhitelistedLaunchWindowSample { tracker -> [XCUIElement]? in
                        guard tracker.shouldContinue else { return nil }
                        let all = app.windows.allElementsBoundByIndex
                        guard tracker.shouldContinue else { return nil }
                        return all
                    }
                    if sample.hadStrictIssue || issueCount != baseline {
                        return .strictIssue
                    }
                    guard let all = sample.value else {
                        return .transientAXIssue
                    }
                    loadedWindows = all
                    return .loaded(all.count)
                },
                readWindowAt: { idx in
                    guard loadedWindows.indices.contains(idx) else { return .missing }
                    let win = loadedWindows[idx]
                    let sample = runWhitelistedLaunchWindowSample { tracker -> CGSize?? in
                        guard tracker.shouldContinue else { return nil }
                        guard win.exists else { return .some(nil) }
                        guard tracker.shouldContinue else { return nil }
                        let size = win.frame.size
                        guard tracker.shouldContinue else { return nil }
                        return .some(size)
                    }
                    if sample.hadStrictIssue || issueCount != baseline {
                        return .strictIssue
                    }
                    guard let maybeSize = sample.value else {
                        return .transientAXIssue
                    }
                    guard let size = maybeSize else {
                        return .missing
                    }
                    return .frame(width: Double(size.width), height: Double(size.height))
                },
                hasTime: {
                    ProcessInfo.processInfo.systemUptime < deadline && issueCount == baseline
                }
            )
            switch selection {
            case .stoppedByStrictIssue:
                return
            case .measured(let measured):
                if issueCount == baseline, ProcessInfo.processInfo.systemUptime < deadline {
                    print(measured.logLine)
                }
                return
            case .notReady:
                guard issueCount == baseline else { return }
                let remaining = deadline - ProcessInfo.processInfo.systemUptime
                guard remaining > 0 else { return }
                RunLoop.current.run(until: Date().addingTimeInterval(min(0.25, remaining)))
            }
        }
    }

    /// Runs a single launch-window read under a narrow non-strict `XCTExpectFailure` scope that
    /// tolerates ONLY the whitelisted transient AX snapshot / UI-query timeout `.system` issues
    /// (`Self.isToleratedOpenInstanceAXIssue`), without touching `open_instance`'s `ax_issues` or
    /// callsite tracking. Any non-whitelisted issue returns `false` from `issueMatcher` and records
    /// into hard `issueCount` once regardless of `record(_:)` vs `issueMatcher` routing order.
    private func runWhitelistedLaunchWindowSample<T>(
        _ body: (MainSampleTracker) -> T?
    ) -> (value: T?, hadStrictIssue: Bool) {
        let tracker = MainSampleTracker()
        let options = XCTExpectedFailure.Options()
        options.isStrict = false
        options.issueMatcher = { issue in
            if Self.isToleratedOpenInstanceAXIssue(issue) {
                tracker.markTolerated()
                return true
            }
            tracker.markStrictFromMatcher(self.summarizeStrictIssue(issue))
            return false
        }
        let continuing = continueAfterFailure
        continueAfterFailure = true
        defer { continueAfterFailure = continuing }
        let result = XCTExpectFailure(
            "rehearsal launch portrait window sample tolerates only whitelisted transient AX snapshot issues",
            options: options
        ) {
            let previousScope = activeObservationScope
            activeObservationScope = .mainPageSample(tracker)
            defer { activeObservationScope = previousScope }
            return body(tracker)
        }
        let missedSummary = tracker.missedStrictIssueSummary()
        if missedSummary.missedCount > 0 {
            if let first = missedSummary.first {
                recordStrictIssue(first, count: missedSummary.missedCount)
            } else {
                issueCount += missedSummary.missedCount
            }
        }
        let hadStrictIssue = tracker.strictIssueSeen
        if hadStrictIssue || tracker.toleratedIssueSeen {
            return (nil, hadStrictIssue)
        }
        return (result, false)
    }

    /// Runs a single pure page-sampling pass in `open_instance`'s main wait loop under a narrow
    /// synchronous non-strict `XCTExpectFailure` scope that tolerates ONLY whitelisted transient
    /// XCUITest AX snapshot / UI-query timeout `.system` issues. Non-whitelisted issues return
    /// `false` from `issueMatcher`, record into hard `issueCount` once regardless of `record(_:)`
    /// vs `issueMatcher` routing order, and immediately short-circuit the pass. Tolerated bad
    /// samples increment `axIssues` at most once per round (saturated at 99).
    private func runOpenInstancePageSample<T>(
        axIssues: inout Int,
        _ body: (MainSampleTracker) -> T?
    ) -> (value: T?, discardedByAXIssue: Bool, hadStrictIssue: Bool) {
        let tracker = MainSampleTracker()
        let options = XCTExpectedFailure.Options()
        options.isStrict = false
        options.issueMatcher = { issue in
            if Self.isToleratedOpenInstanceAXIssue(issue) {
                tracker.markTolerated()
                return true
            }
            tracker.markStrictFromMatcher(self.summarizeStrictIssue(issue))
            return false
        }
        let continuing = continueAfterFailure
        continueAfterFailure = true
        defer { continueAfterFailure = continuing }
        let result = withOpenIssueCallsite(.wrapper) {
            XCTExpectFailure(
                "open_instance main wait page sample tolerates only whitelisted transient AX snapshot issues",
                options: options
            ) {
                let previousScope = activeObservationScope
                activeObservationScope = .mainPageSample(tracker)
                defer { activeObservationScope = previousScope }
                return body(tracker)
            }
        }
        let missedSummary = tracker.missedStrictIssueSummary()
        if missedSummary.missedCount > 0 {
            if let first = missedSummary.first {
                recordStrictIssue(first, count: missedSummary.missedCount)
            } else {
                issueCount += missedSummary.missedCount
            }
        }
        let hadStrictIssue = tracker.strictIssueSeen
        let tolerated = tracker.toleratedIssueSeen
        if tolerated && !hadStrictIssue {
            axIssues = RehearsalInstancePredicates.saturatingAddAXIssues(axIssues, delta: 1)
        }
        if hadStrictIssue || tolerated {
            return (nil, tolerated && !hadStrictIssue, hadStrictIssue)
        }
        return (result, false, false)
    }

    /// Runs a failure-only read-only AX observation in a narrow non-strict `XCTExpectFailure`
    /// scope so diagnostic query issues never overwrite an already established failure.
    /// Diagnostic re-reads and failure fingerprints do not contribute to `ax_issues`.
    private func runDiagnosticObservation<T>(
        reason: String = "rehearsal post-failure read-only observation is diagnostic only",
        fallback: T,
        _ body: (IssueFlag) -> T
    ) -> (value: T, hadIssue: Bool) {
        let flag = IssueFlag()
        let options = XCTExpectedFailure.Options()
        options.isStrict = false
        options.issueMatcher = { _ in
            flag.raised = true
            return true
        }
        let continuing = continueAfterFailure
        continueAfterFailure = true
        defer { continueAfterFailure = continuing }
        let result = XCTExpectFailure(reason, options: options) {
            let previousScope = activeObservationScope
            activeObservationScope = .diagnostic(flag)
            defer { activeObservationScope = previousScope }
            return body(flag)
        }
        return (flag.raised ? fallback : result, flag.raised)
    }

    /// Runs at most one isolated read-only observation of whether the app left the bundled
    /// instance list after `row.tap()` returned. Runs before any post-failure Cancel/Account
    /// navigation, never taps/waits/switches consent, and never infers navigation from Inbox or
    /// Workbench tab-bar links. Any diagnostic AX issue, deadline expiry, or missing positive
    /// evidence returns `.unknown`.
    private func observePostTapNavOnce(
        in app: XCUIApplication,
        web: XCUIElement
    ) -> RehearsalPostTapNav {
        let deadline = ProcessInfo.processInfo.systemUptime + 3
        let read = runDiagnosticObservation(fallback: RehearsalPostTapNav.unknown) { flag in
            func active() -> Bool {
                !flag.raised && ProcessInfo.processInfo.systemUptime < deadline
            }
            let nativeLeftListIds = [
                "listener-recovery-failure",
                "runtime-open-timeout-notice",
                "runtime-open-awaiting-user",
                "runtime-open-progress",
                "listener-recovery-progress",
                "held-retry-progress",
                "runtime-skeleton",
            ]
            return RehearsalInstancePredicates.classifyPostTapNav(
                shouldContinue: active,
                hasNativeOpenOrRecoveryMarker: {
                    for id in nativeLeftListIds {
                        guard active() else { return false }
                        if shows(id, in: app) { return true }
                    }
                    return false
                },
                webExists: { web.exists },
                hasWebLeftListMarker: {
                    if hasWebOpenError(in: web) { return true }
                    guard active() else { return false }
                    if hasOAuthConsentMarker(in: web) { return true }
                    guard active() else { return false }
                    if isWebLoginPage(in: web) { return true }
                    guard active() else { return false }
                    return workbenchComposer(in: web, shouldContinue: active) != nil
                },
                isWelcomeScreen: { isBundledWelcomeScreen(in: web) },
                isInstanceListScreen: {
                    if isOnInstancesOrEmptyScreen(in: web) { return true }
                    guard active() else { return false }
                    return instanceRow(in: web) != nil
                }
            )
        }
        return read.hadIssue ? .unknown : read.value
    }

    private func observePostFailureOnce(
        in app: XCUIApplication,
        web: XCUIElement,
        allowWorkbench: Bool,
        deadline: TimeInterval,
        fingerprintBudgetRemaining: inout TimeInterval,
        deferCancelWhileUnread: Bool,
        state: inout PostIssueReadState,
        lockedLanding: OpenLanding? = nil,
        lockedFingerprint: LandingFingerprint? = nil
    ) -> (landing: OpenLanding, signedIn: AccountSignedIn?, observation: ObservationStatus, fingerprint: LandingFingerprint?) {
        let landing: OpenLanding
        let landingHadIssue: Bool
        let fingerprint: LandingFingerprint?
        if let lockedLanding {
            landing = lockedLanding
            landingHadIssue = false
            fingerprint = lockedFingerprint
        } else {
            let landingRead = runDiagnosticObservation(fallback: OpenLanding.unread) { _ in
                classifyFailedOpenLanding(in: app, web: web, allowWorkbench: allowWorkbench)
            }
            landing = landingRead.value
            landingHadIssue = landingRead.hadIssue
            // Freeze the failure fingerprint on the original landing before any Account navigation,
            // bounded by the short per-read cap, cumulative cross-round cap, and Account reserve.
            let fpStart = ProcessInfo.processInfo.systemUptime
            let sharedCap = landing.isWorkbench ? deadline : (deadline - Self.fingerprintAccountReserve)
            let fpDeadline = min(fpStart + min(Self.fingerprintReadCap, fingerprintBudgetRemaining), sharedCap)
            if !landingHadIssue, fpDeadline > fpStart {
                let fpRead = runDiagnosticObservation(fallback: Optional<LandingFingerprint>.none) { flag in
                    readLandingFingerprint(in: app, web: web, deadline: fpDeadline, issueFlag: flag)
                }
                let elapsed = max(0, ProcessInfo.processInfo.systemUptime - fpStart)
                fingerprintBudgetRemaining = max(0, fingerprintBudgetRemaining - elapsed)
                fingerprint = fpRead.hadIssue ? nil : fpRead.value
            } else {
                fingerprint = nil
            }
        }

        if landing.isWorkbench {
            return (landing, nil, .valid, fingerprint)
        }

        guard ProcessInfo.processInfo.systemUptime < deadline else {
            return (landing, .unknown, landingHadIssue ? .axIssue : .valid, fingerprint)
        }

        let allowNavigation = !deferCancelWhileUnread || landing != .unread
        let accountRead = runDiagnosticObservation(fallback: AccountSignedIn.unknown) { flag in
            observeAccountSignedIn(
                in: app,
                web: web,
                deadline: deadline,
                allowNavigation: allowNavigation,
                state: &state,
                issueFlag: flag
            )
        }
        let observation: ObservationStatus = (landingHadIssue || accountRead.hadIssue) ? .axIssue : .valid
        return (landing, accountRead.value, observation, fingerprint)
    }

    private func observeLandingProbePostIssue(
        in app: XCUIApplication,
        web: XCUIElement,
        consent: inout OAuthConsentTrace
    ) -> (reads: Int, landing: OpenLanding, signedIn: AccountSignedIn?, observation: ObservationStatus, fingerprint: LandingFingerprint?) {
        let maxRounds = 3
        let pollInterval: TimeInterval = 2
        let deadline = ProcessInfo.processInfo.systemUptime + 12
        var state = PostIssueReadState()
        var fingerprintBudgetRemaining = Self.fingerprintTotalCap
        var lockedLanding: OpenLanding?
        var lockedFingerprint: LandingFingerprint?
        var reads = 0
        var lastResult: (landing: OpenLanding, signedIn: AccountSignedIn?, observation: ObservationStatus, fingerprint: LandingFingerprint?) =
            (.unread, .unknown, .axIssue, nil)

        for round in 1...maxRounds {
            reads = round
            let hasAnotherRound = round < maxRounds
                && (ProcessInfo.processInfo.systemUptime + pollInterval < deadline)
            let result = observePostFailureOnce(
                in: app,
                web: web,
                allowWorkbench: true,
                deadline: deadline,
                fingerprintBudgetRemaining: &fingerprintBudgetRemaining,
                deferCancelWhileUnread: hasAnotherRound,
                state: &state,
                lockedLanding: lockedLanding,
                lockedFingerprint: lockedFingerprint
            )
            if result.landing == .consentPage { consent.shown = true }
            if state.navigatedByObservation, lockedLanding == nil {
                lockedLanding = result.landing
                lockedFingerprint = result.fingerprint
            }
            lastResult = result

            let landingSettled = result.landing.isWorkbench
                || (result.landing != .other && result.landing != .unread)
                || state.navigatedByObservation
            let accountSettled = result.landing.isWorkbench
                || (result.signedIn != nil && result.signedIn != .unknown)
            if result.observation == .valid && landingSettled && accountSettled {
                break
            }
            guard round < maxRounds,
                  ProcessInfo.processInfo.systemUptime + pollInterval < deadline else {
                break
            }
            Thread.sleep(forTimeInterval: pollInterval)
        }
        return (reads, lastResult.landing, lastResult.signedIn, lastResult.observation, lastResult.fingerprint)
    }

    /// Scoped lookup for the native `RuntimeOpenAwaitingUserBanner` Cancel button.
    /// SwiftUI `.accessibilityIdentifier("runtime-open-awaiting-user")` on the banner `HStack`
    /// propagates to leaf controls (giving the Cancel button that identifier directly), or may
    /// expose a container with a nested Cancel button. Check exact identifier+label first, then
    /// exact scoped descendant; fail closed on ambiguity and never fall back to global Cancel.
    private func awaitingUserCancelButton(in app: XCUIApplication) -> XCUIElement? {
        let direct = app.buttons.matching(NSPredicate(
            format: "identifier == %@ AND label == %@",
            "runtime-open-awaiting-user", "Cancel"
        ))
        let directCount = direct.count
        if directCount > 1 { return nil }
        if directCount == 1 {
            let button = direct.firstMatch
            return hittable(button) ? button : nil
        }

        let banners = app.descendants(matching: .any).matching(
            NSPredicate(format: "identifier == %@", "runtime-open-awaiting-user")
        )
        guard banners.count == 1 else { return nil }
        let nested = banners.firstMatch.buttons.matching(NSPredicate(format: "label == %@", "Cancel"))
        guard nested.count == 1 else { return nil }
        let button = nested.firstMatch
        return hittable(button) ? button : nil
    }

    /// Bounded read-only Account observation after a non-workbench `open_instance` landing:
    /// inspects an already-visible bundled surface or uses native `runtime-open-awaiting-user`
    /// Cancel -> `.onboarding(.instances)` -> bundled Brand `Account`. Anything else is `unknown`.
    private func observeAccountSignedIn(
        in app: XCUIApplication,
        web: XCUIElement,
        deadline: TimeInterval,
        allowNavigation: Bool,
        state: inout PostIssueReadState,
        issueFlag: IssueFlag
    ) -> AccountSignedIn {
        func remaining(_ cap: TimeInterval) -> TimeInterval {
            max(0, min(cap, deadline - ProcessInfo.processInfo.systemUptime))
        }
        func settled(_ value: AccountSignedIn) -> AccountSignedIn {
            issueFlag.raised ? .unknown : value
        }

        guard ProcessInfo.processInfo.systemUptime < deadline, !issueFlag.raised else { return .unknown }

        if state.accountTapped {
            guard web.exists, !shows("runtime-open-awaiting-user", in: app), !isWebLoginPage(in: web) else {
                return .unknown
            }
            if isBundledWelcomeScreen(in: web) { return settled(.false) }
            if state.sawAuthorizedList, hasSignedInAccountSurface(in: web) { return settled(.true) }
            return .unknown
        }

        if web.exists, !shows("runtime-open-awaiting-user", in: app), !isWebLoginPage(in: web) {
            if isBundledWelcomeScreen(in: web) { return settled(.false) }
            if allowNavigation, isOnInstancesOrEmptyScreen(in: web) {
                return settled(observeBundledInstancesAndAccount(in: web, deadline: deadline, state: &state, issueFlag: issueFlag))
            }
        }

        guard !state.cancelTapped, allowNavigation, ProcessInfo.processInfo.systemUptime < deadline else {
            return .unknown
        }
        guard let cancel = awaitingUserCancelButton(in: app),
              !issueFlag.raised,
              ProcessInfo.processInfo.systemUptime < deadline else { return .unknown }
        state.cancelTapped = true
        cancel.tap()
        guard !issueFlag.raised, ProcessInfo.processInfo.systemUptime < deadline else { return .unknown }
        var sawWelcome = false
        var sawInstances = false
        _ = awaitCondition(remaining(6), abort: { issueFlag.raised || ProcessInfo.processInfo.systemUptime >= deadline }) {
            guard web.exists, !shows("runtime-open-awaiting-user", in: app) else { return false }
            if isBundledWelcomeScreen(in: web) {
                sawWelcome = true
                return true
            }
            if isOnInstancesOrEmptyScreen(in: web) {
                sawInstances = true
                return true
            }
            return text("Couldn’t load instances", in: web).exists
        }
        if sawWelcome { return settled(.false) }
        guard sawInstances, !issueFlag.raised, ProcessInfo.processInfo.systemUptime < deadline else { return .unknown }
        return settled(observeBundledInstancesAndAccount(in: web, deadline: deadline, state: &state, issueFlag: issueFlag))
    }

    private func observeBundledInstancesAndAccount(
        in web: XCUIElement,
        deadline: TimeInterval,
        state: inout PostIssueReadState,
        issueFlag: IssueFlag
    ) -> AccountSignedIn {
        guard ProcessInfo.processInfo.systemUptime < deadline, !issueFlag.raised else { return .unknown }
        var sawWelcome = false
        var sawAuthorizedList = false
        let listBudget = max(0, min(4, deadline - ProcessInfo.processInfo.systemUptime))
        _ = awaitCondition(listBudget, abort: { issueFlag.raised || ProcessInfo.processInfo.systemUptime >= deadline }) {
            if isBundledWelcomeScreen(in: web) {
                sawWelcome = true
                return true
            }
            if hasAuthorizedInstanceList(in: web) {
                sawAuthorizedList = true
                return true
            }
            return text("Bring your work along.", in: web).exists
                || text("Couldn’t load instances", in: web).exists
        }
        if sawWelcome { return issueFlag.raised ? .unknown : .false }
        guard sawAuthorizedList, !issueFlag.raised, ProcessInfo.processInfo.systemUptime < deadline else {
            return .unknown
        }
        state.sawAuthorizedList = true
        guard !state.accountTapped else { return .unknown }
        let accountButton = web.buttons["Account"].firstMatch
        let tapBudget = max(0, min(4, deadline - ProcessInfo.processInfo.systemUptime))
        guard tapBudget > 0, awaitCondition(
            tapBudget,
            abort: { issueFlag.raised || ProcessInfo.processInfo.systemUptime >= deadline },
            {
                guard !state.accountTapped,
                      ProcessInfo.processInfo.systemUptime < deadline,
                      hasAuthorizedInstanceList(in: web),
                      hittable(accountButton),
                      !issueFlag.raised,
                      ProcessInfo.processInfo.systemUptime < deadline else { return false }
                state.accountTapped = true
                accountButton.tap()
                return true
            }
        ) else { return .unknown }
        guard !issueFlag.raised, ProcessInfo.processInfo.systemUptime < deadline else { return .unknown }
        var sawSignedInAccount = false
        let accountBudget = max(0, min(4, deadline - ProcessInfo.processInfo.systemUptime))
        _ = awaitCondition(accountBudget, abort: { issueFlag.raised || ProcessInfo.processInfo.systemUptime >= deadline }) {
            if isBundledWelcomeScreen(in: web) {
                sawWelcome = true
                return true
            }
            if hasSignedInAccountSurface(in: web) {
                sawSignedInAccount = true
                return true
            }
            return false
        }
        if issueFlag.raised { return .unknown }
        if sawWelcome { return .false }
        return sawSignedInAccount ? .true : .unknown
    }

    private struct OpenConversationLookupSample {
        let navContainers: Int?
        let inboxItems: Int?
        let workbenchLinks: Int?
        /// Candidate count for the active selector in the deciding poll (`nil` -> `unknown` when
        /// candidate selection did not run, e.g. `invalid_window`, `anchor_missing`, or pre-lookup
        /// exit; preserved verbatim—never fabricated to `1`—on `coordinate`).
        let newInBar: Int?
        let lookupPath: RehearsalOpenConversationLookupPath
        let noProjectSeen: Bool
        let lastUnmet: RehearsalOpenConversationUnmetGate
        let geometrySnapshot: RehearsalInstancePredicates.RowGeometrySnapshot

        init(
            navContainers: Int?,
            inboxItems: Int?,
            workbenchLinks: Int?,
            newInBar: Int?,
            lookupPath: RehearsalOpenConversationLookupPath,
            noProjectSeen: Bool,
            lastUnmet: RehearsalOpenConversationUnmetGate,
            geometrySnapshot: RehearsalInstancePredicates.RowGeometrySnapshot = .unknown
        ) {
            self.navContainers = navContainers
            self.inboxItems = inboxItems
            self.workbenchLinks = workbenchLinks
            self.newInBar = newInBar
            self.lookupPath = lookupPath
            self.noProjectSeen = noProjectSeen
            self.lastUnmet = lastUnmet
            self.geometrySnapshot = geometrySnapshot
        }
    }

    private enum SheetSendDisabledCheck {
        case disabledInScope
        case elsewhere
        case notDisabled
    }

    private enum RecognizedNewSessionDialogResult {
        case absent
        case unique(XCUIElement)
        case ambiguous
    }

    private struct NewSessionSheetState {
        let sheetDialog: XCUIElement?
        let titleSeen: Bool
        let sheetErrorSeen: Bool
        let noProjectSeen: Bool
        let uniqueComposer: XCUIElement?
        let lastUnmet: RehearsalOpenConversationUnmetGate
        let isReady: Bool
    }

    /// Locates recognized `NewSessionSheet` ARIA `role="dialog"` containers inside `web`
    /// (ignoring unrelated popups such as Voice consent, New Project, or Bot Profile).
    /// Distinguishes `.absent` (0 matches; heading-only fallback allowed), `.unique` (1 match;
    /// freezes that dialog as the composer/Send root), and `.ambiguous` (>1 matches; fails closed
    /// without ever falling back to full-`web` heading/Send checks).
    private func recognizedNewSessionDialog(
        in web: XCUIElement,
        shouldContinue: () -> Bool = { true }
    ) -> RecognizedNewSessionDialogResult? {
        guard shouldContinue() else { return nil }
        let dialogs = web.descendants(matching: .dialog).allElementsBoundByIndex
        guard shouldContinue() else { return nil }
        var matched: [XCUIElement] = []
        for dialog in dialogs {
            guard shouldContinue() else { return nil }
            guard dialog.exists, shouldContinue() else { continue }
            let byDialogLabel = RehearsalInstancePredicates.newSessionTitleLabel.evaluate(with: dialog)
            guard shouldContinue() else { return nil }
            if byDialogLabel {
                matched.append(dialog)
                continue
            }
            let byHeading = dialog.staticTexts.matching(RehearsalInstancePredicates.newSessionTitleLabel).firstMatch.exists
            guard shouldContinue() else { return nil }
            if byHeading {
                matched.append(dialog)
                continue
            }
            if uniqueNewSessionComposer(in: dialog, shouldContinue: shouldContinue) != nil {
                guard shouldContinue() else { return nil }
                matched.append(dialog)
            }
        }
        guard shouldContinue() else { return nil }
        if matched.isEmpty { return .absent }
        return matched.count == 1 ? .unique(matched[0]) : .ambiguous
    }

    private func isNewSessionSheetVisible(
        in web: XCUIElement,
        shouldContinue: () -> Bool = { true }
    ) -> Bool {
        guard shouldContinue(),
              let dialogResult = recognizedNewSessionDialog(in: web, shouldContinue: shouldContinue) else {
            return false
        }
        switch dialogResult {
        case .unique, .ambiguous:
            return true
        case .absent:
            guard shouldContinue() else { return false }
            return text(matching: RehearsalInstancePredicates.newSessionTitleLabel, in: web).exists
        }
    }

    /// Evaluates the blank-disabled `Send` gate. Scopes to a proven unique `NewSessionSheet`
    /// dialog container only when present; if that dialog contains no `Send` button while `web`
    /// exposes `Send` elsewhere, fails closed as `.elsewhere` (`send_elsewhere`). Without a proven
    /// dialog container, requires every `Send` button in `web` to exist and be disabled.
    private func checkSheetSendDisabledWhileEmpty(
        in web: XCUIElement,
        sheetDialog: XCUIElement?,
        shouldContinue: () -> Bool = { true }
    ) -> SheetSendDisabledCheck? {
        func allDisabled(_ buttons: [XCUIElement]) -> Bool? {
            for button in buttons {
                guard shouldContinue() else { return nil }
                let exists = button.exists
                guard shouldContinue() else { return nil }
                if !exists { return false }
                let enabled = button.isEnabled
                guard shouldContinue() else { return nil }
                if enabled { return false }
            }
            return true
        }

        guard shouldContinue() else { return nil }
        if let sheetDialog {
            let sheetSends = sheetDialog.buttons.matching(RehearsalInstancePredicates.sendButtonLabel).allElementsBoundByIndex
            guard shouldContinue() else { return nil }
            if !sheetSends.isEmpty {
                guard let disabled = allDisabled(sheetSends) else { return nil }
                return disabled ? .disabledInScope : .notDisabled
            }
            let webSends = web.buttons.matching(RehearsalInstancePredicates.sendButtonLabel).allElementsBoundByIndex
            guard shouldContinue() else { return nil }
            return webSends.isEmpty ? .notDisabled : .elsewhere
        }
        let webSends = web.buttons.matching(RehearsalInstancePredicates.sendButtonLabel).allElementsBoundByIndex
        guard shouldContinue() else { return nil }
        guard !webSends.isEmpty else { return .notDisabled }
        guard let disabled = allDisabled(webSends) else { return nil }
        return disabled ? .disabledInScope : .notDisabled
    }

    /// Single-poll inspection of `NewSessionSheet`: checks `no_project`, load/create errors, and
    /// recognized dialog role OR localized exact heading independently so coexistence is recorded
    /// faithfully, then prioritizes `no_project` -> `sheet_error` -> `sheet_title` ->
    /// `composer_not_ready` -> `send_elsewhere`/`send_not_disabled`. Multiple matching New Session
    /// dialogs fail closed (never falling back to full-`web` heading/Send checks). Returns `nil`
    /// if `shouldContinue` aborts mid-poll so incomplete samples are never committed.
    private func inspectNewSessionSheet(
        in web: XCUIElement,
        shouldContinue: () -> Bool = { true }
    ) -> NewSessionSheetState? {
        guard shouldContinue() else { return nil }
        let noProject = text(matching: RehearsalInstancePredicates.noProjectForChatLabel, in: web).exists
        guard shouldContinue() else { return nil }
        let loadError = text(matching: RehearsalInstancePredicates.newSessionLoadErrorLabel, in: web).exists
        guard shouldContinue() else { return nil }
        let createFailed = text(matching: RehearsalInstancePredicates.newSessionCreateFailedLabel, in: web).exists
        guard shouldContinue() else { return nil }
        let sheetError = loadError || createFailed
        guard let dialogResult = recognizedNewSessionDialog(in: web, shouldContinue: shouldContinue),
              shouldContinue() else { return nil }
        let headingSeen = text(matching: RehearsalInstancePredicates.newSessionTitleLabel, in: web).exists
        guard shouldContinue() else { return nil }

        let sheetDialog: XCUIElement?
        let titleSeen: Bool
        switch dialogResult {
        case .unique(let dialog):
            sheetDialog = dialog
            titleSeen = true
        case .absent:
            sheetDialog = nil
            titleSeen = headingSeen
        case .ambiguous:
            // Multiple recognized New Session dialogs: fail closed, never treat as "no dialog".
            sheetDialog = nil
            titleSeen = false
        }

        if noProject {
            return NewSessionSheetState(
                sheetDialog: sheetDialog,
                titleSeen: titleSeen,
                sheetErrorSeen: sheetError,
                noProjectSeen: true,
                uniqueComposer: nil,
                lastUnmet: .noProject,
                isReady: false
            )
        }
        if sheetError {
            return NewSessionSheetState(
                sheetDialog: sheetDialog,
                titleSeen: titleSeen,
                sheetErrorSeen: true,
                noProjectSeen: false,
                uniqueComposer: nil,
                lastUnmet: .sheetError,
                isReady: false
            )
        }
        guard titleSeen else {
            return NewSessionSheetState(
                sheetDialog: nil,
                titleSeen: false,
                sheetErrorSeen: false,
                noProjectSeen: false,
                uniqueComposer: nil,
                lastUnmet: .sheetTitle,
                isReady: false
            )
        }
        let scope = sheetDialog ?? web
        let box = uniqueNewSessionComposer(in: scope, shouldContinue: shouldContinue)
        guard shouldContinue() else { return nil }
        guard let box else {
            return NewSessionSheetState(
                sheetDialog: sheetDialog,
                titleSeen: true,
                sheetErrorSeen: false,
                noProjectSeen: false,
                uniqueComposer: nil,
                lastUnmet: .composerNotReady,
                isReady: false
            )
        }
        let enabled = box.isEnabled
        guard shouldContinue() else { return nil }
        let empty = enabled && isEmpty(box)
        guard shouldContinue() else { return nil }
        guard enabled && empty else {
            return NewSessionSheetState(
                sheetDialog: sheetDialog,
                titleSeen: true,
                sheetErrorSeen: false,
                noProjectSeen: false,
                uniqueComposer: box,
                lastUnmet: .composerNotReady,
                isReady: false
            )
        }
        guard let sendCheck = checkSheetSendDisabledWhileEmpty(
            in: web,
            sheetDialog: sheetDialog,
            shouldContinue: shouldContinue
        ), shouldContinue() else {
            return nil
        }
        let (lastUnmet, isReady): (RehearsalOpenConversationUnmetGate, Bool)
        switch sendCheck {
        case .disabledInScope:
            (lastUnmet, isReady) = (.none, true)
        case .elsewhere:
            (lastUnmet, isReady) = (.sendElsewhere, false)
        case .notDisabled:
            (lastUnmet, isReady) = (.sendNotDisabled, false)
        }
        return NewSessionSheetState(
            sheetDialog: sheetDialog,
            titleSeen: true,
            sheetErrorSeen: false,
            noProjectSeen: false,
            uniqueComposer: box,
            lastUnmet: lastUnmet,
            isReady: isReady
        )
    }

    /// Element-lookup selector for `open_conversation` ONLY (never used by `open_instance`'s
    /// read-only landing predicate; `semantic_nav` is retained only as a historical contract token
    /// and never bypasses legacy row-geometry):
    /// 0. `name`: unique hittable WebView button matching the renamed dedicated center label
    ///    (`"New chat"` / `"新建会话"`, never `staticTexts`/dialogs). Fails closed as `.ambiguous`
    ///    or `.notHittable` whenever modern dedicated buttons exist without a unique hittable match
    ///    (never falling through to legacy). Unread counts and geometry stay `unknown`.
    /// 1. `row_geometry`: when no dedicated button exists (legacy `"New"` / `"新建"`), delegates
    ///    directly to the shared `#5146` `selectRowGeometryCenterNew` selector using a valid
    ///    WebView frame first (never querying `app.windows` when valid) and falling back to
    ///    `app.windows.allElementsBoundByIndex` only when WebView frame is invalid, reading all
    ///    counts in the same poll before reference checks.
    private func locateOpenConversationCenterNewButton(
        in app: XCUIApplication,
        web: XCUIElement,
        shouldContinue: () -> Bool
    ) -> (target: XCUIElement?, sample: OpenConversationLookupSample)? {
        guard shouldContinue() else { return nil }
        let dedicatedNewPredicate = RehearsalInstancePredicates.newSessionCenterDedicatedLabel
        let inboxPredicate = RehearsalInstancePredicates.inboxTabLabel
        let workbenchPredicate = RehearsalInstancePredicates.workbenchNavLabel
        let capabilitiesPredicate = RehearsalInstancePredicates.capabilitiesNavLabel
        let legacyNewPredicate = RehearsalInstancePredicates.newSessionCenterLegacyLabel

        // Path 0: unique hittable dedicated-name ("New chat" / "新建会话") WebView button.
        switch RehearsalInstancePredicates.selectUniqueDedicatedNewChatButton(
            shouldContinue: shouldContinue,
            loadDedicatedButtons: {
                web.buttons.matching(dedicatedNewPredicate).allElementsBoundByIndex
            },
            isButtonHittable: { hittable($0) }
        ) {
        case .aborted:
            return nil
        case .picked(let target):
            let sample = OpenConversationLookupSample(
                navContainers: nil,
                inboxItems: nil,
                workbenchLinks: nil,
                newInBar: 1,
                lookupPath: .name,
                noProjectSeen: false,
                lastUnmet: .none
            )
            return (target, sample)
        case .ambiguous(let matchCount):
            let sample = OpenConversationLookupSample(
                navContainers: nil,
                inboxItems: nil,
                workbenchLinks: nil,
                newInBar: matchCount,
                lookupPath: .none,
                noProjectSeen: false,
                lastUnmet: .ambiguous
            )
            return (nil, sample)
        case .notHittable:
            let sample = OpenConversationLookupSample(
                navContainers: nil,
                inboxItems: nil,
                workbenchLinks: nil,
                newInBar: 0,
                lookupPath: .none,
                noProjectSeen: false,
                lastUnmet: .notHittable
            )
            return (nil, sample)
        case .absent:
            break
        }

        func readValidRect(_ element: XCUIElement) -> RehearsalInstancePredicates.GeometryRect? {
            guard shouldContinue(), element.exists, shouldContinue() else { return nil }
            let frame = element.frame
            guard shouldContinue(), validFrame(frame) else { return nil }
            return RehearsalInstancePredicates.GeometryRect(
                minX: Double(frame.minX),
                minY: Double(frame.minY),
                width: Double(frame.width),
                height: Double(frame.height)
            )
        }

        // Path 1: restored `#5146` row-relative geometry anchored to bilingual `Inbox`/`Workbench`/
        // (optional `Capabilities`) and legacy `"New"`/`"新建"` WebView buttons, normalized against
        // a valid WebView frame first (window fallback only when WebView frame is invalid).
        let rowResult = RehearsalInstancePredicates.selectRowGeometryCenterNew(
            shouldContinue: shouldContinue,
            loadNavContainerCount: {
                web.descendants(matching: .navigationBar).allElementsBoundByIndex.count
            },
            loadWebFrame: { readValidRect(web) },
            loadWindows: { app.windows.allElementsBoundByIndex },
            windowFrame: { readValidRect($0) },
            loadInboxAnchors: {
                let links = web.links.matching(inboxPredicate).allElementsBoundByIndex.filter {
                    shouldContinue() && hittable($0)
                }
                guard shouldContinue() else { return [] }
                if !links.isEmpty { return links }
                return web.buttons.matching(inboxPredicate).allElementsBoundByIndex.filter {
                    shouldContinue() && hittable($0)
                }
            },
            loadWorkbenchAnchors: {
                web.links.matching(workbenchPredicate).allElementsBoundByIndex.filter {
                    shouldContinue() && hittable($0)
                }
            },
            loadCapabilitiesAnchors: {
                let links = web.links.matching(capabilitiesPredicate).allElementsBoundByIndex
                guard shouldContinue() else { return [] }
                return links.filter { shouldContinue() && $0.exists }
            },
            isCapabilitiesHittable: { hittable($0) },
            anchorFrame: { readValidRect($0) },
            loadNewButtons: {
                web.buttons.matching(legacyNewPredicate).allElementsBoundByIndex
            },
            buttonFrame: { readValidRect($0) },
            isButtonHittable: { hittable($0) }
        )

        switch rowResult {
        case .aborted:
            return nil
        case .picked(let target, let navCount, let inboxCount, let workbenchCount, let snapshot):
            let sample = OpenConversationLookupSample(
                navContainers: navCount,
                inboxItems: inboxCount,
                workbenchLinks: workbenchCount,
                newInBar: 1,
                lookupPath: .rowGeometry,
                noProjectSeen: false,
                lastUnmet: .none,
                geometrySnapshot: snapshot
            )
            return (target, sample)
        case .invalidWindow(let navCount, let inboxCount, let workbenchCount, let snapshot):
            let sample = OpenConversationLookupSample(
                navContainers: navCount,
                inboxItems: inboxCount,
                workbenchLinks: workbenchCount,
                newInBar: nil,
                lookupPath: .none,
                noProjectSeen: false,
                lastUnmet: .invalidWindow,
                geometrySnapshot: snapshot
            )
            return (nil, sample)
        case .anchorMissing(let navCount, let inboxCount, let workbenchCount, let snapshot):
            let sample = OpenConversationLookupSample(
                navContainers: navCount,
                inboxItems: inboxCount,
                workbenchLinks: workbenchCount,
                newInBar: nil,
                lookupPath: .none,
                noProjectSeen: false,
                lastUnmet: .anchorMissing,
                geometrySnapshot: snapshot
            )
            return (nil, sample)
        case .ambiguous(let hittableCount, let navCount, let inboxCount, let workbenchCount, let snapshot):
            let sample = OpenConversationLookupSample(
                navContainers: navCount,
                inboxItems: inboxCount,
                workbenchLinks: workbenchCount,
                newInBar: hittableCount,
                lookupPath: .none,
                noProjectSeen: false,
                lastUnmet: .ambiguous,
                geometrySnapshot: snapshot
            )
            return (nil, sample)
        case .notHittable(_, let navCount, let inboxCount, let workbenchCount, let snapshot):
            let sample = OpenConversationLookupSample(
                navContainers: navCount,
                inboxItems: inboxCount,
                workbenchLinks: workbenchCount,
                newInBar: 0,
                lookupPath: .none,
                noProjectSeen: false,
                lastUnmet: .notHittable,
                geometrySnapshot: snapshot
            )
            return (nil, sample)
        case .noGeometryMatch(let navCount, let inboxCount, let workbenchCount, let snapshot):
            let sample = OpenConversationLookupSample(
                navContainers: navCount,
                inboxItems: inboxCount,
                workbenchLinks: workbenchCount,
                newInBar: 0,
                lookupPath: .none,
                noProjectSeen: false,
                lastUnmet: .noGeometryMatch,
                geometrySnapshot: snapshot
            )
            return (nil, sample)
        }
    }

    /// Evaluates the bounded third-path `coordinate` safety guards strictly inside the remaining
    /// lookup deadline without tapping any arbitrary button, login/credential page, existing sheet,
    /// or Owner/Main-Bot tab bar.
    private func evaluateLiveCoordinateTapGuard(
        in app: XCUIApplication,
        web: XCUIElement,
        landingBy: RehearsalOpenConversationLandingBy,
        shouldContinue: () -> Bool
    ) -> RehearsalInstancePredicates.CoordinateTapGuardDecision {
        RehearsalInstancePredicates.evaluateCoordinateTapGuard(
            priorLandingIsWorkbench: landingBy == .tabbar || landingBy == .composer,
            shouldContinue: shouldContinue,
            isWebReady: {
                self.hittable(web)
            },
            loadWebFrame: {
                guard shouldContinue(), web.exists, shouldContinue() else { return nil }
                let frame = web.frame
                guard shouldContinue(), self.validFrame(frame) else { return nil }
                return RehearsalInstancePredicates.GeometryRect(
                    minX: Double(frame.minX),
                    minY: Double(frame.minY),
                    width: Double(frame.width),
                    height: Double(frame.height)
                )
            },
            isBlockedOrAuthScreen: {
                if self.shows("listener-recovery-failure", in: app) { return true }
                guard shouldContinue() else { return true }
                if self.shows("runtime-open-timeout-notice", in: app) { return true }
                guard shouldContinue() else { return true }
                if self.shows("runtime-open-awaiting-user", in: app) { return true }
                guard shouldContinue() else { return true }
                if self.hasWebOpenError(in: web) { return true }
                guard shouldContinue() else { return true }
                if self.hasOAuthConsentMarker(in: web) { return true }
                guard shouldContinue() else { return true }
                if self.isWebLoginPage(in: web) { return true }
                guard shouldContinue() else { return true }
                if self.hasOtherSignInControls(in: web) { return true }
                guard shouldContinue() else { return true }
                if self.isBundledWelcomeScreen(in: web) { return true }
                guard shouldContinue() else { return true }
                if self.isOnInstancesOrEmptyScreen(in: web) { return true }
                guard shouldContinue() else { return true }
                return self.text(matching: RehearsalInstancePredicates.noProjectForChatLabel, in: web).exists
            },
            hasExistingSheetOrDialog: {
                if web.descendants(matching: .dialog).firstMatch.exists { return true }
                guard shouldContinue() else { return true }
                if self.text(matching: RehearsalInstancePredicates.newSessionTitleLabel, in: web).exists { return true }
                guard shouldContinue() else { return true }
                if web.textViews.matching(RehearsalInstancePredicates.newSessionComposer).firstMatch.exists { return true }
                guard shouldContinue() else { return true }
                if web.textFields.matching(RehearsalInstancePredicates.newSessionComposer).firstMatch.exists { return true }
                guard shouldContinue() else { return true }
                if self.text(matching: RehearsalInstancePredicates.newSessionLoadErrorLabel, in: web).exists { return true }
                guard shouldContinue() else { return true }
                return self.text(matching: RehearsalInstancePredicates.newSessionCreateFailedLabel, in: web).exists
            },
            hasMainBotCenterButton: {
                web.buttons.matching(RehearsalInstancePredicates.openMainBotLabel).firstMatch.exists
            },
            hasWorkbenchEvidence: {
                // Shared tab-bar links (`Inbox`/`Workbench`) stay visible across all tabbed pages
                // and do not prove the active page is Workbench; reuse `workbenchComposer` directly
                // and fail closed (do not tap) if no current-page Workbench composer is observable.
                self.workbenchComposer(in: web, shouldContinue: shouldContinue) != nil
            }
        )
    }

    /// Assembles the closed-set `open_conversation` failure diagnostic strictly from the already
    /// captured deciding lookup and sheet polls—performing ZERO post-failure AX reads so counts
    /// and geometry frames all come from the same deciding sample (or emit `unknown` when
    /// unobserved, e.g. `name` early return, `invalid_window`, or no complete lookup sample).
    private func finalizeOpenConversationFailureDiagnostic(
        lookupSample: OpenConversationLookupSample,
        sheetSample: NewSessionSheetState?,
        centerTapped: Bool,
        plusTapReturned: RehearsalTriState,
        sheetReady: RehearsalTriState,
        backTappedFirst: Bool,
        landingBy: RehearsalOpenConversationLandingBy
    ) -> OpenConversationDiagnostic {
        let finalSheetTitleSeen = sheetSample?.titleSeen ?? false
        let finalSheetErrorSeen = sheetSample?.sheetErrorSeen ?? false
        let finalNoProjectSeen = sheetSample?.noProjectSeen ?? lookupSample.noProjectSeen

        let finalLastUnmet: RehearsalOpenConversationUnmetGate
        if let sheetSample {
            if lookupSample.lookupPath == .coordinate,
               centerTapped,
               plusTapReturned == .true,
               sheetSample.lastUnmet == .sheetTitle
            {
                finalLastUnmet = .sheetNotOpened
            } else {
                finalLastUnmet = sheetSample.lastUnmet
            }
        } else if centerTapped {
            finalLastUnmet = plusTapReturned == .false ? .tapNotReturned : .none
        } else {
            finalLastUnmet = lookupSample.lastUnmet
        }
        let snap = lookupSample.geometrySnapshot

        return OpenConversationDiagnostic(
            entry: .plusSheet,
            navContainers: lookupSample.navContainers,
            inboxItems: lookupSample.inboxItems,
            workbenchLinks: lookupSample.workbenchLinks,
            newInBar: lookupSample.newInBar,
            newTotal: snap.newTotal,
            lookupPath: centerTapped ? lookupSample.lookupPath : .none,
            centerTapped: centerTapped,
            sheetTitleSeen: finalSheetTitleSeen,
            sheetErrorSeen: finalSheetErrorSeen,
            noProjectSeen: finalNoProjectSeen,
            lastUnmet: finalLastUnmet,
            plusTapReturned: plusTapReturned,
            sheetReady: sheetReady,
            backTappedFirst: backTappedFirst,
            landingBy: landingBy,
            windowCount: snap.windowCount,
            windowValidCount: snap.windowValidCount,
            windowW: snap.windowW,
            windowH: snap.windowH,
            webW: snap.webW,
            webH: snap.webH,
            inboxFrame: snap.inboxFrame,
            workbenchFrame: snap.workbenchFrame,
            new1Frame: snap.new1Frame,
            new2Frame: snap.new2Frame
        )
    }

    private func matchingHomeComposers(
        in scope: XCUIElement,
        shouldContinue: () -> Bool = { true }
    ) -> [XCUIElement]? {
        guard shouldContinue() else { return nil }
        let predicate = RehearsalInstancePredicates.homeComposer
        let textViews = scope.textViews.matching(predicate).allElementsBoundByIndex.filter {
            shouldContinue() && $0.exists
        }
        guard shouldContinue() else { return nil }
        let textFields = scope.textFields.matching(predicate).allElementsBoundByIndex.filter {
            shouldContinue() && $0.exists
        }
        guard shouldContinue() else { return nil }
        return textViews + textFields
    }

    private func checkHomeSendDisabledWhileEmpty(
        in web: XCUIElement,
        shouldContinue: () -> Bool = { true }
    ) -> Bool? {
        guard shouldContinue() else { return nil }
        let webSends = web.buttons.matching(RehearsalInstancePredicates.sendButtonLabel).allElementsBoundByIndex
        guard shouldContinue() else { return nil }
        guard webSends.count == 1 else { return false }
        let button = webSends[0]
        let exists = button.exists
        guard shouldContinue() else { return nil }
        guard exists else { return false }
        let enabled = button.isEnabled
        guard shouldContinue() else { return nil }
        return !enabled
    }

    /// Single-poll inspection of the 3.2.12+ home inline composer (`MemberHome`), delegating to the
    /// shared pure `selectHomeComposer` state machine. Matches `homeComposer` (`voice.composer.homePlaceholder`
    /// and `workbench.home.inputPlaceholder`, EN/ZH) across both `textViews` and `textFields`, with
    /// zero Bot-name recognition and no `+` or sheet interaction.
    private func inspectHomeComposer(
        in web: XCUIElement,
        onComposerObserved: () -> Void = {},
        shouldContinue: () -> Bool = { true }
    ) -> RehearsalInstancePredicates.HomeComposerInspectionOutcome<XCUIElement> {
        var loadedAborted = false
        let outcome: RehearsalInstancePredicates.HomeComposerInspectionOutcome<XCUIElement> = RehearsalInstancePredicates.selectHomeComposer(
            shouldContinue: { shouldContinue() && !loadedAborted },
            hasOpenNewSessionSheet: {
                self.isNewSessionSheetVisible(in: web, shouldContinue: shouldContinue)
            },
            loadHomeComposers: { () -> [XCUIElement] in
                guard let matches = self.matchingHomeComposers(in: web, shouldContinue: shouldContinue) else {
                    loadedAborted = true
                    return []
                }
                if !matches.isEmpty {
                    onComposerObserved()
                }
                return matches
            },
            hasNoProjectBanner: {
                self.text(matching: RehearsalInstancePredicates.noProjectForChatLabel, in: web).exists
            },
            hasErrorBanner: {
                let loadError = self.text(matching: RehearsalInstancePredicates.newSessionLoadErrorLabel, in: web).exists
                guard shouldContinue() else { return false }
                if loadError { return true }
                return self.text(matching: RehearsalInstancePredicates.newSessionCreateFailedLabel, in: web).exists
            },
            isComposerEnabled: { (box: XCUIElement) -> Bool in
                box.isEnabled
            },
            isComposerEmpty: { (box: XCUIElement) -> Bool in
                let rawValue = box.value
                guard shouldContinue() else { return false }
                return RehearsalInstancePredicates.isHomeComposerEmpty(
                    rawValue: rawValue,
                    readAXPlaceholder: { () -> String? in
                        guard shouldContinue() else { return nil }
                        return box.placeholderValue
                    }
                )
            },
            isHomeSendDisabledWhileEmpty: { () -> Bool? in
                self.checkHomeSendDisabledWhileEmpty(in: web, shouldContinue: shouldContinue)
            }
        )
        return loadedAborted ? .aborted : outcome
    }

    private func openNewConversation(
        in app: XCUIApplication,
        web: XCUIElement,
        baseline: Int,
        landingBy: RehearsalOpenConversationLandingBy
    ) -> (outcome: Outcome, entry: RehearsalConversationEntry?, diagnostic: OpenConversationDiagnostic?) {
        // Primary path (`entry=home_composer`): on 3.2.12+, the member home already exposes the
        // inline composer above the bottom tab bar (with the first project preselected). Use it
        // directly without tapping `+`, opening `NewSessionSheet`, or recognizing any Bot name.
        //
        // Closed fallback (`entry=plus_sheet`): ONLY when zero home composers are observed across
        // the presence grace window (legacy instances without a main Bot / home composer), locate
        // the center `+` button (`name` -> `row_geometry` -> guarded `coordinate`) and wait for
        // `NewSessionSheet`.
        guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
        var backTappedFirst = false
        let inboxLinkVisible = hittable(web.links.matching(RehearsalInstancePredicates.inboxTabLabel).firstMatch)
        guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
        let inboxVisible = inboxLinkVisible
            || hittable(web.buttons.matching(RehearsalInstancePredicates.inboxTabLabel).firstMatch)
        guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
        if !inboxVisible {
            // Single non-blocking Back probe: avoids 5s text-dependent blocking when Inbox text
            // does not match on the Workbench page while still leaving a pushed chat screen first.
            let backButton = web.buttons.matching(RehearsalInstancePredicates.chatBackLabel).firstMatch
            let backReady = hittable(backButton)
            guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
            if backReady {
                backButton.tap()
                guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
                backTappedFirst = true
            }
        }
        guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }

        // Phase 0: primary home inline composer (`entry=home_composer`). Wait up to a short
        // presence grace window (5s when returning via Back or when `open_instance` landed via
        // composer; 2s on tabbar-only landings); once any home composer is seen, stay on this
        // path up to 15s total and fail closed without ever falling back to `+`.
        let homeStart = ProcessInfo.processInfo.systemUptime
        let homePresenceDeadline = homeStart + ((backTappedFirst || landingBy == .composer) ? 5 : 2)
        let homeReadyDeadline = homeStart + 15
        var homeComposerObserved = false
        var lastHomeOutcome: RehearsalInstancePredicates.HomeComposerInspectionOutcome<XCUIElement>?
        while issueCount == baseline {
            let currentDeadline: () -> TimeInterval = { homeComposerObserved ? homeReadyDeadline : homePresenceDeadline }
            guard ProcessInfo.processInfo.systemUptime < currentDeadline() else { break }
            let homeActive: () -> Bool = {
                self.issueCount == baseline && ProcessInfo.processInfo.systemUptime < currentDeadline()
            }
            let outcome = inspectHomeComposer(
                in: web,
                onComposerObserved: { homeComposerObserved = true },
                shouldContinue: homeActive
            )
            guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
            switch outcome {
            case .aborted:
                break
            case .ready:
                return ((.passed, .ok), .homeComposer, nil)
            case .noProject:
                homeComposerObserved = true
                lastHomeOutcome = .noProject
                // Terminal on MemberHome: no projects exist for starting a chat.
                break
            case .loadError, .ambiguous, .notReady, .sendNotDisabled:
                homeComposerObserved = true
                lastHomeOutcome = outcome
                let remaining = homeReadyDeadline - ProcessInfo.processInfo.systemUptime
                if remaining > 0 && issueCount == baseline {
                    Thread.sleep(forTimeInterval: min(0.4, remaining))
                }
                continue
            case .absent:
                let nextDeadline = homeComposerObserved ? homeReadyDeadline : homePresenceDeadline
                let remaining = nextDeadline - ProcessInfo.processInfo.systemUptime
                if remaining > 0 && issueCount == baseline {
                    Thread.sleep(forTimeInterval: min(0.4, remaining))
                }
                continue
            }
            break
        }
        guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
        if homeComposerObserved {
            let (noProjectSeen, sheetErrorSeen, lastUnmet): (Bool, Bool, RehearsalOpenConversationUnmetGate)
            switch lastHomeOutcome {
            case .noProject:
                (noProjectSeen, sheetErrorSeen, lastUnmet) = (true, false, .noProject)
            case .loadError:
                (noProjectSeen, sheetErrorSeen, lastUnmet) = (false, true, .sheetError)
            case .ambiguous:
                (noProjectSeen, sheetErrorSeen, lastUnmet) = (false, false, .ambiguous)
            case .notReady:
                (noProjectSeen, sheetErrorSeen, lastUnmet) = (false, false, .composerNotReady)
            case .sendNotDisabled:
                (noProjectSeen, sheetErrorSeen, lastUnmet) = (false, false, .sendNotDisabled)
            case .absent, .aborted, .ready, nil:
                (noProjectSeen, sheetErrorSeen, lastUnmet) = (false, false, .none)
            }
            let diag = OpenConversationDiagnostic(
                entry: .homeComposer,
                navContainers: nil,
                inboxItems: nil,
                workbenchLinks: nil,
                newInBar: nil,
                newTotal: nil,
                lookupPath: .none,
                centerTapped: false,
                sheetTitleSeen: false,
                sheetErrorSeen: sheetErrorSeen,
                noProjectSeen: noProjectSeen,
                lastUnmet: lastUnmet,
                plusTapReturned: .unknown,
                sheetReady: .unknown,
                backTappedFirst: backTappedFirst,
                landingBy: landingBy
            )
            return ((.failed, .newConversationUnavailable), .homeComposer, diag)
        }

        // Closed fallback (`entry=plus_sheet`): home composer was absent.
        if text(matching: RehearsalInstancePredicates.noProjectForChatLabel, in: web).exists {
            guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
            let diag = finalizeOpenConversationFailureDiagnostic(
                lookupSample: OpenConversationLookupSample(
                    navContainers: nil,
                    inboxItems: inboxVisible ? 1 : 0,
                    workbenchLinks: nil,
                    newInBar: nil,
                    lookupPath: .none,
                    noProjectSeen: true,
                    lastUnmet: .noProject
                ),
                sheetSample: nil,
                centerTapped: false,
                plusTapReturned: .unknown,
                sheetReady: .unknown,
                backTappedFirst: backTappedFirst,
                landingBy: landingBy
            )
            return ((.failed, .newConversationUnavailable), .plusSheet, diag)
        }
        guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
        // Phase 1: lookup bounded by one shared absolute monotonic 15s deadline + fixed
        // strict-issue baseline. First 12s run element paths (`name` + `row_geometry`); the final
        // <=3s (strictly within `lookupDeadline`) are reserved for the guarded single `coordinate`
        // fallback if neither element path selected a button.
        let lookupStart = ProcessInfo.processInfo.systemUptime
        let elementLookupDeadline = lookupStart + 12
        let lookupDeadline = lookupStart + 15
        let elementLookupActive: () -> Bool = {
            self.issueCount == baseline && ProcessInfo.processInfo.systemUptime < elementLookupDeadline
        }
        let lookupActive: () -> Bool = {
            self.issueCount == baseline && ProcessInfo.processInfo.systemUptime < lookupDeadline
        }
        var lastCompleteLookupSample: OpenConversationLookupSample?
        var centerTapped = false
        var plusTapReturned: RehearsalTriState = .unknown
        var abortLookupEarly = false
        while elementLookupActive() && !abortLookupEarly {
            let noProject = text(matching: RehearsalInstancePredicates.noProjectForChatLabel, in: web).exists
            guard elementLookupActive() else { break }
            if noProject {
                lastCompleteLookupSample = OpenConversationLookupSample(
                    navContainers: nil,
                    inboxItems: nil,
                    workbenchLinks: nil,
                    newInBar: nil,
                    lookupPath: .none,
                    noProjectSeen: true,
                    lastUnmet: .noProject
                )
                abortLookupEarly = true
                break
            }
            guard let probe = locateOpenConversationCenterNewButton(
                in: app,
                web: web,
                shouldContinue: elementLookupActive
            ), elementLookupActive() else {
                // Element budget expired or strict issue occurred mid-probe: discard incomplete/late
                // sample and retain any prior complete in-budget sample.
                break
            }
            if let center = probe.target {
                // Re-check deadline & strict-issue baseline immediately before committing the
                // winning route and initiating tap so expiry right before tap never commits a
                // `lookup_path != none` sample with `center_tapped=false`.
                guard lookupActive() else { break }
                lastCompleteLookupSample = probe.sample
                centerTapped = true
                plusTapReturned = .false
                center.tap()
                guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
                plusTapReturned = .true
                break
            }
            lastCompleteLookupSample = probe.sample
            let remaining = elementLookupDeadline - ProcessInfo.processInfo.systemUptime
            if remaining > 0 && issueCount == baseline {
                Thread.sleep(forTimeInterval: min(0.4, remaining))
            }
        }
        guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
        if !centerTapped && !abortLookupEarly && lookupActive() {
            let guardDecision = evaluateLiveCoordinateTapGuard(
                in: app,
                web: web,
                landingBy: landingBy,
                shouldContinue: lookupActive
            )
            guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
            switch guardDecision {
            case .tap(let normalizedY):
                if lookupActive() {
                    let targetCoordinate = web.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: normalizedY))
                    guard lookupActive() else { break }
                    let prior = lastCompleteLookupSample
                    lastCompleteLookupSample = OpenConversationLookupSample(
                        navContainers: prior?.navContainers,
                        inboxItems: prior?.inboxItems,
                        workbenchLinks: prior?.workbenchLinks,
                        newInBar: prior?.newInBar,
                        lookupPath: .coordinate,
                        noProjectSeen: false,
                        lastUnmet: .none,
                        geometrySnapshot: prior?.geometrySnapshot ?? .unknown
                    )
                    centerTapped = true
                    plusTapReturned = .false
                    targetCoordinate.tap()
                    guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
                    plusTapReturned = .true
                }
            case .webFrameInvalid:
                // Emit `web_frame_invalid` only when no prior decisive failure gate was established.
                if lastCompleteLookupSample == nil
                    || lastCompleteLookupSample?.lastUnmet == RehearsalOpenConversationUnmetGate.none
                {
                    let prior = lastCompleteLookupSample
                    lastCompleteLookupSample = OpenConversationLookupSample(
                        navContainers: prior?.navContainers,
                        inboxItems: prior?.inboxItems,
                        workbenchLinks: prior?.workbenchLinks,
                        newInBar: prior?.newInBar,
                        lookupPath: .none,
                        noProjectSeen: false,
                        lastUnmet: .webFrameInvalid,
                        geometrySnapshot: prior?.geometrySnapshot ?? .unknown
                    )
                }
            case .doNotTap, .aborted:
                break
            }
        }
        guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
        guard centerTapped, plusTapReturned == .true else {
            let baseSample = lastCompleteLookupSample ?? OpenConversationLookupSample(
                navContainers: nil,
                inboxItems: nil,
                workbenchLinks: nil,
                newInBar: nil,
                lookupPath: .none,
                noProjectSeen: false,
                lastUnmet: centerTapped ? .tapNotReturned : .none
            )
            let diag = finalizeOpenConversationFailureDiagnostic(
                lookupSample: baseSample,
                sheetSample: nil,
                centerTapped: centerTapped,
                plusTapReturned: plusTapReturned,
                sheetReady: .unknown,
                backTappedFirst: backTappedFirst,
                landingBy: landingBy
            )
            return ((.failed, .newConversationUnavailable), .plusSheet, diag)
        }
        // Phase 2: `NewSessionSheet` readiness bounded by its own independent shared absolute
        // monotonic 15s deadline + fixed strict-issue baseline (`NewSessionSheet` automatically
        // selects `projects[0]` and the default agent once loaded; fail closed on any doubt).
        let sheetDeadline = ProcessInfo.processInfo.systemUptime + 15
        let sheetActive: () -> Bool = {
            self.issueCount == baseline && ProcessInfo.processInfo.systemUptime < sheetDeadline
        }
        var lastCompleteSheetSample: NewSessionSheetState?
        var sheetReady = false
        while sheetActive() && !sheetReady {
            guard let state = inspectNewSessionSheet(
                in: web,
                shouldContinue: sheetActive
            ), sheetActive() else {
                // Deadline expired or strict issue occurred mid-probe: discard incomplete/late
                // sample (even if `isReady` was true) and retain any prior complete sample.
                break
            }
            lastCompleteSheetSample = state
            if state.isReady {
                sheetReady = true
                break
            }
            let remaining = sheetDeadline - ProcessInfo.processInfo.systemUptime
            if remaining > 0 && issueCount == baseline {
                Thread.sleep(forTimeInterval: min(0.4, remaining))
            }
        }
        guard issueCount == baseline else { return ((.failed, .testIssue), nil, nil) }
        if sheetReady {
            return ((.passed, .ok), .plusSheet, nil)
        }
        let baseSample = lastCompleteLookupSample ?? OpenConversationLookupSample(
            navContainers: nil,
            inboxItems: nil,
            workbenchLinks: nil,
            newInBar: nil,
            lookupPath: .none,
            noProjectSeen: false,
            lastUnmet: .none
        )
        let diag = finalizeOpenConversationFailureDiagnostic(
            lookupSample: baseSample,
            sheetSample: lastCompleteSheetSample,
            centerTapped: true,
            plusTapReturned: .true,
            sheetReady: lastCompleteSheetSample == nil ? .unknown : .false,
            backTappedFirst: backTappedFirst,
            landingBy: landingBy
        )
        return ((.failed, .newConversationUnavailable), .plusSheet, diag)
    }

    private func uniqueNewSessionComposer(
        in scope: XCUIElement,
        shouldContinue: () -> Bool = { true }
    ) -> XCUIElement? {
        guard shouldContinue() else { return nil }
        let predicate = RehearsalInstancePredicates.newSessionComposer
        let textViews = scope.textViews.matching(predicate).allElementsBoundByIndex.filter {
            shouldContinue() && $0.exists
        }
        guard shouldContinue() else { return nil }
        let textFields = scope.textFields.matching(predicate).allElementsBoundByIndex.filter {
            shouldContinue() && $0.exists
        }
        guard shouldContinue() else { return nil }
        let all = textViews + textFields
        return all.count == 1 ? all[0] : nil
    }

    private func isCenterTabPosition(
        _ candidateFrame: CGRect,
        inboxFrame: CGRect,
        barBounds: CGRect
    ) -> Bool {
        RehearsalInstancePredicates.isCenterTabHorizontalPosition(
            candidateMidX: Double(candidateFrame.midX),
            inboxMidX: Double(inboxFrame.midX),
            barMinX: validFrame(barBounds) ? Double(barBounds.minX) : nil,
            barWidth: validFrame(barBounds) ? Double(barBounds.width) : nil
        )
    }

    /// Positive member-Workbench bottom tab bar proof (`AppShell` + `WorkbenchMobileTabBar` +
    /// `MobileChrome.MobileTabBar` -> `NewSessionCenter`): requires Inbox (with optional unread
    /// badge), the `Workbench` navigation link, and a unique hittable center `New` button in the
    /// same tab bar (never ProjectPicker's `New` chip or global labels). Prefers a semantic `<nav>`
    /// container and fails closed whenever one is identified; falls back to the tight horizontal
    /// Inbox band only when WKWebView does not expose a semantic `<nav>` tab bar.
    private func memberTabBarCenterNewButton(
        in web: XCUIElement,
        shouldContinue: () -> Bool = { true }
    ) -> XCUIElement? {
        guard shouldContinue() else { return nil }
        let inboxPredicate = RehearsalInstancePredicates.inboxTabLabel
        let workbenchPredicate = RehearsalInstancePredicates.workbenchNavLabel
        let newPredicate = RehearsalInstancePredicates.newSessionCenterLabel

        // 1. Preferred: semantic `<nav>` container exposing Inbox + Workbench link. Once any
        // semantic tab-bar container is identified, fail closed on missing/ambiguous controls —
        // never fall through to global web lookup.
        let navContainers = web.descendants(matching: .navigationBar).allElementsBoundByIndex
        guard shouldContinue() else { return nil }
        var tabBarContainers: [(nav: XCUIElement, inboxItems: [XCUIElement], workbenchLinks: [XCUIElement])] = []
        for nav in navContainers {
            guard shouldContinue() else { return nil }
            let inboxLinks = nav.links.matching(inboxPredicate).allElementsBoundByIndex.filter {
                shouldContinue() && hittable($0)
            }
            guard shouldContinue() else { return nil }
            let inboxItems = inboxLinks.isEmpty
                ? nav.buttons.matching(inboxPredicate).allElementsBoundByIndex.filter {
                    shouldContinue() && hittable($0)
                }
                : inboxLinks
            guard shouldContinue() else { return nil }
            guard !inboxItems.isEmpty else { continue }
            let workbenchLinks = nav.links.matching(workbenchPredicate).allElementsBoundByIndex.filter {
                shouldContinue() && hittable($0)
            }
            guard shouldContinue() else { return nil }
            guard !workbenchLinks.isEmpty else { continue }
            tabBarContainers.append((nav: nav, inboxItems: inboxItems, workbenchLinks: workbenchLinks))
        }
        if !tabBarContainers.isEmpty {
            guard tabBarContainers.count == 1,
                  tabBarContainers[0].inboxItems.count == 1,
                  tabBarContainers[0].workbenchLinks.count == 1 else {
                return nil
            }
            let tabBar = tabBarContainers[0]
            let newButtons = tabBar.nav.buttons.matching(newPredicate).allElementsBoundByIndex.filter {
                shouldContinue() && hittable($0)
            }
            guard shouldContinue(), newButtons.count == 1 else { return nil }
            let candidate = newButtons[0]
            let candidateFrame = candidate.frame
            guard shouldContinue() else { return nil }
            let inboxFrame = tabBar.inboxItems[0].frame
            guard shouldContinue() else { return nil }
            let navFrame = tabBar.nav.frame
            guard shouldContinue() else { return nil }
            let barBounds = validFrame(navFrame) ? navFrame : web.frame
            guard shouldContinue(),
                  validFrame(candidateFrame), validFrame(inboxFrame),
                  isCenterTabPosition(candidateFrame, inboxFrame: inboxFrame, barBounds: barBounds) else {
                return nil
            }
            return candidate
        }

        // 2. Fallback only when WKWebView flattens `<nav>`: require unique hittable Inbox, exact
        // `Workbench` nav link, and unique hittable center `New` button all in the same bottom band.
        guard shouldContinue() else { return nil }
        let inboxLinks = web.links.matching(inboxPredicate).allElementsBoundByIndex.filter {
            shouldContinue() && hittable($0)
        }
        guard shouldContinue() else { return nil }
        let inboxItems = inboxLinks.isEmpty
            ? web.buttons.matching(inboxPredicate).allElementsBoundByIndex.filter {
                shouldContinue() && hittable($0)
            }
            : inboxLinks
        guard shouldContinue(), inboxItems.count == 1 else { return nil }
        let barFrame = inboxItems[0].frame
        guard shouldContinue(), validFrame(barFrame) else { return nil }
        let bandMinY = barFrame.minY - 24
        let bandMaxY = barFrame.maxY + 24

        let workbenchLinks = web.links.matching(workbenchPredicate)
            .allElementsBoundByIndex.filter { link in
                guard shouldContinue(), hittable(link), shouldContinue() else { return false }
                let frame = link.frame
                return shouldContinue() && validFrame(frame) && frame.midY >= bandMinY && frame.midY <= bandMaxY
            }
        guard shouldContinue(), workbenchLinks.count == 1 else { return nil }

        let candidates: [(button: XCUIElement, frame: CGRect)] = web.buttons.matching(newPredicate)
            .allElementsBoundByIndex.compactMap { button in
                guard shouldContinue(), hittable(button), shouldContinue() else { return nil }
                let frame = button.frame
                guard shouldContinue(),
                      validFrame(frame),
                      RehearsalInstancePredicates.isWithinTabVerticalBounds(
                          candidateMidY: Double(frame.midY),
                          inboxMinY: Double(barFrame.minY),
                          inboxMaxY: Double(barFrame.maxY)
                      ) else { return nil }
                return (button, frame)
            }
        guard shouldContinue(), candidates.count == 1 else { return nil }
        let candidate = candidates[0]
        let webFrame = web.frame
        guard shouldContinue(),
              isCenterTabPosition(candidate.frame, inboxFrame: barFrame, barBounds: webFrame) else {
            return nil
        }
        return candidate.button
    }

    private struct SendMessageProbeSnapshot {
        let sheetVisible: RehearsalTriState
        let chatBack: RehearsalTriState
        let composerEmpty: RehearsalTriState
        let markerCount: Int?
        let createFailed: RehearsalTriState
        let composerDiagnostic: RehearsalSendComposerDiagnostic?
    }

    /// Failure-only read-only diagnostic snapshot for `send_message` at the `+30` timeout boundary
    /// (invoked ONLY after the strict 30s wait has irrevocably timed out). Preserves the exact
    /// original 5-field sampling order and isolated `runDiagnosticObservation` guards; ONLY when
    /// those 5 reads resolve to `first_unmet=composer_cleared` does it perform deferred, isolated
    /// reads of `.value`, `.placeholderValue`, and `chatComposer` match counts on the SAME already-
    /// located element within the same shared 4s deadline (never altering earlier fields, never
    /// interacting, and never logging/storing raw AX strings). Note: sequential AX queries are not
    /// an atomic snapshot.
    /// Purely read-only layout-stability wait: returns once `box` reports two consecutive valid AX
    /// frames within `1pt` (0.4s apart) inside `seconds`, so async home cards finish shifting layout
    /// before tapping the composer.
    private func waitForStableComposerFrame(
        _ box: XCUIElement,
        within seconds: TimeInterval,
        baseline: Int
    ) -> CGRect? {
        let deadline = ProcessInfo.processInfo.systemUptime + seconds
        var previous: RehearsalInstancePredicates.GeometryRect?
        while ProcessInfo.processInfo.systemUptime < deadline && issueCount == baseline {
            let exists = box.exists
            guard issueCount == baseline else { return nil }
            if exists {
                let frame = box.frame
                guard issueCount == baseline else { return nil }
                if validFrame(frame) {
                    let current = RehearsalInstancePredicates.GeometryRect(
                        minX: Double(frame.minX),
                        minY: Double(frame.minY),
                        width: Double(frame.width),
                        height: Double(frame.height)
                    )
                    if RehearsalInstancePredicates.areFramesStable(previous, current) {
                        return frame
                    }
                    previous = current
                } else {
                    previous = nil
                }
            } else {
                previous = nil
            }
            let remaining = deadline - ProcessInfo.processInfo.systemUptime
            if remaining > 0 && issueCount == baseline {
                Thread.sleep(forTimeInterval: min(0.4, remaining))
            }
        }
        return nil
    }

    private struct HomeSendCoordinateFallbackResult {
        let button: XCUIElement?
        let buttonFrame: CGRect?
        let windowFrame: CGRect?
        let settled: RehearsalTriState
    }

    /// Strict, read-only wait (300ms consecutive reads, max `seconds` = 3.0s) for the Send button's
    /// AX frame to settle to identical 1pt integer coordinates after keyboard layout reflow
    /// (`KeyboardViewportLayoutController`). Returns the latest valid frame together with
    /// `.true` (settled), `.false` (changed throughout the window), or `.unknown` (no valid frame
    /// or aborted by a strict issue).
    private func waitForStableSendButtonFrame(
        _ button: XCUIElement,
        within seconds: TimeInterval = 3.0,
        baseline: Int
    ) -> (frame: CGRect?, settled: RehearsalTriState) {
        let deadline = ProcessInfo.processInfo.systemUptime + seconds
        var previousRect: RehearsalInstancePredicates.GeometryRect?
        var lastValidFrame: CGRect?
        while ProcessInfo.processInfo.systemUptime < deadline && issueCount == baseline {
            let exists = button.exists
            guard issueCount == baseline else { return (nil, .unknown) }
            if exists {
                let frame = button.frame
                guard issueCount == baseline else { return (nil, .unknown) }
                if validFrame(frame) {
                    lastValidFrame = frame
                    let currentRect = RehearsalInstancePredicates.GeometryRect(
                        minX: Double(frame.minX),
                        minY: Double(frame.minY),
                        width: Double(frame.width),
                        height: Double(frame.height)
                    )
                    if RehearsalInstancePredicates.areFramesEqualRounded(previousRect, currentRect) {
                        return (frame, .true)
                    }
                    previousRect = currentRect
                } else {
                    previousRect = nil
                }
            } else {
                previousRect = nil
            }
            let remaining = deadline - ProcessInfo.processInfo.systemUptime
            if remaining > 0 && issueCount == baseline {
                Thread.sleep(forTimeInterval: min(0.3, remaining))
            }
        }
        guard issueCount == baseline else { return (nil, .unknown) }
        if let lastValidFrame {
            return (lastValidFrame, .false)
        }
        return (nil, .unknown)
    }

    /// Strict, read-only (zero `XCTExpectFailure`) guard deciding whether `send_message`'s
    /// `home_composer` branch may perform ONE center-coordinate tap on the unique Send button
    /// after `tapSendOnce` timed out. Waits up to 3.0s (300ms consecutive reads) for the Send
    /// button frame to settle after keyboard appearance before validating `allowsSendCoordinateFallback`.
    /// Always returns the observed `buttonFrame`, `windowFrame`, and `settled` state for closed
    /// diagnostics even when the guard rejects the coordinate tap.
    private func evaluateStrictHomeSendCoordinateFallback(
        in sendRoot: XCUIElement,
        web: XCUIElement,
        app: XCUIApplication,
        baseline: Int
    ) -> HomeSendCoordinateFallbackResult {
        func readWindowFrame() -> CGRect? {
            let windows = app.windows.allElementsBoundByIndex
            guard issueCount == baseline else { return nil }
            for win in windows.prefix(9) {
                let rect = win.frame
                guard issueCount == baseline else { return nil }
                if validFrame(rect) {
                    return rect
                }
            }
            let appRect = app.frame
            guard issueCount == baseline else { return nil }
            return validFrame(appRect) ? appRect : nil
        }

        guard issueCount == baseline else {
            return HomeSendCoordinateFallbackResult(button: nil, buttonFrame: nil, windowFrame: nil, settled: .unknown)
        }
        let candidates = sendRoot.buttons.matching(RehearsalInstancePredicates.sendButtonLabel).allElementsBoundByIndex
        guard issueCount == baseline, candidates.count == 1 else {
            return HomeSendCoordinateFallbackResult(button: nil, buttonFrame: nil, windowFrame: readWindowFrame(), settled: .unknown)
        }
        let button = candidates[0]
        let isExists = button.exists
        guard issueCount == baseline, isExists else {
            return HomeSendCoordinateFallbackResult(button: nil, buttonFrame: nil, windowFrame: readWindowFrame(), settled: .unknown)
        }
        let settledRead = waitForStableSendButtonFrame(button, within: 3.0, baseline: baseline)
        guard issueCount == baseline else {
            return HomeSendCoordinateFallbackResult(button: nil, buttonFrame: nil, windowFrame: nil, settled: .unknown)
        }
        let refFrame = readWindowFrame()
        guard issueCount == baseline else {
            return HomeSendCoordinateFallbackResult(button: nil, buttonFrame: settledRead.frame, windowFrame: nil, settled: settledRead.settled)
        }
        func reject() -> HomeSendCoordinateFallbackResult {
            HomeSendCoordinateFallbackResult(
                button: nil,
                buttonFrame: settledRead.frame,
                windowFrame: refFrame,
                settled: settledRead.settled
            )
        }

        let isHittable = button.isHittable
        guard issueCount == baseline, !isHittable else { return reject() }
        let isEnabled = button.isEnabled
        guard issueCount == baseline, isEnabled else { return reject() }
        guard let buttonFrame = settledRead.frame, let ref = refFrame else { return reject() }

        let inWindow = RehearsalAccountAndDataDiagnostic.frameIntersectsWindow(
            elementMinX: Double(buttonFrame.origin.x),
            elementMinY: Double(buttonFrame.origin.y),
            elementWidth: Double(buttonFrame.size.width),
            elementHeight: Double(buttonFrame.size.height),
            windowMinX: Double(ref.origin.x),
            windowMinY: Double(ref.origin.y),
            windowWidth: Double(ref.size.width),
            windowHeight: Double(ref.size.height)
        )
        guard inWindow == .true else { return reject() }

        let rawWebFrame = web.frame
        guard issueCount == baseline, validFrame(rawWebFrame) else { return reject() }
        let inViewport = RehearsalSendNotHittableDiagnostic.frameContainedInViewport(
            elementMinX: Double(buttonFrame.origin.x),
            elementMinY: Double(buttonFrame.origin.y),
            elementWidth: Double(buttonFrame.size.width),
            elementHeight: Double(buttonFrame.size.height),
            viewportMinX: Double(rawWebFrame.origin.x),
            viewportMinY: Double(rawWebFrame.origin.y),
            viewportWidth: Double(rawWebFrame.size.width),
            viewportHeight: Double(rawWebFrame.size.height)
        )
        guard inViewport == .true else { return reject() }

        let keyboardUp = app.keyboards.firstMatch.exists
        guard issueCount == baseline else { return reject() }
        var validKbFrame: CGRect?
        if keyboardUp {
            let kbFrame = app.keyboards.firstMatch.frame
            guard issueCount == baseline, validFrame(kbFrame) else { return reject() }
            validKbFrame = kbFrame
        }
        let coveredByKeyboard = RehearsalSendNotHittableDiagnostic.isCoveredByKeyboard(
            elementMinX: Double(buttonFrame.origin.x),
            elementMinY: Double(buttonFrame.origin.y),
            elementWidth: Double(buttonFrame.size.width),
            elementHeight: Double(buttonFrame.size.height),
            keyboardUp: keyboardUp ? .true : .false,
            keyboardMinX: validKbFrame.map { Double($0.origin.x) },
            keyboardMinY: validKbFrame.map { Double($0.origin.y) },
            keyboardWidth: validKbFrame.map { Double($0.size.width) },
            keyboardHeight: validKbFrame.map { Double($0.size.height) },
            viewportMinY: Double(rawWebFrame.origin.y),
            viewportHeight: Double(rawWebFrame.size.height),
            windowMinY: Double(ref.origin.y),
            windowHeight: Double(ref.size.height)
        )
        guard coveredByKeyboard == .false else { return reject() }

        let tabBarCandidates: [XCUIElement] = [
            web.links.matching(RehearsalInstancePredicates.inboxTabLabel).firstMatch,
            web.buttons.matching(RehearsalInstancePredicates.inboxTabLabel).firstMatch,
            web.links.matching(RehearsalInstancePredicates.workbenchNavLabel).firstMatch,
            web.links.matching(RehearsalInstancePredicates.appsNavLabel).firstMatch,
            web.buttons.matching(RehearsalInstancePredicates.appsNavLabel).firstMatch,
        ]
        var anyTabBarExists = false
        var tabBarFrames: [CGRect] = []
        for item in tabBarCandidates {
            let itemExists = item.exists
            guard issueCount == baseline else { return reject() }
            if itemExists {
                anyTabBarExists = true
                let rect = item.frame
                guard issueCount == baseline, validFrame(rect) else { return reject() }
                tabBarFrames.append(rect)
            }
        }
        let coveredByTabbar: RehearsalTriState
        if !anyTabBarExists {
            coveredByTabbar = .false
        } else if let minY = tabBarFrames.map({ (rect: CGRect) -> Double in Double(rect.minY) }).min(),
                  let maxY = tabBarFrames.map({ (rect: CGRect) -> Double in Double(rect.maxY) }).max()
        {
            coveredByTabbar = RehearsalSendNotHittableDiagnostic.framesIntersect(
                ax: Double(buttonFrame.origin.x), ay: Double(buttonFrame.origin.y),
                aw: Double(buttonFrame.size.width), ah: Double(buttonFrame.size.height),
                bx: Double(ref.minX), by: minY,
                bw: Double(ref.width), bh: maxY - minY
            )
        } else {
            return reject()
        }
        guard coveredByTabbar == .false else { return reject() }

        let cardMarkers: [XCUIElement] = [
            web.staticTexts.matching(RehearsalInstancePredicates.homeSetupTitleLabel).firstMatch,
            web.staticTexts.matching(RehearsalInstancePredicates.homeTipsRegionLabel).firstMatch,
            web.buttons.matching(RehearsalInstancePredicates.homeTipsHideLabel).firstMatch,
            web.otherElements.matching(RehearsalInstancePredicates.homeTipsRegionLabel).firstMatch,
        ]
        var homeCardsPresent = false
        var cardFrames: [CGRect] = []
        for marker in cardMarkers {
            let markerExists = marker.exists
            guard issueCount == baseline else { return reject() }
            if markerExists {
                homeCardsPresent = true
                let rect = marker.frame
                guard issueCount == baseline, validFrame(rect) else { return reject() }
                cardFrames.append(rect)
            }
        }
        let coveredByCards: RehearsalTriState
        if !homeCardsPresent {
            coveredByCards = .false
        } else if !cardFrames.isEmpty {
            let anyCardHit = cardFrames.contains { (cardRect: CGRect) -> Bool in
                RehearsalSendNotHittableDiagnostic.framesIntersect(
                    ax: Double(buttonFrame.origin.x), ay: Double(buttonFrame.origin.y),
                    aw: Double(buttonFrame.size.width), ah: Double(buttonFrame.size.height),
                    bx: Double(cardRect.origin.x), by: Double(cardRect.origin.y),
                    bw: Double(cardRect.size.width), bh: Double(cardRect.size.height)
                ) != .false
            }
            coveredByCards = anyCardHit ? .true : .false
        } else {
            return reject()
        }
        guard coveredByCards == .false else { return reject() }

        let scrollNeeded = RehearsalSendNotHittableDiagnostic.frameScrollNeeded(
            elementMinY: Double(buttonFrame.origin.y),
            elementHeight: Double(buttonFrame.size.height),
            windowMinY: Double(ref.origin.y),
            windowHeight: Double(ref.size.height)
        )
        let diag = RehearsalSendNotHittableDiagnostic(
            stage: .sendTap,
            exists: .true,
            hittable: .false,
            enabled: .true,
            inWindow: inWindow,
            inViewport: inViewport,
            keyboardUp: keyboardUp ? .true : .false,
            coveredByKeyboard: coveredByKeyboard,
            coveredByTabbar: coveredByTabbar,
            coveredByCards: coveredByCards,
            composerCount: .unknown,
            homeCardsPresent: homeCardsPresent ? .true : .false,
            scrollNeeded: scrollNeeded
        )
        guard issueCount == baseline, diag.allowsSendCoordinateFallback else { return reject() }
        return HomeSendCoordinateFallbackResult(
            button: button,
            buttonFrame: buttonFrame,
            windowFrame: ref,
            settled: settledRead.settled
        )
    }

    /// Post-failure isolated read-only diagnostic snapshot for `step=send_message result=failed
    /// detail=not_hittable`, mirroring `observeFailedAccountAndData`'s bounded 5s provenance model.
    /// Runs ONLY after `not_hittable` is locked; never alters the step outcome, never interacts,
    /// and never logs raw text or coordinates.
    private func observeFailedSendNotHittable(
        stage: RehearsalSendNotHittableStage,
        entry: RehearsalConversationEntry?,
        targetElement: XCUIElement?,
        sendRoot: XCUIElement,
        web: XCUIElement,
        app: XCUIApplication
    ) -> RehearsalSendNotHittableDiagnostic {
        let snapshotEntryIssues = issueCount
        let deadline = ProcessInfo.processInfo.systemUptime + 5

        func probeValue<T>(
            reason: String,
            _ read: (IssueFlag, () -> Bool) -> T?
        ) -> (value: T?, reason: RehearsalAccountFieldReason) {
            let startNow = ProcessInfo.processInfo.systemUptime
            if let skipReason = RehearsalAccountAndDataDiagnostic.classifyPreProbeSkip(
                outerIssueCount: issueCount,
                snapshotEntryIssues: snapshotEntryIssues,
                now: startNow,
                deadline: deadline
            ) {
                return (nil, skipReason)
            }
            var sawBudgetExpiry = false
            let obs = runDiagnosticObservation(reason: reason, fallback: Optional<T>.none) { (flag: IssueFlag) -> T? in
                func canContinue() -> Bool {
                    if flag.raised { return false }
                    if issueCount != snapshotEntryIssues { return false }
                    if ProcessInfo.processInfo.systemUptime >= deadline {
                        sawBudgetExpiry = true
                        return false
                    }
                    return true
                }
                guard canContinue() else { return nil }
                let value = read(flag, canContinue)
                guard canContinue() else { return nil }
                return value
            }
            let endNow = ProcessInfo.processInfo.systemUptime
            let timedOut = sawBudgetExpiry || endNow >= deadline
            let outcomeReason = RehearsalAccountAndDataDiagnostic.classifyPostProbeOutcome(
                hadDiagnosticIssue: obs.hadIssue,
                outerIssueCount: issueCount,
                snapshotEntryIssues: snapshotEntryIssues,
                timedOut: timedOut
            )
            if outcomeReason != .known {
                return (nil, outcomeReason)
            }
            guard let confirmed = obs.value else {
                return (nil, .queryError)
            }
            return (confirmed, .known)
        }

        func guardedTriState(
            reason: String,
            _ read: (IssueFlag, () -> Bool) -> Bool?
        ) -> (value: RehearsalTriState, reason: RehearsalAccountFieldReason) {
            let probe = probeValue(reason: reason, read)
            guard let boolVal = probe.value else {
                return (.unknown, probe.reason)
            }
            return (boolVal ? .true : .false, .known)
        }

        let composerPredicate = (entry == .plusSheet)
            ? RehearsalInstancePredicates.newSessionComposer
            : RehearsalInstancePredicates.homeComposer

        let resolvedTarget: XCUIElement
        if stage == .sendTap {
            resolvedTarget = sendRoot.buttons.matching(RehearsalInstancePredicates.sendButtonLabel).firstMatch
        } else if let targetElement {
            resolvedTarget = targetElement
        } else {
            let tvFirst = web.textViews.matching(composerPredicate).firstMatch
            let tvExistsProbe = guardedTriState(reason: "send_message not_hittable composer textView lookup") { _, _ -> Bool? in
                tvFirst.exists
            }
            resolvedTarget = tvExistsProbe.value == .true
                ? tvFirst
                : web.textFields.matching(composerPredicate).firstMatch
        }

        let existsProbe = guardedTriState(reason: "send_message not_hittable target exists probe") { _, _ -> Bool? in
            resolvedTarget.exists
        }
        let hittableProbe = guardedTriState(reason: "send_message not_hittable target hittable probe") { _, _ -> Bool? in
            resolvedTarget.isHittable
        }
        let enabledProbe = guardedTriState(reason: "send_message not_hittable target enabled probe") { _, _ -> Bool? in
            resolvedTarget.isEnabled
        }

        let targetFrame: CGRect?
        let targetFrameReason: RehearsalAccountFieldReason
        if existsProbe.value == .false {
            targetFrame = nil
            targetFrameReason = .notAttempted
        } else {
            let rawFrameProbe = probeValue(reason: "send_message not_hittable target frame probe") { _, _ -> CGRect? in
                resolvedTarget.frame
            }
            if let rect = rawFrameProbe.value {
                if validFrame(rect) {
                    targetFrame = rect
                    targetFrameReason = .known
                } else {
                    targetFrame = nil
                    targetFrameReason = .queryError
                }
            } else {
                targetFrame = nil
                targetFrameReason = rawFrameProbe.reason
            }
        }

        let winFrameProbe = probeValue(
            reason: "send_message not_hittable window frame probe"
        ) { _, canContinue -> CGRect? in
            let windows = app.windows.allElementsBoundByIndex
            guard canContinue() else { return nil }
            for win in windows.prefix(9) {
                guard canContinue() else { return nil }
                let rect = win.frame
                guard canContinue() else { return nil }
                if self.validFrame(rect) { return rect }
            }
            let appRect = app.frame
            guard canContinue() else { return nil }
            return self.validFrame(appRect) ? appRect : nil
        }
        let refFrame: CGRect? = winFrameProbe.value
        let refFrameReason: RehearsalAccountFieldReason = refFrame != nil ? .known : winFrameProbe.reason

        let inWindow: RehearsalTriState
        let scrollNeeded: RehearsalTriState
        if let el = targetFrame, let ref = refFrame {
            inWindow = RehearsalAccountAndDataDiagnostic.frameIntersectsWindow(
                elementMinX: Double(el.origin.x),
                elementMinY: Double(el.origin.y),
                elementWidth: Double(el.size.width),
                elementHeight: Double(el.size.height),
                windowMinX: Double(ref.origin.x),
                windowMinY: Double(ref.origin.y),
                windowWidth: Double(ref.size.width),
                windowHeight: Double(ref.size.height)
            )
            scrollNeeded = RehearsalSendNotHittableDiagnostic.frameScrollNeeded(
                elementMinY: Double(el.origin.y),
                elementHeight: Double(el.size.height),
                windowMinY: Double(ref.origin.y),
                windowHeight: Double(ref.size.height)
            )
        } else {
            inWindow = .unknown
            scrollNeeded = .unknown
        }
        let inWindowReason = RehearsalSendNotHittableDiagnostic.deriveDerivedReason(
            value: inWindow,
            primaryReason: targetFrameReason,
            secondaryReason: refFrameReason
        )
        let scrollNeededReason = RehearsalSendNotHittableDiagnostic.deriveDerivedReason(
            value: scrollNeeded,
            primaryReason: targetFrameReason,
            secondaryReason: refFrameReason
        )

        let webFrameProbe = probeValue(
            reason: "send_message not_hittable webview frame probe"
        ) { _, _ -> CGRect? in
            let rect = web.frame
            return self.validFrame(rect) ? rect : nil
        }
        let webFrame: CGRect? = webFrameProbe.value
        let webFrameReason: RehearsalAccountFieldReason = webFrame != nil ? .known : webFrameProbe.reason

        let inViewport: RehearsalTriState
        if let el = targetFrame, let vp = webFrame {
            inViewport = RehearsalSendNotHittableDiagnostic.frameContainedInViewport(
                elementMinX: Double(el.origin.x),
                elementMinY: Double(el.origin.y),
                elementWidth: Double(el.size.width),
                elementHeight: Double(el.size.height),
                viewportMinX: Double(vp.origin.x),
                viewportMinY: Double(vp.origin.y),
                viewportWidth: Double(vp.size.width),
                viewportHeight: Double(vp.size.height)
            )
        } else {
            inViewport = .unknown
        }
        let inViewportReason = RehearsalSendNotHittableDiagnostic.deriveDerivedReason(
            value: inViewport,
            primaryReason: targetFrameReason,
            secondaryReason: webFrameReason
        )

        let keyboardUpProbe = guardedTriState(reason: "send_message not_hittable keyboard exists probe") { _, _ -> Bool? in
            app.keyboards.firstMatch.exists
        }
        let kbFrameProbe: (value: CGRect?, reason: RehearsalAccountFieldReason)
        if keyboardUpProbe.value == .true {
            kbFrameProbe = probeValue(reason: "send_message not_hittable keyboard frame probe") { _, _ -> CGRect? in
                let rect = app.keyboards.firstMatch.frame
                return self.validFrame(rect) ? rect : nil
            }
        } else {
            kbFrameProbe = (nil, .notAttempted)
        }
        let coveredByKeyboard: RehearsalTriState
        if let el = targetFrame {
            coveredByKeyboard = RehearsalSendNotHittableDiagnostic.isCoveredByKeyboard(
                elementMinX: Double(el.origin.x),
                elementMinY: Double(el.origin.y),
                elementWidth: Double(el.size.width),
                elementHeight: Double(el.size.height),
                keyboardUp: keyboardUpProbe.value,
                keyboardMinX: kbFrameProbe.value.map { Double($0.origin.x) },
                keyboardMinY: kbFrameProbe.value.map { Double($0.origin.y) },
                keyboardWidth: kbFrameProbe.value.map { Double($0.size.width) },
                keyboardHeight: kbFrameProbe.value.map { Double($0.size.height) },
                viewportMinY: webFrame.map { Double($0.origin.y) },
                viewportHeight: webFrame.map { Double($0.size.height) },
                windowMinY: refFrame.map { Double($0.origin.y) },
                windowHeight: refFrame.map { Double($0.size.height) }
            )
        } else if keyboardUpProbe.value == .false {
            coveredByKeyboard = .false
        } else {
            coveredByKeyboard = .unknown
        }
        let coveredByKeyboardReason: RehearsalAccountFieldReason
        if coveredByKeyboard != .unknown {
            coveredByKeyboardReason = .known
        } else if keyboardUpProbe.value == .unknown {
            coveredByKeyboardReason = keyboardUpProbe.reason
        } else {
            let secondaryReason: RehearsalAccountFieldReason = kbFrameProbe.reason != .known
                ? kbFrameProbe.reason
                : webFrameReason
            coveredByKeyboardReason = RehearsalSendNotHittableDiagnostic.deriveDerivedReason(
                value: .unknown,
                primaryReason: targetFrameReason,
                secondaryReason: secondaryReason
            )
        }

        let tabBarProbe = probeValue(
            reason: "send_message not_hittable tabbar band probe"
        ) { _, canContinue -> (anyExists: Bool, allValid: Bool, frames: [CGRect])? in
            let candidates: [XCUIElement] = [
                web.links.matching(RehearsalInstancePredicates.inboxTabLabel).firstMatch,
                web.buttons.matching(RehearsalInstancePredicates.inboxTabLabel).firstMatch,
                web.links.matching(RehearsalInstancePredicates.workbenchNavLabel).firstMatch,
                web.links.matching(RehearsalInstancePredicates.appsNavLabel).firstMatch,
                web.buttons.matching(RehearsalInstancePredicates.appsNavLabel).firstMatch,
            ]
            var anyExists = false
            var allValid = true
            var frames: [CGRect] = []
            for item in candidates {
                guard canContinue() else { return nil }
                if item.exists {
                    anyExists = true
                    guard canContinue() else { return nil }
                    let rect = item.frame
                    guard canContinue() else { return nil }
                    if self.validFrame(rect) {
                        frames.append(rect)
                    } else {
                        allValid = false
                    }
                }
            }
            return (anyExists, allValid, frames)
        }
        let coveredByTabbar: RehearsalTriState
        let coveredByTabbarReason: RehearsalAccountFieldReason
        if let bar = tabBarProbe.value {
            if !bar.anyExists {
                coveredByTabbar = .false
                coveredByTabbarReason = .known
            } else if let el = targetFrame,
                      bar.allValid,
                      let minY = bar.frames.map({ (rect: CGRect) -> Double in Double(rect.minY) }).min(),
                      let maxY = bar.frames.map({ (rect: CGRect) -> Double in Double(rect.maxY) }).max() {
                let bandMinX = refFrame.map { (rect: CGRect) -> Double in Double(rect.minX) }
                    ?? bar.frames.map({ (rect: CGRect) -> Double in Double(rect.minX) }).min()
                    ?? 0.0
                let bandMaxX = refFrame.map { (rect: CGRect) -> Double in Double(rect.maxX) }
                    ?? bar.frames.map({ (rect: CGRect) -> Double in Double(rect.maxX) }).max()
                    ?? 0.0
                coveredByTabbar = RehearsalSendNotHittableDiagnostic.framesIntersect(
                    ax: Double(el.origin.x), ay: Double(el.origin.y), aw: Double(el.size.width), ah: Double(el.size.height),
                    bx: bandMinX, by: minY, bw: bandMaxX - bandMinX, bh: maxY - minY
                )
                coveredByTabbarReason = coveredByTabbar == .unknown ? .queryError : .known
            } else {
                coveredByTabbar = .unknown
                coveredByTabbarReason = RehearsalSendNotHittableDiagnostic.deriveDerivedReason(
                    value: .unknown,
                    primaryReason: targetFrameReason,
                    secondaryReason: .queryError
                )
            }
        } else {
            coveredByTabbar = .unknown
            coveredByTabbarReason = tabBarProbe.reason
        }

        let cardsProbe = probeValue(
            reason: "send_message not_hittable home cards probe"
        ) { _, canContinue -> (present: Bool, allValid: Bool, frames: [CGRect])? in
            let cardMarkers: [XCUIElement] = [
                web.staticTexts.matching(RehearsalInstancePredicates.homeSetupTitleLabel).firstMatch,
                web.staticTexts.matching(RehearsalInstancePredicates.homeTipsRegionLabel).firstMatch,
                web.buttons.matching(RehearsalInstancePredicates.homeTipsHideLabel).firstMatch,
                web.otherElements.matching(RehearsalInstancePredicates.homeTipsRegionLabel).firstMatch,
            ]
            var present = false
            var allValid = true
            var frames: [CGRect] = []
            for marker in cardMarkers {
                guard canContinue() else { return nil }
                if marker.exists {
                    present = true
                    guard canContinue() else { return nil }
                    let rect = marker.frame
                    guard canContinue() else { return nil }
                    if self.validFrame(rect) {
                        frames.append(rect)
                    } else {
                        allValid = false
                    }
                }
            }
            return (present, allValid, frames)
        }
        let homeCardsPresent: RehearsalTriState
        let homeCardsPresentReason: RehearsalAccountFieldReason
        let coveredByCards: RehearsalTriState
        let coveredByCardsReason: RehearsalAccountFieldReason
        if let cards = cardsProbe.value {
            homeCardsPresent = cards.present ? .true : .false
            homeCardsPresentReason = .known
            if !cards.present {
                coveredByCards = .false
                coveredByCardsReason = .known
            } else if let el = targetFrame, cards.allValid, !cards.frames.isEmpty {
                let anyHit = cards.frames.contains { (cardRect: CGRect) -> Bool in
                    RehearsalSendNotHittableDiagnostic.framesIntersect(
                        ax: Double(el.origin.x), ay: Double(el.origin.y), aw: Double(el.size.width), ah: Double(el.size.height),
                        bx: Double(cardRect.origin.x), by: Double(cardRect.origin.y), bw: Double(cardRect.size.width), bh: Double(cardRect.size.height)
                    ) == .true
                }
                coveredByCards = anyHit ? .true : .false
                coveredByCardsReason = .known
            } else {
                coveredByCards = .unknown
                coveredByCardsReason = RehearsalSendNotHittableDiagnostic.deriveDerivedReason(
                    value: .unknown,
                    primaryReason: targetFrameReason,
                    secondaryReason: .queryError
                )
            }
        } else {
            homeCardsPresent = .unknown
            homeCardsPresentReason = cardsProbe.reason
            coveredByCards = .unknown
            coveredByCardsReason = cardsProbe.reason
        }

        let composerCountProbe = probeValue(
            reason: "send_message not_hittable composer count probe"
        ) { _, canContinue -> Int? in
            let tvMatches = web.textViews.matching(composerPredicate).allElementsBoundByIndex
            guard canContinue() else { return nil }
            var total = 0
            for item in tvMatches {
                guard canContinue() else { return nil }
                if item.exists { total += 1 }
            }
            let tfMatches = web.textFields.matching(composerPredicate).allElementsBoundByIndex
            guard canContinue() else { return nil }
            for item in tfMatches {
                guard canContinue() else { return nil }
                if item.exists { total += 1 }
            }
            return total
        }
        let composerCount = RehearsalSendComposerCount.classify(composerCountProbe.value)
        let composerCountReason: RehearsalAccountFieldReason = composerCount == .unknown ? composerCountProbe.reason : .known

        return RehearsalSendNotHittableDiagnostic(
            stage: stage,
            exists: existsProbe.value,
            hittable: hittableProbe.value,
            enabled: enabledProbe.value,
            inWindow: inWindow,
            inViewport: inViewport,
            keyboardUp: keyboardUpProbe.value,
            coveredByKeyboard: coveredByKeyboard,
            coveredByTabbar: coveredByTabbar,
            coveredByCards: coveredByCards,
            composerCount: composerCount,
            homeCardsPresent: homeCardsPresent,
            scrollNeeded: scrollNeeded,
            unknownReasons: RehearsalSendNotHittableUnknownReasons(
                exists: existsProbe.reason,
                hittable: hittableProbe.reason,
                enabled: enabledProbe.reason,
                inWindow: inWindowReason,
                inViewport: inViewportReason,
                keyboardUp: keyboardUpProbe.reason,
                coveredByKeyboard: coveredByKeyboardReason,
                coveredByTabbar: coveredByTabbarReason,
                coveredByCards: coveredByCardsReason,
                composerCount: composerCountReason,
                homeCardsPresent: homeCardsPresentReason,
                scrollNeeded: scrollNeededReason
            )
        )
    }

    private func probeSendMessageSnapshot(
        in web: XCUIElement,
        draft: String,
        marker: String,
        budgetSeconds: TimeInterval
    ) -> SendMessageProbeSnapshot {
        let deadline = ProcessInfo.processInfo.systemUptime + budgetSeconds
        let reason = "send_message post-timeout read-only observation is diagnostic only"

        func probeTriState(_ body: (@escaping () -> Bool) -> RehearsalTriState) -> RehearsalTriState {
            guard ProcessInfo.processInfo.systemUptime < deadline else { return .unknown }
            let read = runDiagnosticObservation(reason: reason, fallback: RehearsalTriState.unknown) { flag in
                let active: () -> Bool = {
                    !flag.raised && ProcessInfo.processInfo.systemUptime < deadline
                }
                guard active(), web.exists, active() else { return .unknown }
                let value = body(active)
                return active() ? value : .unknown
            }
            return read.hadIssue ? .unknown : read.value
        }

        let createFailed = probeTriState { _ in
            text(matching: RehearsalInstancePredicates.newSessionCreateFailedLabel, in: web).exists ? .true : .false
        }
        let sheetVisible = probeTriState { active in
            isNewSessionSheetVisible(in: web, shouldContinue: active) ? .true : .false
        }
        let chatBack = probeTriState { _ in
            web.buttons.matching(RehearsalInstancePredicates.chatBackLabel).firstMatch.exists ? .true : .false
        }

        var locatedComposer: (element: XCUIElement, kind: RehearsalComposerMatchKind)?
        let composerEmpty = probeTriState { active in
            let predicate = RehearsalInstancePredicates.chatComposer
            let candidates: [(element: XCUIElement, kind: RehearsalComposerMatchKind)] = [
                (web.textViews.matching(predicate).firstMatch, .textView),
                (web.textFields.matching(predicate).firstMatch, .textField),
            ]
            var matched: (element: XCUIElement, kind: RehearsalComposerMatchKind)?
            for candidate in candidates {
                guard active() else { return .unknown }
                if candidate.element.exists {
                    guard active() else { return .unknown }
                    matched = candidate
                    break
                }
            }
            guard let matched, active() else { return .unknown }
            let raw = matched.element.value
            guard active() else { return .unknown }
            let emptyBy = RehearsalInstancePredicates.classifySendComposerEmpty(
                rawValue: raw,
                readAXPlaceholder: {
                    guard active() else { return nil }
                    return matched.element.placeholderValue
                }
            )
            guard active() else { return .unknown }
            locatedComposer = matched
            return emptyBy.isEmpty ? .true : .false
        }

        let markerRead: Int?
        if ProcessInfo.processInfo.systemUptime < deadline {
            let read = runDiagnosticObservation(reason: reason, fallback: Optional<Int>.none) { flag in
                let active: () -> Bool = {
                    !flag.raised && ProcessInfo.processInfo.systemUptime < deadline
                }
                guard active(), web.exists, active() else { return nil }
                let count = markerCount(marker, in: web)
                guard active() else { return nil }
                return RehearsalRecordFormatter.clampSendMarkerCount(count)
            }
            markerRead = read.hadIssue ? nil : read.value
        } else {
            markerRead = nil
        }

        let traceGate = RehearsalSendMessageDiagnostic.classifyTraceGate(
            createFailed: createFailed,
            sheetVisible: sheetVisible,
            chatBack: chatBack,
            composerEmpty: composerEmpty,
            markerCount: markerRead
        )

        let composerDiag: RehearsalSendComposerDiagnostic?
        if traceGate == .composerCleared {
            if let located = locatedComposer {
                composerDiag = probeLocatedComposerDetail(
                    located.element,
                    locatedKind: located.kind,
                    in: web,
                    draft: draft,
                    marker: marker,
                    deadline: deadline,
                    reason: reason
                )
            } else {
                composerDiag = .allUnknown
            }
        } else {
            composerDiag = nil
        }

        return SendMessageProbeSnapshot(
            sheetVisible: sheetVisible,
            chatBack: chatBack,
            composerEmpty: composerEmpty,
            markerCount: markerRead,
            createFailed: createFailed,
            composerDiagnostic: composerDiag
        )
    }

    /// Deferred isolated reads of `.value`, `.placeholderValue`, and `chatComposer` match counts
    /// for the already-located composer element on `first_unmet=composer_cleared`. Each read runs
    /// in its own `runDiagnosticObservation` under the shared 4s `deadline`; failures degrade only
    /// that read to `unknown` (or omit `composer_match_kind`) without touching earlier fields.
    private func probeLocatedComposerDetail(
        _ box: XCUIElement,
        locatedKind: RehearsalComposerMatchKind,
        in web: XCUIElement,
        draft: String,
        marker: String,
        deadline: TimeInterval,
        reason: String
    ) -> RehearsalSendComposerDiagnostic {
        struct ValueProbe {
            let succeeded: Bool
            let stringValue: String?
            let hasNonTextValue: Bool
        }
        let valueProbe: ValueProbe
        if ProcessInfo.processInfo.systemUptime < deadline {
            let read = runDiagnosticObservation(
                reason: reason,
                fallback: ValueProbe(succeeded: false, stringValue: nil, hasNonTextValue: false)
            ) { flag in
                let active: () -> Bool = {
                    !flag.raised && ProcessInfo.processInfo.systemUptime < deadline
                }
                guard active() else {
                    return ValueProbe(succeeded: false, stringValue: nil, hasNonTextValue: false)
                }
                let raw = box.value
                guard active() else {
                    return ValueProbe(succeeded: false, stringValue: nil, hasNonTextValue: false)
                }
                if raw == nil {
                    return ValueProbe(succeeded: true, stringValue: nil, hasNonTextValue: false)
                }
                if let str = raw as? String {
                    return ValueProbe(succeeded: true, stringValue: str, hasNonTextValue: false)
                }
                return ValueProbe(succeeded: true, stringValue: nil, hasNonTextValue: true)
            }
            valueProbe = read.hadIssue
                ? ValueProbe(succeeded: false, stringValue: nil, hasNonTextValue: false)
                : read.value
        } else {
            valueProbe = ValueProbe(succeeded: false, stringValue: nil, hasNonTextValue: false)
        }

        struct PlaceholderProbe {
            let succeeded: Bool
            let value: String?
        }
        let placeholderProbe: PlaceholderProbe
        if ProcessInfo.processInfo.systemUptime < deadline {
            let read = runDiagnosticObservation(
                reason: reason,
                fallback: PlaceholderProbe(succeeded: false, value: nil)
            ) { flag in
                let active: () -> Bool = {
                    !flag.raised && ProcessInfo.processInfo.systemUptime < deadline
                }
                guard active() else { return PlaceholderProbe(succeeded: false, value: nil) }
                let ph = box.placeholderValue
                guard active() else { return PlaceholderProbe(succeeded: false, value: nil) }
                return PlaceholderProbe(succeeded: true, value: ph)
            }
            placeholderProbe = read.hadIssue
                ? PlaceholderProbe(succeeded: false, value: nil)
                : read.value
        } else {
            placeholderProbe = PlaceholderProbe(succeeded: false, value: nil)
        }

        let matchKind: RehearsalComposerMatchKind?
        if ProcessInfo.processInfo.systemUptime < deadline {
            let read = runDiagnosticObservation(
                reason: reason,
                fallback: Optional<RehearsalComposerMatchKind>.none
            ) { flag in
                let active: () -> Bool = {
                    !flag.raised && ProcessInfo.processInfo.systemUptime < deadline
                }
                guard active(), web.exists, active() else { return nil }
                let predicate = RehearsalInstancePredicates.chatComposer
                let tvCount = web.textViews.matching(predicate).count
                guard active() else { return nil }
                let tfCount = web.textFields.matching(predicate).count
                guard active() else { return nil }
                return RehearsalSendComposerDiagnostic.classifyMatchKind(
                    textViewCount: tvCount,
                    textFieldCount: tfCount,
                    locatedKind: locatedKind
                )
            }
            matchKind = read.hadIssue ? nil : read.value
        } else {
            matchKind = nil
        }

        return RehearsalSendComposerDiagnostic.evaluate(
            valueReadSucceeded: valueProbe.succeeded,
            stringValue: valueProbe.stringValue,
            hasNonTextValue: valueProbe.hasNonTextValue,
            placeholderReadSucceeded: placeholderProbe.succeeded,
            axPlaceholder: placeholderProbe.value,
            draft: draft,
            marker: marker,
            matchesKnownChatPlaceholderText: RehearsalInstancePredicates.matchesKnownChatComposerPlaceholder,
            containsCaseInsensitive: RehearsalInstancePredicates.stringContainsCaseInsensitive,
            isWhitespaceOrZeroWidthOnly: RehearsalInstancePredicates.isWhitespaceOrZeroWidthOnly,
            matchKind: matchKind
        )
    }

    private func chatComposer(in web: XCUIElement, shouldContinue: () -> Bool = { true }) -> XCUIElement? {
        matchingComposer(RehearsalInstancePredicates.chatComposer, in: web, shouldContinue: shouldContinue)
    }

    private func workbenchComposer(in web: XCUIElement, shouldContinue: () -> Bool = { true }) -> XCUIElement? {
        if let chat = chatComposer(in: web, shouldContinue: shouldContinue) { return chat }
        guard shouldContinue() else { return nil }
        return matchingComposer(RehearsalInstancePredicates.homeComposer, in: web, shouldContinue: shouldContinue)
    }

    private func matchingComposer(
        _ predicate: NSPredicate,
        in web: XCUIElement,
        shouldContinue: () -> Bool = { true }
    ) -> XCUIElement? {
        for candidate in [web.textViews.matching(predicate).firstMatch, web.textFields.matching(predicate).firstMatch] {
            guard shouldContinue() else { return nil }
            if candidate.exists {
                return shouldContinue() ? candidate : nil
            }
        }
        return nil
    }

    private func tapSendOnce(in root: XCUIElement, within seconds: TimeInterval, baseline: Int? = nil) -> Bool {
        let expected = baseline ?? issueCount
        guard issueCount == expected else { return false }
        let sends = root.buttons.matching(RehearsalInstancePredicates.sendButtonLabel)
        return awaitCondition(seconds, abort: { self.issueCount != expected }) {
            guard self.issueCount == expected else { return false }
            let candidates = sends.allElementsBoundByIndex
            guard self.issueCount == expected else { return false }
            var ready: [XCUIElement] = []
            for button in candidates {
                guard self.issueCount == expected else { return false }
                let isReady = self.hittable(button)
                guard self.issueCount == expected else { return false }
                if isReady { ready.append(button) }
            }
            guard self.issueCount == expected, ready.count == 1 else { return false }
            ready[0].tap()
            return self.issueCount == expected
        }
    }

    private func isEmpty(_ box: XCUIElement) -> Bool {
        // A comparison inside the accessibility predicate, not a readback of the draft.
        NSPredicate(format: "value == nil OR value == '' OR value == placeholderValue").evaluate(with: box)
    }

    private func markerCount(_ marker: String, in web: XCUIElement) -> Int {
        // Only static text leaves, not composer values, container labels or a snapshot dump.
        web.staticTexts.matching(NSPredicate(format: "label CONTAINS[c] %@", marker)).count
    }

    private func text(_ label: String, in web: XCUIElement) -> XCUIElement {
        text(matching: NSPredicate(format: "label == %@", label), in: web)
    }

    private func text(matching predicate: NSPredicate, in web: XCUIElement) -> XCUIElement {
        web.staticTexts.matching(predicate).firstMatch
    }

    private func hittable(_ element: XCUIElement) -> Bool {
        element.exists && element.isHittable && element.isEnabled
    }

    private func validFrame(_ frame: CGRect) -> Bool {
        !frame.isEmpty && !frame.isInfinite
            && frame.minX.isFinite && frame.minY.isFinite
            && frame.maxX.isFinite && frame.maxY.isFinite
    }

    private func unobstructedHittable(_ element: XCUIElement, in app: XCUIApplication, web: XCUIElement) -> Bool {
        guard hittable(element) else { return false }
        let frame = element.frame
        guard validFrame(frame) else { return false }
        let webFrame = web.frame
        if validFrame(webFrame), !webFrame.insetBy(dx: -2, dy: -2).contains(frame) { return false }
        let keyboard = app.keyboards.firstMatch
        if keyboard.exists {
            let keyboardFrame = keyboard.frame
            if validFrame(keyboardFrame), frame.intersects(keyboardFrame) { return false }
        }
        return true
    }

    private func tap(
        _ element: XCUIElement,
        within seconds: TimeInterval,
        scroll: XCUIElement? = nil,
        baseline: Int? = nil
    ) -> Bool {
        tap([element], within: seconds, scroll: scroll, baseline: baseline)
    }

    private func tap(
        _ elements: [XCUIElement],
        within seconds: TimeInterval,
        scroll: XCUIElement? = nil,
        baseline: Int? = nil
    ) -> Bool {
        if let baseline, issueCount != baseline { return false }
        var swipes = 0
        return awaitCondition(seconds, abort: { baseline.map { self.issueCount != $0 } ?? false }) {
            if let baseline, self.issueCount != baseline { return false }
            for element in elements {
                if let baseline, self.issueCount != baseline { return false }
                let ready = self.hittable(element)
                if let baseline, self.issueCount != baseline { return false }
                if ready {
                    element.tap()
                    return baseline.map { self.issueCount == $0 } ?? true
                }
            }
            if let scroll, swipes < 3 {
                var anyExists = false
                for element in elements {
                    if let baseline, self.issueCount != baseline { return false }
                    if element.exists {
                        anyExists = true
                        break
                    }
                    if let baseline, self.issueCount != baseline { return false }
                }
                if let baseline, self.issueCount != baseline { return false }
                if anyExists {
                    scroll.swipeUp(velocity: .slow)
                    swipes += 1
                }
            }
            return false
        }
    }

    private func awaitCondition(
        _ seconds: TimeInterval,
        abort: () -> Bool = { false },
        _ condition: () -> Bool
    ) -> Bool {
        let deadline = ProcessInfo.processInfo.systemUptime + seconds
        let before = issueCount
        while ProcessInfo.processInfo.systemUptime < deadline && before == issueCount && !abort() {
            if condition() { return before == issueCount && !abort() }
            Thread.sleep(forTimeInterval: 0.4)
        }
        return false
    }
}
