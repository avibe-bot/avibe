#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#elseif canImport(Musl)
import Musl
#endif

/// Pure-Swift step-record contract fixture generator compiled directly with the extracted
/// `// BEGIN REHEARSAL RECORD FORMATTER` .. `// END REHEARSAL RECORD FORMATTER` slice from
/// `ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift`:
///
///   swiftc -O <extracted_formatter.swift> tests/fixtures/ios_rehearsal_step_contract.swift -o <bin>
///   <bin> [--mode <mode>]
///
/// Every line written to stdout is an untouched raw `[rehearsal] step=...` protocol record
/// produced exclusively from the production `CaseIterable` enums and
/// `RehearsalRecordFormatter.formatRecord(...)` (no tag lines or headers mixed into stdout).
@main
struct RehearsalStepContractFixture {
    private enum Mode: String, CaseIterable {
        case all
        case nonOpenSteps = "non_open_steps"
        case openSkipped = "open_skipped"
        case openCore = "open_core"
        case openPassedWithIssue = "open_passed_with_issue"
        case issueDiagnostics = "issue_diagnostics"
        case continued
        case openConversationDiagnostics = "open_conversation_diagnostics"
        case sendDiagnostics = "send_diagnostics"
        case accountAndDataDiagnostics = "account_and_data_diagnostics"
        case fingerprintBars = "fingerprint_bars"
        case fingerprintNavBools = "fingerprint_nav_bools"
        case lateTestIssuePromotions = "late_test_issue_promotions"
    }

    private struct PostFailureProfile {
        let landing: RehearsalOpenLanding
        let consentTapped: Bool
        let consentOutcome: RehearsalConsentOutcome
        let accountSignedIn: RehearsalAccountSignedIn?
        let observation: RehearsalObservationStatus
    }

    private static let maxFingerprint = RehearsalLandingFingerprint(
        barKinds: RehearsalBarKind.allCases,
        navKinds: RehearsalNavKind.allCases,
        composerExists: false,
        keyboardUp: false,
        listenerFailure: false,
        openTimeout: false,
        webError: false
    )

    private static var nonWorkbenchAccountObservationPairs: [(RehearsalOpenLanding, RehearsalAccountSignedIn, RehearsalObservationStatus)] {
        var pairs: [(RehearsalOpenLanding, RehearsalAccountSignedIn, RehearsalObservationStatus)] = []
        for landing in RehearsalOpenLanding.allCases where !landing.isWorkbench {
            for observation in RehearsalObservationStatus.allCases {
                let accounts: [RehearsalAccountSignedIn]
                if observation == .valid || landing == .unread {
                    accounts = RehearsalAccountSignedIn.allCases
                } else {
                    accounts = [.unknown]
                }
                for account in accounts {
                    pairs.append((landing, account, observation))
                }
            }
        }
        return pairs
    }

    private static func consentPairs(for landing: RehearsalOpenLanding, allowTapped: Bool) -> [(Bool, RehearsalConsentOutcome)] {
        if landing == .consentPage {
            return allowTapped ? [(false, .notPassed), (true, .notPassed)] : [(false, .notPassed)]
        }
        if !allowTapped {
            return [(false, .notShown)]
        }
        return [(false, .notShown), (false, .notPassed), (true, .notPassed)]
    }

    private static func postFailureProfiles(allowWorkbench: Bool, allowConsentTap: Bool) -> [PostFailureProfile] {
        var profiles: [PostFailureProfile] = []
        if allowWorkbench {
            for landing in RehearsalOpenLanding.allCases where landing.isWorkbench {
                let consents: [(Bool, RehearsalConsentOutcome)] = allowConsentTap
                    ? [(false, .notShown), (false, .notPassed), (true, .notPassed)]
                    : [(false, .notShown)]
                for (tapped, outcome) in consents {
                    profiles.append(PostFailureProfile(
                        landing: landing,
                        consentTapped: tapped,
                        consentOutcome: outcome,
                        accountSignedIn: nil,
                        observation: .valid
                    ))
                }
            }
        }
        for (landing, account, observation) in nonWorkbenchAccountObservationPairs {
            for (tapped, outcome) in consentPairs(for: landing, allowTapped: allowConsentTap) {
                profiles.append(PostFailureProfile(
                    landing: landing,
                    consentTapped: tapped,
                    consentOutcome: outcome,
                    accountSignedIn: account,
                    observation: observation
                ))
            }
        }
        return profiles
    }

    private static func parseMode() -> Mode {
        let args = Array(CommandLine.arguments.dropFirst())
        let raw: String
        if args.isEmpty {
            return .all
        } else if args.count == 1 {
            raw = args[0]
        } else if args.count == 2, args[0] == "--mode" {
            raw = args[1]
        } else {
            let valid = Mode.allCases.map(\.rawValue).joined(separator: "|")
            fputs("usage: ios_rehearsal_step_contract [--mode \(valid)]\n", stderr)
            exit(2)
        }
        guard let mode = Mode(rawValue: raw) else {
            let valid = Mode.allCases.map(\.rawValue).joined(separator: "|")
            fputs("unknown mode '\(raw)'; expected one of: \(valid)\n", stderr)
            exit(2)
        }
        return mode
    }

    static func main() {
        let mode = parseMode()
        switch mode {
        case .all:
            emitNonOpenSteps()
            emitOpenSkipped()
            emitOpenCore()
            emitOpenPassedWithIssue()
            emitIssueDiagnostics()
            emitContinued()
            emitOpenConversationDiagnostics()
            emitSendDiagnostics()
            emitAccountAndDataDiagnostics()
            emitFingerprintBars()
            emitFingerprintNavBools()
            emitLateTestIssuePromotions()
        case .nonOpenSteps:
            emitNonOpenSteps()
        case .openSkipped:
            emitOpenSkipped()
        case .openCore:
            emitOpenCore()
        case .openPassedWithIssue:
            emitOpenPassedWithIssue()
        case .issueDiagnostics:
            emitIssueDiagnostics()
        case .continued:
            emitContinued()
        case .openConversationDiagnostics:
            emitOpenConversationDiagnostics()
        case .sendDiagnostics:
            emitSendDiagnostics()
        case .accountAndDataDiagnostics:
            emitAccountAndDataDiagnostics()
        case .fingerprintBars:
            emitFingerprintBars()
        case .fingerprintNavBools:
            emitFingerprintNavBools()
        case .lateTestIssuePromotions:
            emitLateTestIssuePromotions()
        }
    }

    private static let defaultOpenConversationDiag = RehearsalOpenConversationDiagnostic(
        navContainers: 0,
        inboxItems: 1,
        workbenchLinks: 1,
        newInBar: 0,
        newTotal: 0,
        lookupPath: .none,
        centerTapped: false,
        sheetTitleSeen: false,
        sheetErrorSeen: false,
        noProjectSeen: false,
        lastUnmet: .noGeometryMatch,
        plusTapReturned: .unknown,
        sheetReady: .unknown,
        backTappedFirst: false,
        landingBy: .composer,
        windowCount: nil,
        windowValidCount: nil,
        windowW: .unknown,
        windowH: .unknown,
        webW: .pt(440),
        webH: .pt(956),
        inboxFrame: .rect(x: 11, y: 94, w: 70, h: 56),
        workbenchFrame: .rect(x: 31, y: 94, w: 70, h: 56),
        new1Frame: .rect(x: 50, y: 65, w: 64, h: 32),
        new2Frame: .unknown
    )

    private static let defaultContinuedOpenConversationDiag = RehearsalOpenConversationDiagnostic(
        navContainers: nil,
        inboxItems: nil,
        workbenchLinks: nil,
        newInBar: 1,
        newTotal: nil,
        lookupPath: .name,
        centerTapped: true,
        sheetTitleSeen: true,
        sheetErrorSeen: false,
        noProjectSeen: false,
        lastUnmet: .composerNotReady,
        plusTapReturned: .true,
        sheetReady: .false,
        backTappedFirst: false,
        landingBy: .tabbar
    )

    private static let defaultSendMessageDiag = RehearsalSendMessageDiagnostic.fromTimeoutProbe(
        sheetVisible: .false,
        chatBack: .true,
        composerEmpty: .true,
        markerCount: 0,
        createFailed: .false,
        trace5: .sheetOpen,
        trace15: .chatBack
    )

    private static let defaultSendNotHittableDiag = RehearsalSendNotHittableDiagnostic(
        stage: .sendTap,
        exists: .true,
        hittable: .false,
        enabled: .true,
        inWindow: .true,
        inViewport: .false,
        keyboardUp: .true,
        coveredByKeyboard: .true,
        coveredByTabbar: .false,
        coveredByCards: .false,
        composerCount: .one,
        homeCardsPresent: .true,
        scrollNeeded: .false
    )

    private static let defaultSendTapGeometry = RehearsalSendTapGeometry(
        sendTapX: .pt(396),
        sendTapY: .pt(548),
        sendFrameX: .pt(376),
        sendFrameY: .pt(528),
        sendFrameW: .pt(40),
        sendFrameH: .pt(40),
        windowW: .pt(440),
        windowH: .pt(956),
        sendFrameSettled: .true,
        sendBeforeTapShot: .ok
    )

    private static func emitNonOpenSteps() {
        let msBounds = [0, RehearsalRecordFormatter.maxMilliseconds]
        let cases: [(RehearsalStep, [(RehearsalResult, RehearsalDetail)])] = [
            (.signinPassword, [
                (.passed, .ok), (.failed, .config), (.failed, .notHittable),
                (.failed, .passwordFieldNotFocused), (.failed, .notSignedIn), (.failed, .testIssue),
            ]),
            (.listInstance, [
                (.passed, .ok), (.failed, .notFound), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
            (.openConversation, [
                (.passed, .ok), (.failed, .newConversationUnavailable), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
            (.sendMessage, [
                (.passed, .ok), (.failed, .notHittable), (.failed, .noBubble), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
            (.voiceConsent, [
                (.passed, .ok), (.skipped, .consentGranted), (.skipped, .consentStateUnproven),
                (.skipped, .unavailable), (.failed, .wrongLanding), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
            (.accountAndData, [
                (.passed, .ok), (.failed, .notHittable), (.failed, .notFound), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
            (.privacyPolicy, [
                (.passed, .ok), (.failed, .notHittable), (.failed, .notFound), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
            (.deleteAccountEntry, [
                (.passed, .ok), (.failed, .notFound), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
        ]
        for (step, outcomes) in cases {
            for (result, detail) in outcomes {
                let openConvEntry: RehearsalConversationEntry? =
                    (step == .openConversation && result == .passed && detail == .ok)
                    ? .homeComposer
                    : nil
                let openConvDiag: RehearsalOpenConversationDiagnostic? =
                    (step == .openConversation && result == .failed && detail == .newConversationUnavailable)
                    ? defaultOpenConversationDiag
                    : nil
                let sendDiag: RehearsalSendMessageDiagnostic? =
                    (step == .sendMessage && result == .failed && detail == .noBubble)
                    ? defaultSendMessageDiag
                    : nil
                let sendNotHittableDiag: RehearsalSendNotHittableDiagnostic? =
                    (step == .sendMessage && result == .failed && detail == .notHittable)
                    ? defaultSendNotHittableDiag
                    : nil
                let accountDiag: RehearsalAccountAndDataDiagnostic? =
                    (step == .accountAndData && result == .failed)
                    ? (detail == .notHittable ? defaultPreSheetSwitchAccountDiag : (detail == .notFound ? defaultAccountSheetOpenEntryDiag : .allUnknown))
                    : nil
                let stepIssue: RehearsalStepIssueDiagnostic? =
                    (result == .failed && detail == .testIssue)
                    ? RehearsalStepIssueDiagnostic(
                        issueType: .system,
                        issueClass: .snapshotTimeout,
                        issueRawType: .code(2),
                        issueRawValue: .value(2),
                        firstStep: RehearsalFirstIssueStep(step: step),
                        firstPhase: .stepBody
                    )
                    : nil
                let sendEmptyBy: RehearsalComposerEmptyBy? =
                    step == .sendMessage
                    ? ((result == .passed && detail == .ok) ? .whitespace : ((result == .failed && detail == .noBubble) ? .empty : .unknown))
                    : nil
                for ms in msBounds {
                    print(RehearsalRecordFormatter.formatRecord(
                        step: step,
                        result: result,
                        ms: ms,
                        detail: detail,
                        openConversationEntry: openConvEntry,
                        openConversationDiagnostic: openConvDiag,
                        sendMessageDiagnostic: sendDiag,
                        sendNotHittableDiagnostic: sendNotHittableDiag,
                        sendComposerEmptyBy: sendEmptyBy,
                        accountAndDataDiagnostic: accountDiag,
                        stepIssue: stepIssue
                    ))
                }
                if step == .openConversation && result == .passed && detail == .ok {
                    for ms in msBounds {
                        print(RehearsalRecordFormatter.formatRecord(
                            step: .openConversation,
                            result: .passed,
                            ms: ms,
                            detail: .ok,
                            openConversationEntry: .plusSheet
                        ))
                    }
                }
            }
        }

        // `agent_reply` closed set (synthetic inputs covering `true`/`false`/`unknown`; current
        // XCTest emits `unknown` -> `ax_unread` on timeout because `ChatPage.tsx` has no AX bubble role).
        let agentStepIssue = RehearsalStepIssueDiagnostic(
            issueType: .unknownType,
            issueClass: .unrecognized,
            issueRawType: .other,
            issueRawValue: .value(16),
            firstStep: .agentReply,
            firstPhase: .stepBody
        )
        for bubble in RehearsalAgentBubble.allCases {
            for ms in msBounds {
                print(RehearsalRecordFormatter.formatRecord(
                    step: .agentReply,
                    result: .passed,
                    ms: ms,
                    detail: .ok,
                    agentBubble: bubble
                ))
                print(RehearsalRecordFormatter.formatRecord(
                    step: .agentReply,
                    result: .failed,
                    ms: ms,
                    detail: RehearsalRecordFormatter.agentReplyTimeoutDetail(agentBubble: bubble),
                    agentBubble: bubble
                ))
                print(RehearsalRecordFormatter.formatRecord(
                    step: .agentReply,
                    result: .failed,
                    ms: ms,
                    detail: .testIssue,
                    stepIssue: agentStepIssue,
                    agentBubble: bubble
                ))
            }
        }
        for ms in msBounds {
            print(RehearsalRecordFormatter.formatRecord(
                step: .agentReply,
                result: .skipped,
                ms: ms,
                detail: .afterFailure,
                agentBubble: nil
            ))
        }
    }

    private static func emitOpenSkipped() {
        for ms in [0, RehearsalRecordFormatter.maxMilliseconds] {
            print(RehearsalRecordFormatter.formatRecord(
                step: .openInstance,
                result: .skipped,
                ms: ms,
                detail: .afterFailure,
                observation: nil
            ))
        }
    }

    private static func emitOpenCore() {
        let nonNoneIssueTypes = RehearsalOpenIssueType.allCases.filter { $0 != .none }
        let fingerprints: [RehearsalLandingFingerprint?] = [nil, maxFingerprint]

        // 1. Passed (`detail=ok`) x full `ax_issues` 0...99 (no fingerprint allowed)
        for landing in RehearsalOpenLanding.allCases where landing.isWorkbench {
            for (tapped, outcome) in [(false, RehearsalConsentOutcome.notShown), (true, .passed)] {
                for ax in 0...RehearsalRecordFormatter.maxAXIssues {
                    let ms = ax == 0 ? 0 : RehearsalRecordFormatter.maxMilliseconds
                    let obs = RehearsalOpenInstanceObservation(
                        issuePhase: .none,
                        issueType: .none,
                        issueClass: nil,
                        axIssues: ax,
                        consentTapped: tapped,
                        consentOutcome: outcome,
                        rowTapReturned: true,
                        postTapNav: .leftList,
                        landingReads: nil,
                        landing: landing,
                        accountSignedIn: nil,
                        observation: nil,
                        fingerprint: nil
                    )
                    print(RehearsalRecordFormatter.formatRecord(step: .openInstance, result: .passed, ms: ms, detail: .ok, observation: obs))
                }
            }
        }

        // 2. Pre-tap `not_hittable` (always `ax_issues=0`, representative ms bounds)
        for ms in [0, RehearsalRecordFormatter.maxMilliseconds] {
            let obs = RehearsalOpenInstanceObservation(
                issuePhase: .none,
                issueType: .none,
                issueClass: nil,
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
            print(RehearsalRecordFormatter.formatRecord(step: .openInstance, result: .failed, ms: ms, detail: .notHittable, observation: obs))
        }

        // 3. Pre-tap `row_lookup` `test_issue` (all 7 non-none types incl. `unknown_type` x 9 classes, `ax_issues=0`)
        for issueType in nonNoneIssueTypes {
            for issueClass in RehearsalOpenIssueClass.allCases {
                let obs = RehearsalOpenInstanceObservation(
                    issuePhase: .rowLookup,
                    issueType: issueType,
                    issueClass: issueClass,
                    issueLine: .absent,
                    issueInTestFile: .unknown,
                    issueRawType: .other,
                    issueRawValue: .absent,
                    issueCallsite: .other,
                    issueFirstStep: .openInstance,
                    issueFirstPhase: .rowLookup,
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
                print(RehearsalRecordFormatter.formatRecord(step: .openInstance, result: .failed, ms: 0, detail: .testIssue, observation: obs))
            }
        }

        // 4. Transient-consent fail-closed `wrong_landing` x full `ax_issues` 0...99 x absent/max fp
        for landing in RehearsalOpenLanding.allCases where landing.isWorkbench {
            for fp in fingerprints {
                let ms = fp == nil ? 0 : RehearsalRecordFormatter.maxMilliseconds
                for ax in 0...RehearsalRecordFormatter.maxAXIssues {
                    let obs = RehearsalOpenInstanceObservation(
                        issuePhase: .none,
                        issueType: .none,
                        issueClass: nil,
                        axIssues: ax,
                        consentTapped: false,
                        consentOutcome: .notPassed,
                        rowTapReturned: true,
                        postTapNav: .leftList,
                        landingReads: nil,
                        landing: landing,
                        accountSignedIn: nil,
                        observation: .valid,
                        fingerprint: fp
                    )
                    print(RehearsalRecordFormatter.formatRecord(
                        step: .openInstance,
                        result: .failed,
                        ms: ms,
                        detail: .wrongLanding,
                        observation: obs
                    ))
                }
            }
        }

        // 5. Non-workbench `wrong_landing` x full `ax_issues` 0...99 x absent/max fp
        func representativePostTapNav(for landing: RehearsalOpenLanding) -> RehearsalPostTapNav {
            switch landing {
            case .welcomeOrList: return .stillList
            case .unread: return .unknown
            default: return .leftList
            }
        }
        for profile in postFailureProfiles(allowWorkbench: false, allowConsentTap: true) {
            for fp in fingerprints {
                let ms = fp == nil ? 0 : RehearsalRecordFormatter.maxMilliseconds
                for ax in 0...RehearsalRecordFormatter.maxAXIssues {
                    let obs = RehearsalOpenInstanceObservation(
                        issuePhase: .none,
                        issueType: .none,
                        issueClass: nil,
                        axIssues: ax,
                        consentTapped: profile.consentTapped,
                        consentOutcome: profile.consentOutcome,
                        rowTapReturned: true,
                        postTapNav: representativePostTapNav(for: profile.landing),
                        landingReads: nil,
                        landing: profile.landing,
                        accountSignedIn: profile.accountSignedIn,
                        observation: profile.observation,
                        fingerprint: fp
                    )
                    print(RehearsalRecordFormatter.formatRecord(
                        step: .openInstance,
                        result: .failed,
                        ms: ms,
                        detail: .wrongLanding,
                        observation: obs
                    ))
                }
            }
        }

        // 6. `tap` `test_issue` (all 7 non-none types x 9 classes x post-tap profiles x absent/max fp, `ax_issues=0`)
        let tapProfiles = postFailureProfiles(allowWorkbench: true, allowConsentTap: false)
        for issueType in nonNoneIssueTypes {
            for issueClass in RehearsalOpenIssueClass.allCases {
                for profile in tapProfiles {
                    for fp in fingerprints {
                        let obs = RehearsalOpenInstanceObservation(
                            issuePhase: .tap,
                            issueType: issueType,
                            issueClass: issueClass,
                            issueLine: .absent,
                            issueInTestFile: .unknown,
                            issueRawType: .other,
                            issueRawValue: .absent,
                            issueCallsite: .rowTap,
                            issueFirstStep: .openInstance,
                            issueFirstPhase: .tap,
                            axIssues: 0,
                            consentTapped: profile.consentTapped,
                            consentOutcome: profile.consentOutcome,
                            rowTapReturned: true,
                            postTapNav: representativePostTapNav(for: profile.landing),
                            landingReads: nil,
                            landing: profile.landing,
                            accountSignedIn: profile.accountSignedIn,
                            observation: profile.observation,
                            fingerprint: fp
                        )
                        print(RehearsalRecordFormatter.formatRecord(
                            step: .openInstance,
                            result: .failed,
                            ms: fp == nil ? 0 : RehearsalRecordFormatter.maxMilliseconds,
                            detail: .testIssue,
                            observation: obs
                        ))
                    }
                }
            }
        }

        // 7. `landing_probe` `test_issue`: full Cartesian of
        //    7 non-none types x 9 classes x 3 reads x 68 profiles x 2 fp (absent/max) x 100 ax (0...99)
        let landingProbeProfiles = postFailureProfiles(allowWorkbench: true, allowConsentTap: true)
        for issueType in nonNoneIssueTypes {
            for issueClass in RehearsalOpenIssueClass.allCases {
                for reads in 1...3 {
                    for profile in landingProbeProfiles {
                        for fp in fingerprints {
                            let ms = fp == nil ? 0 : RehearsalRecordFormatter.maxMilliseconds
                            for ax in 0...RehearsalRecordFormatter.maxAXIssues {
                                let obs = RehearsalOpenInstanceObservation(
                                    issuePhase: .landingProbe,
                                    issueType: issueType,
                                    issueClass: issueClass,
                                    issueLine: .absent,
                                    issueInTestFile: .unknown,
                                    issueRawType: .other,
                                    issueRawValue: .absent,
                                    issueCallsite: .consentRecheck,
                                    issueFirstStep: .openInstance,
                                    issueFirstPhase: .landingProbe,
                                    axIssues: ax,
                                    consentTapped: profile.consentTapped,
                                    consentOutcome: profile.consentOutcome,
                                    rowTapReturned: true,
                                    postTapNav: representativePostTapNav(for: profile.landing),
                                    landingReads: reads,
                                    landing: profile.landing,
                                    accountSignedIn: profile.accountSignedIn,
                                    observation: profile.observation,
                                    fingerprint: fp
                                )
                                print(RehearsalRecordFormatter.formatRecord(
                                    step: .openInstance,
                                    result: .failed,
                                    ms: ms,
                                    detail: .testIssue,
                                    observation: obs
                                ))
                            }
                        }
                    }
                }
            }
        }
    }

    private static func emitOpenPassedWithIssue() {
        let nonNoneIssueTypes = RehearsalOpenIssueType.allCases.filter { $0 != .none }
        let consents: [(Bool, RehearsalConsentOutcome)] = [(false, .notShown), (true, .passed)]
        for issueType in nonNoneIssueTypes {
            for issueClass in RehearsalOpenIssueClass.allCases {
                for landing in RehearsalOpenLanding.allCases where landing.isWorkbench {
                    for (tapped, outcome) in consents {
                        for ax in 0...RehearsalRecordFormatter.maxAXIssues {
                            let obs = RehearsalOpenInstanceObservation(
                                issuePhase: .landingProbe,
                                issueType: issueType,
                                issueClass: issueClass,
                                issueLine: .absent,
                                issueInTestFile: .unknown,
                                issueRawType: .other,
                                issueRawValue: .absent,
                                issueCallsite: .composerQuery,
                                issueFirstStep: .openInstance,
                                issueFirstPhase: .landingProbe,
                                axIssues: ax,
                                consentTapped: tapped,
                                consentOutcome: outcome,
                                rowTapReturned: true,
                                postTapNav: .leftList,
                                landingReads: nil,
                                landing: landing,
                                accountSignedIn: nil,
                                observation: .valid,
                                fingerprint: nil
                            )
                            print(RehearsalRecordFormatter.formatRecord(
                                step: .openInstance,
                                result: .passedWithIssue,
                                ms: ax == 0 ? 0 : RehearsalRecordFormatter.maxMilliseconds,
                                detail: .testIssue,
                                observation: obs,
                                issuesBefore: nil
                            ))
                        }
                    }
                }
            }
        }
    }

    /// Factorized sweep of all 17 `issue_raw_type` (with consistent `issue_raw_value`) x
    /// 3 `issue_in_test_file` x 3 `issue_line` (`absent`, `1`, `99999`) x 9 `issue_callsite` on
    /// the widest `landing_probe` failure core, plus dedicated sweeps of `issue_raw_value`
    /// boundaries (`0`, `16`, `9999`, out-of-range `-1`/`10000`/`nil` -> `none`), `row_tap_returned`
    /// / `post_tap_nav` tri-state combinations, run-wide `issue_first_step`/`issue_first_phase`,
    /// and the maximal closed-set `open_instance` line.
    private static func emitIssueDiagnostics() {
        let lineReps: [RehearsalIssueLine] = [.absent, .line(1), .line(99_999)]
        for rawType in RehearsalIssueRawType.allCases {
            let matchingRawValue: RehearsalIssueRawValue
            switch rawType {
            case .code(let v): matchingRawValue = .value(v)
            case .other: matchingRawValue = .absent
            }
            for inTestFile in RehearsalIssueInTestFile.allCases {
                for line in lineReps {
                    for callsite in RehearsalOpenIssueCallsite.allCases {
                        let obs = RehearsalOpenInstanceObservation(
                            issuePhase: .landingProbe,
                            issueType: .unmatchedExpected,
                            issueClass: .axCannotComplete,
                            issueLine: line,
                            issueInTestFile: inTestFile,
                            issueRawType: rawType,
                            issueRawValue: matchingRawValue,
                            issueCallsite: callsite,
                            issueFirstStep: .openInstance,
                            issueFirstPhase: .landingProbe,
                            axIssues: RehearsalRecordFormatter.maxAXIssues,
                            consentTapped: false,
                            consentOutcome: .notPassed,
                            rowTapReturned: true,
                            postTapNav: .stillList,
                            landingReads: 3,
                            landing: .welcomeOrList,
                            accountSignedIn: .unknown,
                            observation: .axIssue,
                            fingerprint: maxFingerprint
                        )
                        print(RehearsalRecordFormatter.formatRecord(
                            step: .openInstance,
                            result: .failed,
                            ms: RehearsalRecordFormatter.maxMilliseconds,
                            detail: .testIssue,
                            observation: obs
                        ))
                    }
                }
            }
        }
        // `issue_raw_value` boundary sweep (`0`, `16`, `9999`, `-1`, `10000`, `nil`) including
        // maximal reachable closed-set `landing_probe` line (`raw_value=9999` +
        // `issue_severity=unknown` + `issue_is_failure=unknown` + widest reachable tokens +
        // `maxFingerprint`), plus `issue_severity` (`0..9`/`unknown`) x `issue_is_failure`
        // (`true`/`false`/`unknown`) coverage including positive `severity=9` + `is_failure=false`.
        let rawSamples: [Int?] = [0, 16, 9_999, -1, 10_000, nil]
        for raw in rawSamples {
            let obs = RehearsalOpenInstanceObservation(
                issuePhase: .landingProbe,
                issueType: raw == 9_999 ? .unmatchedExpected : .unknownType,
                issueClass: .axCannotComplete,
                issueLine: .absent,
                issueInTestFile: .unknown,
                issueRawType: RehearsalIssueRawType(validating: raw),
                issueRawValue: RehearsalIssueRawValue(validating: raw),
                issueSeverity: raw == 9_999 ? .unknown : (raw == 16 ? .level(9) : .level(0)),
                issueIsFailure: raw == 9_999 ? .unknown : (raw == 16 ? .false : .true),
                issueCallsite: .consentRecheck,
                issueFirstStep: .openInstance,
                issueFirstPhase: .landingProbe,
                axIssues: RehearsalRecordFormatter.maxAXIssues,
                consentTapped: false,
                consentOutcome: .notPassed,
                rowTapReturned: true,
                postTapNav: .stillList,
                landingReads: 3,
                landing: .welcomeOrList,
                accountSignedIn: .unknown,
                observation: .axIssue,
                fingerprint: maxFingerprint
            )
            print(RehearsalRecordFormatter.formatRecord(
                step: .openInstance,
                result: .failed,
                ms: RehearsalRecordFormatter.maxMilliseconds,
                detail: .testIssue,
                observation: obs
            ))
        }
        // Focused `issue_severity` (`0..9` + out-of-range/nil -> `unknown`) x `issue_is_failure`
        // sweep on both `open_instance` and non-`open_instance` strict issue groups, without
        // multiplying the full core matrix.
        let severitySamples: [Int?] = [0, 1, 9, -1, 10, nil]
        for (idx, sev) in severitySamples.enumerated() {
            let isFailure = RehearsalTriState.allCases[idx % RehearsalTriState.allCases.count]
            let severity = RehearsalIssueSeverity(validating: sev)
            let openSevObs = RehearsalOpenInstanceObservation(
                issuePhase: .landingProbe,
                issueType: .unknownType,
                issueClass: .unrecognized,
                issueLine: .line(42),
                issueInTestFile: .true,
                issueRawType: .other,
                issueRawValue: .value(16),
                issueSeverity: severity,
                issueIsFailure: sev == 9 ? .false : isFailure,
                issueCallsite: .pageClassify,
                issueFirstStep: .openInstance,
                issueFirstPhase: .landingProbe,
                axIssues: 0,
                consentTapped: false,
                consentOutcome: .notShown,
                rowTapReturned: true,
                postTapNav: .stillList,
                landingReads: 1,
                landing: .welcomeOrList,
                accountSignedIn: .true,
                observation: .valid,
                fingerprint: nil
            )
            print(RehearsalRecordFormatter.formatRecord(
                step: .openInstance,
                result: .failed,
                ms: 42,
                detail: .testIssue,
                observation: openSevObs
            ))
            let stepSevDiag = RehearsalStepIssueDiagnostic(
                issueType: .unknownType,
                issueClass: .unrecognized,
                issueRawType: .other,
                issueRawValue: .value(16),
                issueSeverity: severity,
                issueIsFailure: sev == 9 ? .false : isFailure,
                firstStep: .signinPassword,
                firstPhase: .stepBody
            )
            print(RehearsalRecordFormatter.formatRecord(
                step: .signinPassword,
                result: .failed,
                ms: 42,
                detail: .testIssue,
                stepIssue: stepSevDiag
            ))
        }
        // `row_tap_returned` / `post_tap_nav` tri-state coverage on `tap` and `wrong_landing`
        let tapNavCombos: [(Bool, RehearsalPostTapNav)] = [
            (false, .unknown),
            (true, .leftList),
            (true, .stillList),
            (true, .unknown),
        ]
        for (tapReturned, nav) in tapNavCombos {
            let obs = RehearsalOpenInstanceObservation(
                issuePhase: .tap,
                issueType: .unknownType,
                issueClass: .unrecognized,
                issueLine: .line(2033),
                issueInTestFile: .true,
                issueRawType: .other,
                issueRawValue: .value(16),
                issueCallsite: .rowTap,
                issueFirstStep: .openInstance,
                issueFirstPhase: .tap,
                axIssues: 0,
                consentTapped: false,
                consentOutcome: .notShown,
                rowTapReturned: tapReturned,
                postTapNav: nav,
                landingReads: nil,
                landing: nav == .stillList ? .welcomeOrList : (nav == .unknown ? .unread : .other),
                accountSignedIn: .unknown,
                observation: nav == .unknown ? .axIssue : .valid,
                fingerprint: nil
            )
            print(RehearsalRecordFormatter.formatRecord(
                step: .openInstance,
                result: .failed,
                ms: 42,
                detail: .testIssue,
                observation: obs
            ))
        }
        // Temporally valid coverage of all 12 `issue_first_step` and all 7 `issue_first_phase`
        // values: each non-`open_instance` step owning its own first issue (`step_body`),
        // `between_steps` arriving before `list_instance` and `open_instance` (`step_finalize`),
        // and fallback `unknown`/`unknown`.
        let nonOpenSteps = RehearsalStep.allCases.filter { $0 != .openInstance }
        for (idx, step) in nonOpenSteps.enumerated() {
            let raw = rawSamples[idx % rawSamples.count]
            let diag = RehearsalStepIssueDiagnostic(
                issueType: idx == 0 ? .unknownType : .system,
                issueClass: .unrecognized,
                issueRawType: RehearsalIssueRawType(validating: raw),
                issueRawValue: RehearsalIssueRawValue(validating: raw),
                firstStep: RehearsalFirstIssueStep(step: step),
                firstPhase: .stepBody
            )
            print(RehearsalRecordFormatter.formatRecord(
                step: step,
                result: .failed,
                ms: 120,
                detail: .testIssue,
                stepIssue: diag,
                agentBubble: step == .agentReply ? .unknown : nil
            ))
        }
        for (firstStep, firstPhase) in [
            (RehearsalFirstIssueStep.betweenSteps, RehearsalFirstIssuePhase.betweenSteps),
            (.unknown, .unknown),
        ] {
            let diag = RehearsalStepIssueDiagnostic(
                issueType: .assertion,
                issueClass: .assertionText,
                issueRawType: .code(0),
                issueRawValue: .value(0),
                firstStep: firstStep,
                firstPhase: firstPhase
            )
            print(RehearsalRecordFormatter.formatRecord(
                step: .listInstance,
                result: .failed,
                ms: 5,
                detail: .testIssue,
                stepIssue: diag
            ))
            let openBetweenObs = RehearsalOpenInstanceObservation(
                issuePhase: .stepFinalize,
                issueType: .unknownType,
                issueClass: .unrecognized,
                issueLine: .absent,
                issueInTestFile: .unknown,
                issueRawType: .other,
                issueRawValue: .absent,
                issueCallsite: .other,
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
            print(RehearsalRecordFormatter.formatRecord(
                step: .openInstance,
                result: .failed,
                ms: 5,
                detail: .testIssue,
                observation: openBetweenObs
            ))
        }
        // Representative recoverable callsites on `passed_with_issue`
        for callsite in RehearsalOpenIssueCallsite.allCases where callsite.isRecoverableReadOnlySample {
            let obs = RehearsalOpenInstanceObservation(
                issuePhase: .landingProbe,
                issueType: .unknownType,
                issueClass: .unrecognized,
                issueLine: .line(1234),
                issueInTestFile: .true,
                issueRawType: .code(0),
                issueRawValue: .value(0),
                issueCallsite: callsite,
                issueFirstStep: .openInstance,
                issueFirstPhase: .landingProbe,
                axIssues: 0,
                consentTapped: false,
                consentOutcome: .notShown,
                rowTapReturned: true,
                postTapNav: .leftList,
                landingReads: nil,
                landing: .workbenchMember,
                accountSignedIn: nil,
                observation: .valid,
                fingerprint: nil
            )
            print(RehearsalRecordFormatter.formatRecord(
                step: .openInstance,
                result: .passedWithIssue,
                ms: 42,
                detail: .testIssue,
                observation: obs,
                issuesBefore: nil
            ))
        }
    }

    /// Emits a real `open_instance result=passed_with_issue` anchor row FIRST (no `issues_before=`),
    /// followed by every post-`open_instance` UI step across `issues_before=1...99` (covering passed,
    /// failed, and `skipped/after_failure` rows). Python's contract harness can use the first row as
    /// the real Swift prefix after fixed `signin_password`/`list_instance` passed rows.
    private static func emitContinued() {
        let anchorObs = RehearsalOpenInstanceObservation(
            issuePhase: .landingProbe,
            issueType: .unknownType,
            issueClass: .unrecognized,
            issueLine: .line(1234),
            issueInTestFile: .true,
            issueRawType: .code(0),
            issueRawValue: .value(0),
            issueCallsite: .pageClassify,
            issueFirstStep: .openInstance,
            issueFirstPhase: .landingProbe,
            axIssues: 0,
            consentTapped: false,
            consentOutcome: .notShown,
            rowTapReturned: true,
            postTapNav: .leftList,
            landingReads: nil,
            landing: .workbenchMember,
            accountSignedIn: nil,
            observation: .valid,
            fingerprint: nil
        )
        let continuedStepIssue = RehearsalStepIssueDiagnostic(
            issueType: .system,
            issueClass: .snapshotTimeout,
            issueRawType: .code(2),
            issueRawValue: .value(2),
            firstStep: .openInstance,
            firstPhase: .landingProbe
        )
        print(RehearsalRecordFormatter.formatRecord(
            step: .openInstance,
            result: .passedWithIssue,
            ms: 42,
            detail: .testIssue,
            observation: anchorObs,
            issuesBefore: nil
        ))
        // Representative all-outcome post-`open_instance` rows at `issues_before=1`
        let postOpenCases: [(RehearsalStep, [(RehearsalResult, RehearsalDetail)])] = [
            (.openConversation, [
                (.passed, .ok), (.failed, .newConversationUnavailable), (.failed, .testIssue),
            ]),
            (.sendMessage, [
                (.passed, .ok), (.failed, .notHittable), (.failed, .noBubble), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
            (.voiceConsent, [
                (.passed, .ok), (.skipped, .consentGranted), (.skipped, .consentStateUnproven),
                (.skipped, .unavailable), (.failed, .wrongLanding), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
            (.accountAndData, [
                (.passed, .ok), (.failed, .notHittable), (.failed, .notFound), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
            (.privacyPolicy, [
                (.passed, .ok), (.failed, .notHittable), (.failed, .notFound), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
            (.deleteAccountEntry, [
                (.passed, .ok), (.failed, .notFound), (.failed, .testIssue), (.skipped, .afterFailure),
            ]),
        ]
        for (step, outcomes) in postOpenCases {
            for (result, detail) in outcomes {
                let openConvEntry: RehearsalConversationEntry? =
                    (step == .openConversation && result == .passed && detail == .ok)
                    ? .homeComposer
                    : nil
                let openConvDiag: RehearsalOpenConversationDiagnostic? =
                    (step == .openConversation && result == .failed && detail == .newConversationUnavailable)
                    ? defaultContinuedOpenConversationDiag
                    : nil
                let sendDiag: RehearsalSendMessageDiagnostic? =
                    (step == .sendMessage && result == .failed && detail == .noBubble)
                    ? defaultSendMessageDiag
                    : nil
                let sendNotHittableDiag: RehearsalSendNotHittableDiagnostic? =
                    (step == .sendMessage && result == .failed && detail == .notHittable)
                    ? defaultSendNotHittableDiag
                    : nil
                let accountDiag: RehearsalAccountAndDataDiagnostic? =
                    (step == .accountAndData && result == .failed)
                    ? (detail == .notHittable ? defaultPreSheetAvatarAccountDiag : (detail == .notFound ? defaultAccountSheetClosedDiag : .allUnknown))
                    : nil
                let stepIssue: RehearsalStepIssueDiagnostic? =
                    (result == .failed && detail == .testIssue) ? continuedStepIssue : nil
                let sendEmptyBy: RehearsalComposerEmptyBy? =
                    step == .sendMessage
                    ? ((result == .passed && detail == .ok) ? .whitespace : ((result == .failed && detail == .noBubble) ? .empty : .unknown))
                    : nil
                print(RehearsalRecordFormatter.formatRecord(
                    step: step,
                    result: result,
                    ms: 10,
                    detail: detail,
                    openConversationEntry: openConvEntry,
                    openConversationDiagnostic: openConvDiag,
                    sendMessageDiagnostic: sendDiag,
                    sendNotHittableDiagnostic: sendNotHittableDiag,
                    sendComposerEmptyBy: sendEmptyBy,
                    accountAndDataDiagnostic: accountDiag,
                    stepIssue: stepIssue,
                    issuesBefore: 1
                ))
                if step == .openConversation && result == .passed && detail == .ok {
                    print(RehearsalRecordFormatter.formatRecord(
                        step: .openConversation,
                        result: .passed,
                        ms: 10,
                        detail: .ok,
                        openConversationEntry: .plusSheet,
                        issuesBefore: 1
                    ))
                }
            }
        }
        for bubble in RehearsalAgentBubble.allCases {
            print(RehearsalRecordFormatter.formatRecord(step: .agentReply, result: .passed, ms: 10, detail: .ok, agentBubble: bubble, issuesBefore: 1))
            print(RehearsalRecordFormatter.formatRecord(
                step: .agentReply,
                result: .failed,
                ms: 10,
                detail: RehearsalRecordFormatter.agentReplyTimeoutDetail(agentBubble: bubble),
                agentBubble: bubble,
                issuesBefore: 1
            ))
            print(RehearsalRecordFormatter.formatRecord(step: .agentReply, result: .failed, ms: 10, detail: .testIssue, stepIssue: continuedStepIssue, agentBubble: bubble, issuesBefore: 1))
        }
        print(RehearsalRecordFormatter.formatRecord(step: .agentReply, result: .skipped, ms: 0, detail: .afterFailure, agentBubble: nil, issuesBefore: 1))

        // A second strict issue allows only a hard-failure or subsequent skip row.
        for count in 1...RehearsalRecordFormatter.maxIssuesBefore {
            let ms = count == 1 ? 0 : RehearsalRecordFormatter.maxMilliseconds
            print(RehearsalRecordFormatter.formatRecord(step: .openConversation, result: .failed, ms: ms, detail: .testIssue, stepIssue: continuedStepIssue, issuesBefore: count))
            print(RehearsalRecordFormatter.formatRecord(step: .sendMessage, result: .failed, ms: ms, detail: .testIssue, stepIssue: continuedStepIssue, issuesBefore: count))
            print(RehearsalRecordFormatter.formatRecord(step: .agentReply, result: .failed, ms: ms, detail: .testIssue, stepIssue: continuedStepIssue, agentBubble: .unknown, issuesBefore: count))
            print(RehearsalRecordFormatter.formatRecord(step: .agentReply, result: .skipped, ms: 0, detail: .afterFailure, agentBubble: nil, issuesBefore: count))
            print(RehearsalRecordFormatter.formatRecord(step: .deleteAccountEntry, result: .skipped, ms: 0, detail: .afterFailure, issuesBefore: count))
        }
    }

    private static func emitOpenConversationDiagnostics() {
        let maxCount = RehearsalRecordFormatter.maxOpenConversationCount
        let maxMetric = RehearsalRecordFormatter.maxDiagMetric
        let countSamples = [0, 1, maxCount]
        let minRect = RehearsalDiagFrame.rect(x: 0, y: 0, w: 0, h: 0)
        let maxRect = RehearsalDiagFrame.rect(x: maxMetric, y: maxMetric, w: maxMetric, h: maxMetric)

        // 1. Pre-tap failures (`center_tapped=false`, `lookup_path=none`, `plus_tap_returned=unknown`,
        //    `sheet_ready=unknown`, `sheet_title_seen=false`, `sheet_error_seen=false`) across all
        //    count bounds (`unknown`, 0, 1, 9), `window_count`/`window_valid_count`, WebView-first
        //    vs unique-window fallback references, `back_tapped_first`, `landing_by`, geometry
        //    bounds, and every pre-tap `last_unmet` (`no_project`, `invalid_window`,
        //    `web_frame_invalid`, `anchor_missing`, `no_geometry_match`, `ambiguous`,
        //    `not_hittable`, `none`), including modern dedicated-name fail-closed rows.
        struct PreTapCase {
            let gate: RehearsalOpenConversationUnmetGate
            let noProject: Bool
            let nav: Int?
            let inbox: Int?
            let workbench: Int?
            let newInBar: Int?
            let newTotal: Int?
            let hasReference: Bool
            let windowCountOnFallback: Int?
            let windowValidOnFallback: Int?
        }
        let preTapCases: [PreTapCase] = [
            PreTapCase(gate: .noProject, noProject: true, nav: nil, inbox: 0, workbench: nil, newInBar: nil, newTotal: nil, hasReference: false, windowCountOnFallback: nil, windowValidOnFallback: nil),
            PreTapCase(gate: .invalidWindow, noProject: false, nav: 0, inbox: 1, workbench: 1, newInBar: nil, newTotal: 2, hasReference: false, windowCountOnFallback: 0, windowValidOnFallback: 0),
            PreTapCase(gate: .invalidWindow, noProject: false, nav: 0, inbox: 1, workbench: 1, newInBar: nil, newTotal: 2, hasReference: false, windowCountOnFallback: 2, windowValidOnFallback: 2),
            PreTapCase(gate: .webFrameInvalid, noProject: false, nav: nil, inbox: nil, workbench: nil, newInBar: nil, newTotal: nil, hasReference: false, windowCountOnFallback: nil, windowValidOnFallback: nil),
            PreTapCase(gate: .anchorMissing, noProject: false, nav: 0, inbox: 0, workbench: 1, newInBar: nil, newTotal: 1, hasReference: true, windowCountOnFallback: 1, windowValidOnFallback: 1),
            PreTapCase(gate: .noGeometryMatch, noProject: false, nav: 0, inbox: 1, workbench: 1, newInBar: 0, newTotal: 1, hasReference: true, windowCountOnFallback: 1, windowValidOnFallback: 1),
            PreTapCase(gate: .ambiguous, noProject: false, nav: 0, inbox: 1, workbench: 1, newInBar: 2, newTotal: 2, hasReference: true, windowCountOnFallback: 1, windowValidOnFallback: 1),
            PreTapCase(gate: .ambiguous, noProject: false, nav: nil, inbox: nil, workbench: nil, newInBar: maxCount, newTotal: nil, hasReference: false, windowCountOnFallback: nil, windowValidOnFallback: nil),
            PreTapCase(gate: .notHittable, noProject: false, nav: 0, inbox: 1, workbench: 1, newInBar: 0, newTotal: 0, hasReference: true, windowCountOnFallback: 1, windowValidOnFallback: 1),
            PreTapCase(gate: .notHittable, noProject: false, nav: nil, inbox: nil, workbench: nil, newInBar: 0, newTotal: nil, hasReference: false, windowCountOnFallback: nil, windowValidOnFallback: nil),
            PreTapCase(gate: .none, noProject: false, nav: nil, inbox: nil, workbench: nil, newInBar: nil, newTotal: nil, hasReference: false, windowCountOnFallback: nil, windowValidOnFallback: nil),
        ]
        for entry in preTapCases {
            for backTapped in [false, true] {
                // When `hasReference`, `backTapped == false` models WebView-first reference
                // (`window_* = unknown`, `web_w/h` set), while `backTapped == true` models the
                // unique-valid-window fallback (`web_w/h = unknown`, `window_*` set).
                let useWindowFallback = entry.hasReference && backTapped
                let useWebReference = entry.hasReference && !backTapped
                let winCount: Int? = entry.gate == .invalidWindow
                    ? (backTapped ? maxCount : entry.windowCountOnFallback)
                    : (useWindowFallback ? entry.windowCountOnFallback : nil)
                let winValidCount: Int? = entry.gate == .invalidWindow
                    ? (backTapped ? maxCount : entry.windowValidOnFallback)
                    : (useWindowFallback ? entry.windowValidOnFallback : nil)
                for landingBy in RehearsalOpenConversationLandingBy.allCases {
                    let diag = RehearsalOpenConversationDiagnostic(
                        navContainers: entry.nav,
                        inboxItems: entry.inbox,
                        workbenchLinks: entry.workbench,
                        newInBar: entry.newInBar,
                        newTotal: entry.newTotal,
                        lookupPath: .none,
                        centerTapped: false,
                        sheetTitleSeen: false,
                        sheetErrorSeen: false,
                        noProjectSeen: entry.noProject,
                        lastUnmet: entry.gate,
                        plusTapReturned: .unknown,
                        sheetReady: .unknown,
                        backTappedFirst: backTapped,
                        landingBy: landingBy,
                        windowCount: winCount,
                        windowValidCount: winValidCount,
                        windowW: useWindowFallback ? .pt(maxMetric) : .unknown,
                        windowH: useWindowFallback ? .pt(maxMetric) : .unknown,
                        webW: useWebReference ? .pt(440) : .unknown,
                        webH: useWebReference ? .pt(956) : .unknown,
                        inboxFrame: entry.hasReference ? (backTapped ? maxRect : minRect) : .unknown,
                        workbenchFrame: entry.hasReference ? (backTapped ? maxRect : .rect(x: 31, y: 94, w: 70, h: 56)) : .unknown,
                        new1Frame: entry.hasReference ? (backTapped ? maxRect : .rect(x: 50, y: 65, w: 64, h: 32)) : .unknown,
                        new2Frame: entry.hasReference ? (backTapped ? maxRect : .unknown) : .unknown
                    )
                    print(RehearsalRecordFormatter.formatRecord(
                        step: .openConversation,
                        result: .failed,
                        ms: backTapped ? RehearsalRecordFormatter.maxMilliseconds : 0,
                        detail: .newConversationUnavailable,
                        openConversationDiagnostic: diag,
                        issuesBefore: nil
                    ))
                    // For continued (`issues_before=...`) rows, Python prepends the first
                    // `passed_with_issue` anchor (`landing=workbench_member` -> `landing_by=tabbar`).
                    if landingBy == .tabbar {
                        print(RehearsalRecordFormatter.formatRecord(
                            step: .openConversation,
                            result: .failed,
                            ms: RehearsalRecordFormatter.maxMilliseconds,
                            detail: .newConversationUnavailable,
                            openConversationDiagnostic: diag,
                            issuesBefore: 1
                        ))
                    }
                }
            }
        }

        // 2. Tap attempted but not returned (`center_tapped=true`, `plus_tap_returned=false`,
        //    `sheet_ready=unknown`, `last_unmet=tap_not_returned`) across active lookup paths
        //    (`name`, `row_geometry`, `coordinate`) plus historical `semantic_nav` coverage.
        let nonNonePaths: [RehearsalOpenConversationLookupPath] = [.name, .semanticNav, .rowGeometry, .coordinate]
        for path in nonNonePaths {
            for backTapped in [false, true] {
                let isRow = path == .rowGeometry
                let isCoord = path == .coordinate
                let coordHasPrior = isCoord && !backTapped
                let rowUseWindowFallback = isRow && backTapped
                let hasFrames = isRow || coordHasPrior
                let navCount: Int? = path == .semanticNav ? 1 : (isRow || coordHasPrior ? 0 : nil)
                let anchorCount: Int? = (path == .semanticNav || isRow || coordHasPrior) ? 1 : nil
                let newInBar: Int? = isCoord ? (coordHasPrior ? 0 : nil) : 1
                let newTotal: Int? = isRow ? 1 : (coordHasPrior ? 0 : nil)
                for landingBy in RehearsalOpenConversationLandingBy.allCases {
                    if path == .coordinate && landingBy == .unknown { continue }
                    let diag = RehearsalOpenConversationDiagnostic(
                        navContainers: navCount,
                        inboxItems: anchorCount,
                        workbenchLinks: anchorCount,
                        newInBar: newInBar,
                        newTotal: newTotal,
                        lookupPath: path,
                        centerTapped: true,
                        sheetTitleSeen: false,
                        sheetErrorSeen: false,
                        noProjectSeen: false,
                        lastUnmet: .tapNotReturned,
                        plusTapReturned: .false,
                        sheetReady: .unknown,
                        backTappedFirst: backTapped,
                        landingBy: landingBy,
                        windowCount: rowUseWindowFallback ? 1 : nil,
                        windowValidCount: rowUseWindowFallback ? 1 : nil,
                        windowW: rowUseWindowFallback ? .pt(440) : .unknown,
                        windowH: rowUseWindowFallback ? .pt(956) : .unknown,
                        webW: (isRow && !rowUseWindowFallback) || coordHasPrior ? .pt(440) : .unknown,
                        webH: (isRow && !rowUseWindowFallback) || coordHasPrior ? .pt(956) : .unknown,
                        inboxFrame: hasFrames ? .rect(x: 11, y: 94, w: 70, h: 56) : .unknown,
                        workbenchFrame: hasFrames ? .rect(x: 31, y: 94, w: 70, h: 56) : .unknown,
                        new1Frame: isRow ? .rect(x: 50, y: 94, w: 48, h: 48) : .unknown,
                        new2Frame: .unknown
                    )
                    print(RehearsalRecordFormatter.formatRecord(
                        step: .openConversation,
                        result: .failed,
                        ms: 500,
                        detail: .newConversationUnavailable,
                        openConversationDiagnostic: diag,
                        issuesBefore: nil
                    ))
                    if landingBy == .tabbar {
                        print(RehearsalRecordFormatter.formatRecord(
                            step: .openConversation,
                            result: .failed,
                            ms: 500,
                            detail: .newConversationUnavailable,
                            openConversationDiagnostic: diag,
                            issuesBefore: 1
                        ))
                    }
                }
            }
        }

        // 3. Post-tap sheet failures (`center_tapped=true`, `plus_tap_returned=true`) across
        //    `name`, `semantic_nav` (historical), `row_geometry`, and `coordinate`, all 8
        //    coexistence combinations of `(sheet_title_seen, sheet_error_seen, no_project_seen)`,
        //    every post-tap `last_unmet` (including `sheet_not_opened` on `coordinate` when no
        //    title/error/no_project appeared), and `sheet_ready` in `{false, unknown}`.
        for path in nonNonePaths {
            let isRow = path == .rowGeometry
            let isCoord = path == .coordinate
            for mask in 0..<8 {
                let titleSeen = (mask & 1) != 0
                let errorSeen = (mask & 2) != 0
                let noProjectSeen = (mask & 4) != 0
                let gates: [RehearsalOpenConversationUnmetGate]
                if noProjectSeen {
                    gates = [.noProject]
                } else if errorSeen {
                    gates = [.sheetError]
                } else if !titleSeen {
                    gates = isCoord ? [.sheetNotOpened] : [.sheetTitle]
                } else {
                    gates = [.composerNotReady, .sendNotDisabled, .sendElsewhere]
                }
                for gate in gates {
                    let baseDiag = RehearsalOpenConversationDiagnostic(
                        navContainers: path == .semanticNav ? 1 : (isRow || isCoord ? 0 : nil),
                        inboxItems: (path == .semanticNav || isRow || isCoord) ? 1 : nil,
                        workbenchLinks: (path == .semanticNav || isRow || isCoord) ? 1 : nil,
                        newInBar: isCoord ? 0 : 1,
                        newTotal: isRow ? 2 : (isCoord ? 0 : nil),
                        lookupPath: path,
                        centerTapped: true,
                        sheetTitleSeen: titleSeen,
                        sheetErrorSeen: errorSeen,
                        noProjectSeen: noProjectSeen,
                        lastUnmet: gate,
                        plusTapReturned: .true,
                        sheetReady: .false,
                        backTappedFirst: false,
                        landingBy: .composer,
                        windowCount: nil,
                        windowValidCount: nil,
                        windowW: .unknown,
                        windowH: .unknown,
                        webW: (isRow || isCoord) ? .pt(440) : .unknown,
                        webH: (isRow || isCoord) ? .pt(956) : .unknown,
                        inboxFrame: (isRow || isCoord) ? .rect(x: 11, y: 94, w: 70, h: 56) : .unknown,
                        workbenchFrame: (isRow || isCoord) ? .rect(x: 31, y: 94, w: 70, h: 56) : .unknown,
                        new1Frame: isRow ? .rect(x: 50, y: 65, w: 64, h: 32) : .unknown,
                        new2Frame: isRow ? .rect(x: 50, y: 94, w: 48, h: 48) : .unknown
                    )
                    print(RehearsalRecordFormatter.formatRecord(
                        step: .openConversation,
                        result: .failed,
                        ms: 16_800,
                        detail: .newConversationUnavailable,
                        openConversationDiagnostic: baseDiag,
                        issuesBefore: nil
                    ))
                    // Continued row (`issues_before=1`): for `row_geometry` exercises unique-window
                    // fallback max-width bounds; for `coordinate` exercises all-unknown prior sample.
                    let continuedDiag = RehearsalOpenConversationDiagnostic(
                        navContainers: isCoord ? nil : baseDiag.navContainers,
                        inboxItems: isCoord ? nil : baseDiag.inboxItems,
                        workbenchLinks: isCoord ? nil : baseDiag.workbenchLinks,
                        newInBar: isCoord ? nil : baseDiag.newInBar,
                        newTotal: isRow ? maxCount : nil,
                        lookupPath: baseDiag.lookupPath,
                        centerTapped: baseDiag.centerTapped,
                        sheetTitleSeen: baseDiag.sheetTitleSeen,
                        sheetErrorSeen: baseDiag.sheetErrorSeen,
                        noProjectSeen: baseDiag.noProjectSeen,
                        lastUnmet: baseDiag.lastUnmet,
                        plusTapReturned: baseDiag.plusTapReturned,
                        sheetReady: baseDiag.sheetReady,
                        backTappedFirst: true,
                        landingBy: .tabbar,
                        windowCount: isRow ? 1 : nil,
                        windowValidCount: isRow ? 1 : nil,
                        windowW: isRow ? .pt(maxMetric) : .unknown,
                        windowH: isRow ? .pt(maxMetric) : .unknown,
                        webW: .unknown,
                        webH: .unknown,
                        inboxFrame: isRow ? maxRect : .unknown,
                        workbenchFrame: isRow ? maxRect : .unknown,
                        new1Frame: isRow ? maxRect : .unknown,
                        new2Frame: isRow ? maxRect : .unknown
                    )
                    print(RehearsalRecordFormatter.formatRecord(
                        step: .openConversation,
                        result: .failed,
                        ms: RehearsalRecordFormatter.maxMilliseconds,
                        detail: .newConversationUnavailable,
                        openConversationDiagnostic: continuedDiag,
                        issuesBefore: 1
                    ))
                }
            }
            // Post-tap unsampled sheet timeout (`sheet_ready=unknown`, `last_unmet=none`) + bounds
            for count in countSamples {
                let isNamePath = path == .name
                let useWinFallback = isRow && count == maxCount
                let diag = RehearsalOpenConversationDiagnostic(
                    navContainers: isNamePath ? nil : (isCoord && count == 0 ? nil : count),
                    inboxItems: isNamePath ? nil : (isCoord && count == 0 ? nil : count),
                    workbenchLinks: isNamePath ? nil : (isCoord && count == 0 ? nil : count),
                    newInBar: isNamePath ? 1 : (isCoord ? (count == 0 ? nil : 0) : max(1, count)),
                    newTotal: isRow ? max(1, count) : (isCoord && count > 0 ? count : nil),
                    lookupPath: path,
                    centerTapped: true,
                    sheetTitleSeen: false,
                    sheetErrorSeen: false,
                    noProjectSeen: false,
                    lastUnmet: .none,
                    plusTapReturned: .true,
                    sheetReady: .unknown,
                    backTappedFirst: count == maxCount,
                    landingBy: .tabbar,
                    windowCount: useWinFallback ? 1 : nil,
                    windowValidCount: useWinFallback ? 1 : nil,
                    windowW: useWinFallback ? .pt(maxMetric) : .unknown,
                    windowH: useWinFallback ? .pt(maxMetric) : .unknown,
                    webW: isRow && !useWinFallback ? .pt(count == 0 ? 0 : maxMetric) : .unknown,
                    webH: isRow && !useWinFallback ? .pt(count == 0 ? 0 : maxMetric) : .unknown,
                    inboxFrame: isRow ? (count == 0 ? minRect : maxRect) : .unknown,
                    workbenchFrame: isRow ? (count == 0 ? minRect : maxRect) : .unknown,
                    new1Frame: isRow ? (count == 0 ? minRect : maxRect) : .unknown,
                    new2Frame: isRow ? (count == 0 ? minRect : maxRect) : .unknown
                )
                print(RehearsalRecordFormatter.formatRecord(
                    step: .openConversation,
                    result: .failed,
                    ms: count == 0 ? 0 : RehearsalRecordFormatter.maxMilliseconds,
                    detail: .newConversationUnavailable,
                    openConversationDiagnostic: diag,
                    issuesBefore: count == maxCount ? 1 : nil
                ))
            }
        }

        // 4. Primary home-composer failure diagnostics (`entry=home_composer`): all tab-bar,
        //    window, and geometry fields remain `unknown`; `center_tapped=false`,
        //    `lookup_path=none`, `sheet_title_seen=false`, `plus_tap_returned=unknown`,
        //    `sheet_ready=unknown`, covering every valid home-composer `last_unmet` gate.
        let homeFailureCases: [(RehearsalOpenConversationUnmetGate, Bool, Bool)] = [
            (.noProject, true, false),
            (.sheetError, false, true),
            (.ambiguous, false, false),
            (.composerNotReady, false, false),
            (.sendNotDisabled, false, false),
            (.none, false, false),
        ]
        for (gate, noProject, sheetError) in homeFailureCases {
            for backTapped in [false, true] {
                for landingBy in RehearsalOpenConversationLandingBy.allCases {
                    let diag = RehearsalOpenConversationDiagnostic(
                        entry: .homeComposer,
                        navContainers: nil,
                        inboxItems: nil,
                        workbenchLinks: nil,
                        newInBar: nil,
                        newTotal: nil,
                        lookupPath: .none,
                        centerTapped: false,
                        sheetTitleSeen: false,
                        sheetErrorSeen: sheetError,
                        noProjectSeen: noProject,
                        lastUnmet: gate,
                        plusTapReturned: .unknown,
                        sheetReady: .unknown,
                        backTappedFirst: backTapped,
                        landingBy: landingBy
                    )
                    print(RehearsalRecordFormatter.formatRecord(
                        step: .openConversation,
                        result: .failed,
                        ms: backTapped ? RehearsalRecordFormatter.maxMilliseconds : 0,
                        detail: .newConversationUnavailable,
                        openConversationDiagnostic: diag,
                        issuesBefore: nil
                    ))
                    if landingBy == .tabbar {
                        print(RehearsalRecordFormatter.formatRecord(
                            step: .openConversation,
                            result: .failed,
                            ms: RehearsalRecordFormatter.maxMilliseconds,
                            detail: .newConversationUnavailable,
                            openConversationDiagnostic: diag,
                            issuesBefore: 1
                        ))
                    }
                }
            }
        }

        // 5. Verify presence guard: `open_conversation` passed/test_issue/skipped NEVER emit the
        //    diagnostic group even if a non-nil diagnostic struct is passed to `formatRecord`, and
        //    `test_issue`/`skipped` NEVER emit `entry=` even when `openConversationEntry` is passed.
        let guardStepIssue = RehearsalStepIssueDiagnostic(
            issueType: .system,
            issueClass: .snapshotTimeout,
            issueRawType: .code(2),
            issueRawValue: .value(2),
            firstStep: .openConversation,
            firstPhase: .stepBody
        )
        for entry in RehearsalConversationEntry.allCases {
            print(RehearsalRecordFormatter.formatRecord(
                step: .openConversation,
                result: .passed,
                ms: 42,
                detail: .ok,
                openConversationEntry: entry,
                openConversationDiagnostic: defaultOpenConversationDiag,
                issuesBefore: nil
            ))
        }
        for (result, detail) in [
            (RehearsalResult.failed, RehearsalDetail.testIssue),
            (.skipped, .afterFailure),
        ] {
            print(RehearsalRecordFormatter.formatRecord(
                step: .openConversation,
                result: result,
                ms: 42,
                detail: detail,
                openConversationEntry: .homeComposer,
                openConversationDiagnostic: defaultOpenConversationDiag,
                stepIssue: (result == .failed && detail == .testIssue) ? guardStepIssue : nil,
                issuesBefore: nil
            ))
        }
    }

    private static func emitFingerprintBars() {
        let allBars = RehearsalBarKind.allCases
        let allNavs = RehearsalNavKind.allCases
        let totalBarMasks = 1 << allBars.count
        for mask in 0..<totalBarMasks {
            var bars: [RehearsalBarKind] = []
            bars.reserveCapacity(allBars.count)
            for (index, bar) in allBars.enumerated() where (mask & (1 << index)) != 0 {
                bars.append(bar)
            }
            let fp = RehearsalLandingFingerprint(
                barKinds: bars,
                navKinds: allNavs,
                composerExists: false,
                keyboardUp: false,
                listenerFailure: false,
                openTimeout: false,
                webError: false
            )
            let obs = RehearsalOpenInstanceObservation(
                issuePhase: .landingProbe,
                issueType: .unmatchedExpected,
                issueClass: .axCannotComplete,
                issueLine: .absent,
                issueInTestFile: .unknown,
                issueRawType: .other,
                issueRawValue: .absent,
                issueCallsite: .consentRecheck,
                issueFirstStep: .openInstance,
                issueFirstPhase: .landingProbe,
                axIssues: RehearsalRecordFormatter.maxAXIssues,
                consentTapped: false,
                consentOutcome: .notPassed,
                rowTapReturned: true,
                postTapNav: .stillList,
                landingReads: 3,
                landing: .welcomeOrList,
                accountSignedIn: .unknown,
                observation: .axIssue,
                fingerprint: fp
            )
            print(RehearsalRecordFormatter.formatRecord(
                step: .openInstance,
                result: .failed,
                ms: RehearsalRecordFormatter.maxMilliseconds,
                detail: .testIssue,
                observation: obs
            ))
        }
    }

    private static func emitFingerprintNavBools() {
        let allBars = RehearsalBarKind.allCases
        let allNavs = RehearsalNavKind.allCases
        let totalNavMasks = 1 << allNavs.count
        for navMask in 0..<totalNavMasks {
            var navs: [RehearsalNavKind] = []
            navs.reserveCapacity(allNavs.count)
            for (index, nav) in allNavs.enumerated() where (navMask & (1 << index)) != 0 {
                navs.append(nav)
            }
            for boolMask in 0..<32 {
                let fp = RehearsalLandingFingerprint(
                    barKinds: allBars,
                    navKinds: navs,
                    composerExists: (boolMask & 1) != 0,
                    keyboardUp: (boolMask & 2) != 0,
                    listenerFailure: (boolMask & 4) != 0,
                    openTimeout: (boolMask & 8) != 0,
                    webError: (boolMask & 16) != 0
                )
                let obs = RehearsalOpenInstanceObservation(
                    issuePhase: .landingProbe,
                    issueType: .unmatchedExpected,
                    issueClass: .axCannotComplete,
                    issueLine: .absent,
                    issueInTestFile: .unknown,
                    issueRawType: .other,
                    issueRawValue: .absent,
                    issueCallsite: .consentRecheck,
                    issueFirstStep: .openInstance,
                    issueFirstPhase: .landingProbe,
                    axIssues: RehearsalRecordFormatter.maxAXIssues,
                    consentTapped: false,
                    consentOutcome: .notPassed,
                    rowTapReturned: true,
                    postTapNav: .stillList,
                    landingReads: 3,
                    landing: .welcomeOrList,
                    accountSignedIn: .unknown,
                    observation: .axIssue,
                    fingerprint: fp
                )
                print(RehearsalRecordFormatter.formatRecord(
                    step: .openInstance,
                    result: .failed,
                    ms: RehearsalRecordFormatter.maxMilliseconds,
                    detail: .testIssue,
                    observation: obs
                ))
            }
        }
    }

    private static func emitLateTestIssuePromotions() {
        let nonNoneIssueTypes = RehearsalOpenIssueType.allCases.filter { $0 != .none }
        let sources: [RehearsalOpenInstanceObservation] = [
            // Late issue after passed `workbench_member` with consent passed -> downgraded to `not_passed`, no `observation`/`landing_reads`
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: 3,
                consentTapped: true, consentOutcome: .passed, rowTapReturned: true, postTapNav: .leftList,
                landingReads: nil, landing: .workbenchMember, accountSignedIn: nil, observation: nil, fingerprint: nil
            ),
            // Late issue after passed `workbench` without consent -> stays `not_shown`, no `observation`/`landing_reads`
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: 0,
                consentTapped: false, consentOutcome: .notShown, rowTapReturned: true, postTapNav: .leftList,
                landingReads: nil, landing: .workbench, accountSignedIn: nil, observation: nil, fingerprint: nil
            ),
            // Late issue after transient-consent fail-closed `wrong_landing` (absent + max fp)
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: 2,
                consentTapped: false, consentOutcome: .notPassed, rowTapReturned: true, postTapNav: .leftList,
                landingReads: nil, landing: .workbenchMember, accountSignedIn: nil, observation: .valid, fingerprint: nil
            ),
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: RehearsalRecordFormatter.maxAXIssues,
                consentTapped: false, consentOutcome: .notPassed, rowTapReturned: true, postTapNav: .leftList,
                landingReads: nil, landing: .workbench, accountSignedIn: nil, observation: .valid, fingerprint: maxFingerprint
            ),
            // Late issue after non-workbench `wrong_landing` (`valid` + max fp, and `ax_issue` + absent fp)
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: 2,
                consentTapped: false, consentOutcome: .notShown, rowTapReturned: true, postTapNav: .stillList,
                landingReads: nil, landing: .other, accountSignedIn: .true, observation: .valid, fingerprint: maxFingerprint
            ),
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: RehearsalRecordFormatter.maxAXIssues,
                consentTapped: true, consentOutcome: .notPassed, rowTapReturned: true, postTapNav: .unknown,
                landingReads: nil, landing: .unread, accountSignedIn: .unknown, observation: .axIssue, fingerprint: nil
            ),
            // Late issue after pre-tap `not_hittable` -> no `landing`/`account`/`observation`/`fingerprint`
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: 0,
                consentTapped: false, consentOutcome: .notShown, rowTapReturned: false, postTapNav: .unknown,
                landingReads: nil, landing: nil, accountSignedIn: nil, observation: nil, fingerprint: nil
            ),
            // Late issue demoting a `passed_with_issue` observation into `step_finalize`
            RehearsalOpenInstanceObservation(
                issuePhase: .landingProbe, issueType: .unknownType, issueClass: .unrecognized,
                issueLine: .line(42), issueInTestFile: .true, issueRawType: .code(2), issueRawValue: .value(2),
                issueCallsite: .pageClassify, issueFirstStep: .openInstance, issueFirstPhase: .landingProbe,
                axIssues: 1, consentTapped: true, consentOutcome: .passed, rowTapReturned: true, postTapNav: .leftList,
                landingReads: nil, landing: .workbenchMember, accountSignedIn: nil, observation: .valid, fingerprint: nil
            ),
        ]
        for (idx, obs) in sources.enumerated() {
            let kind = nonNoneIssueTypes[idx % nonNoneIssueTypes.count]
            let cls = RehearsalOpenIssueClass.allCases[idx % RehearsalOpenIssueClass.allCases.count]
            let rawType = RehearsalIssueRawType.allCases[idx % RehearsalIssueRawType.allCases.count]
            let rawVal: RehearsalIssueRawValue
            switch rawType {
            case .code(let v): rawVal = .value(v)
            case .other: rawVal = .absent
            }
            let promoted = obs.promotedForLateTestIssue(
                issueType: kind,
                issueClass: cls,
                issueLine: idx == 0 ? .absent : .line(idx + 1),
                issueInTestFile: RehearsalIssueInTestFile.allCases[idx % RehearsalIssueInTestFile.allCases.count],
                issueRawType: rawType,
                issueRawValue: rawVal,
                issueCallsite: RehearsalOpenIssueCallsite.allCases[idx % RehearsalOpenIssueCallsite.allCases.count],
                issueFirstStep: .openInstance,
                issueFirstPhase: .stepFinalize
            )
            print(RehearsalRecordFormatter.formatRecord(
                step: .openInstance,
                result: .failed,
                ms: obs.fingerprint == nil ? 0 : RehearsalRecordFormatter.maxMilliseconds,
                detail: .testIssue,
                observation: promoted
            ))
        }
        // Also cover all 7 non-none `issue_type`s (incl. `unknown_type`) x 9 `issue_class`es on `.stepFinalize`
        for issueType in nonNoneIssueTypes {
            for issueClass in RehearsalOpenIssueClass.allCases {
                let promoted = sources[0].promotedForLateTestIssue(
                    issueType: issueType,
                    issueClass: issueClass,
                    issueLine: .absent,
                    issueInTestFile: .unknown,
                    issueRawType: .other,
                    issueRawValue: .absent,
                    issueCallsite: .other,
                    issueFirstStep: .openInstance,
                    issueFirstPhase: .stepFinalize
                )
                print(RehearsalRecordFormatter.formatRecord(
                    step: .openInstance,
                    result: .failed,
                    ms: RehearsalRecordFormatter.maxMilliseconds,
                    detail: .testIssue,
                    observation: promoted
                ))
            }
        }
    }

    /// Emits closed-set `send_message` `failed/no_bubble` diagnostic wire rows covering:
    /// early `create_failed` (`source=wait`), normal timeout (`source=probe`) across 3 distinct
    /// progression phases (`5`/`15`/`30`), deferred composer detail on `first_unmet=composer_cleared`
    /// (`value_state`, `placeholder_state`, `equals_ax_placeholder`, `matches_known_chat_placeholder`,
    /// `equals_draft`, `value_contains_marker`, `composer_len`, optional `composer_match_kind`),
    /// boundary recovery (`30:ready` -> `first_unmet=unknown`), prior-gate/read-issue `unknown` cases,
    /// clock-jump skipped checkpoints, saturated `marker_static=9`, exact ordering with
    /// `issues_before=1`, widest reachable line, and presence guard proving non-`no_bubble` outcomes
    /// emit no snapshot.
    private static func emitSendDiagnostics() {
        let diagSamples: [(ms: Int, diag: RehearsalSendMessageDiagnostic, issuesBefore: Int?)] = [
            // 1. Early `create_failed` (`source=wait`): all unread final fields `unknown`, `30:unknown`.
            (2_100, .earlyCreateFailed(trace5: .unknown, trace15: .unknown), nil),
            (8_400, .earlyCreateFailed(trace5: .sheetOpen, trace15: .unknown), nil),
            (19_200, .earlyCreateFailed(trace5: .sheetOpen, trace15: .chatBack), 1),

            // 2. Normal 30s timeout (`source=probe`) across distinct 5/15/30 progression stages.
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .true, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .chatBack
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .composerCleared,
                composerDiagnostic: RehearsalSendComposerDiagnostic(
                    valueState: .text,
                    placeholderState: .absent,
                    equalsAXPlaceholder: .unknown,
                    matchesKnownChatPlaceholder: .true,
                    equalsDraft: .false,
                    valueContainsMarker: .false,
                    composerLen: .medium,
                    valueWhitespaceOnly: .false,
                    valueLenExact: .fourPlus,
                    matchKind: .textView
                )
            ), 1),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .composerCleared,
                composerDiagnostic: RehearsalSendComposerDiagnostic(
                    valueState: .text,
                    placeholderState: .absent,
                    equalsAXPlaceholder: .unknown,
                    matchesKnownChatPlaceholder: .false,
                    equalsDraft: .false,
                    valueContainsMarker: .false,
                    composerLen: .small,
                    valueWhitespaceOnly: .true,
                    valueLenExact: .one,
                    matchKind: .textView
                )
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .composerCleared,
                composerDiagnostic: RehearsalSendComposerDiagnostic(
                    valueState: .text,
                    placeholderState: .absent,
                    equalsAXPlaceholder: .unknown,
                    matchesKnownChatPlaceholder: .false,
                    equalsDraft: .false,
                    valueContainsMarker: .false,
                    composerLen: .small,
                    valueWhitespaceOnly: .true,
                    valueLenExact: .three,
                    matchKind: .textView
                )
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .composerCleared,
                composerDiagnostic: RehearsalSendComposerDiagnostic(
                    valueState: .text,
                    placeholderState: .present,
                    equalsAXPlaceholder: .true,
                    matchesKnownChatPlaceholder: .true,
                    equalsDraft: .false,
                    valueContainsMarker: .false,
                    composerLen: .large,
                    valueWhitespaceOnly: .false,
                    valueLenExact: .fourPlus,
                    matchKind: .textField
                )
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .composerCleared,
                composerDiagnostic: RehearsalSendComposerDiagnostic(
                    valueState: .text,
                    placeholderState: .present,
                    equalsAXPlaceholder: .false,
                    matchesKnownChatPlaceholder: .false,
                    equalsDraft: .true,
                    valueContainsMarker: .true,
                    composerLen: .large,
                    valueWhitespaceOnly: .false,
                    valueLenExact: .fourPlus,
                    matchKind: .ambiguous
                )
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .composerCleared,
                composerDiagnostic: RehearsalSendComposerDiagnostic(
                    valueState: .empty,
                    placeholderState: .present,
                    equalsAXPlaceholder: .false,
                    matchesKnownChatPlaceholder: .false,
                    equalsDraft: .false,
                    valueContainsMarker: .false,
                    composerLen: .zero,
                    valueWhitespaceOnly: .true,
                    valueLenExact: .zero,
                    matchKind: .noMatch
                )
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .composerCleared,
                composerDiagnostic: RehearsalSendComposerDiagnostic(
                    valueState: .nilValue,
                    placeholderState: .absent,
                    equalsAXPlaceholder: .unknown,
                    matchesKnownChatPlaceholder: .unknown,
                    equalsDraft: .unknown,
                    valueContainsMarker: .unknown,
                    composerLen: .unknown,
                    valueWhitespaceOnly: .unknown,
                    valueLenExact: .unknown,
                    matchKind: nil
                )
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .composerCleared,
                composerDiagnostic: RehearsalSendComposerDiagnostic(
                    valueState: .text,
                    placeholderState: .unknown,
                    equalsAXPlaceholder: .unknown,
                    matchesKnownChatPlaceholder: .false,
                    equalsDraft: .false,
                    valueContainsMarker: .false,
                    composerLen: .small,
                    valueWhitespaceOnly: .false,
                    valueLenExact: .two,
                    matchKind: nil
                )
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .composerCleared,
                composerDiagnostic: .allUnknown
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .true, chatBack: .false, composerEmpty: .unknown, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .sheetOpen
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .false, composerEmpty: .unknown, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .chatBack
            ), nil),
            (30_050, .fromTimeoutProbe(
                sheetVisible: .true, chatBack: .false, composerEmpty: .unknown, markerCount: 0,
                createFailed: .true, trace5: .sheetOpen, trace15: .createFailed
            ), nil),

            // 3. Boundary recovery (`30:ready` -> `first_unmet=unknown`; failure NEVER turns green!)
            //    and saturated `marker_count=9` (clamped from 15).
            (30_100, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .true, markerCount: 1,
                createFailed: .false, trace5: .chatBack, trace15: .marker
            ), nil),
            (30_100, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .true, markerCount: 15,
                createFailed: .false, trace5: .sheetOpen, trace15: .marker
            ), 1),

            // 4. Read-issue / missing-evidence / unlocated-composer / clock-jump `unknown` cases.
            (30_200, .fromTimeoutProbe(
                sheetVisible: .unknown, chatBack: .unknown, composerEmpty: .unknown, markerCount: nil,
                createFailed: .unknown, trace5: .unknown, trace15: .unknown
            ), nil),
            (30_200, .fromTimeoutProbe(
                sheetVisible: .true, chatBack: .false, composerEmpty: .false, markerCount: 0,
                createFailed: .unknown, trace5: .unknown, trace15: .unknown
            ), nil),
            (30_200, .fromTimeoutProbe(
                sheetVisible: .unknown, chatBack: .false, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .unknown, trace15: .chatBack
            ), nil),
            (30_200, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .unknown, composerEmpty: .false, markerCount: 0,
                createFailed: .false, trace5: .sheetOpen, trace15: .unknown
            ), nil),
            (30_200, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .unknown, markerCount: 0,
                createFailed: .false, trace5: .unknown, trace15: .unknown
            ), nil),
            (30_200, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .true, markerCount: nil,
                createFailed: .false, trace5: .unknown, trace15: .marker
            ), nil),
            (30_200, .fromTimeoutProbe(
                sheetVisible: .true, chatBack: .false, composerEmpty: .unknown, markerCount: 0,
                createFailed: .false, trace5: .unknown, trace15: .unknown
            ), nil),

            // Missed +30 start window after valid +5/+15: all-unknown timeout snapshot (`30:unknown`).
            (35_400, .fromTimeoutProbe(
                sheetVisible: .unknown, chatBack: .unknown, composerEmpty: .unknown, markerCount: nil,
                createFailed: .unknown, trace5: .sheetOpen, trace15: .chatBack
            ), nil),

            // 5. Widest reachable `send_message failed/no_bubble` line under admitted protocol:
            //    `composer_cleared` + 3x `composer_cleared` trace + `issues_before=1` + all-unknown
            //    comparisons (`value_state=non_text`, `placeholder_state=unknown`) + widest valid
            //    `composer_match_kind=text_field`.
            (RehearsalRecordFormatter.maxMilliseconds, .fromTimeoutProbe(
                sheetVisible: .false, chatBack: .true, composerEmpty: .false, markerCount: nil,
                createFailed: .false, trace5: .composerCleared, trace15: .composerCleared,
                composerDiagnostic: RehearsalSendComposerDiagnostic(
                    valueState: .nonText,
                    placeholderState: .unknown,
                    equalsAXPlaceholder: .unknown,
                    matchesKnownChatPlaceholder: .unknown,
                    equalsDraft: .unknown,
                    valueContainsMarker: .unknown,
                    composerLen: .unknown,
                    valueWhitespaceOnly: .unknown,
                    valueLenExact: .unknown,
                    matchKind: .textField
                )
            ), 1),
        ]

        for (idx, sample) in diagSamples.enumerated() {
            let emptyBy: RehearsalComposerEmptyBy
            if sample.diag.source == .wait {
                emptyBy = .unknown
            } else if sample.diag.firstUnmet == .composerCleared {
                emptyBy = .notEmpty
            } else if sample.diag.firstUnmet == .marker || sample.diag.trace30 == .ready {
                emptyBy = .whitespace
            } else {
                emptyBy = .unknown
            }
            let sendBy: RehearsalSendBy = (idx < diagSamples.count - 1 && idx % 2 == 1) ? .coordinate : .hittable
            let sendGeom: RehearsalSendTapGeometry = (sendBy == .coordinate)
                ? defaultSendTapGeometry
                : (idx == diagSamples.count - 1 ? .allUnknown(beforeTapShot: .withheld) : RehearsalSendTapGeometry(
                    sendTapX: .pt(396),
                    sendTapY: .pt(548),
                    sendFrameX: .pt(376),
                    sendFrameY: .pt(528),
                    sendFrameW: .pt(40),
                    sendFrameH: .pt(40),
                    windowW: .pt(440),
                    windowH: .pt(956),
                    sendFrameSettled: .false,
                    sendBeforeTapShot: .withheld
                ))
            print(RehearsalRecordFormatter.formatRecord(
                step: .sendMessage,
                result: .failed,
                ms: sample.ms,
                detail: .noBubble,
                sendMessageDiagnostic: sample.diag,
                sendComposerEmptyBy: emptyBy,
                sendBy: sendBy,
                sendTapGeometry: sendGeom,
                issuesBefore: sample.issuesBefore
            ))
        }

        // 6. Passed `send_message` across all 4 positive `composer_empty_by` reasons (incl. `whitespace`)
        //    and both `send_by` modes (`hittable`, `coordinate`)
        //    + presence guard proving non-`no_bubble` outcomes emit NO send/composer diagnostic group,
        //    `not_hittable` forces `send_by=hittable`, `skipped` omits `send_by`/geometry,
        //    `passed` + `send_by=hittable` omits geometry, `passed` + `send_by=coordinate` includes
        //    geometry, and non-pass/non-no_bubble outcomes force `composer_empty_by=unknown`.
        for reason in [
            RehearsalComposerEmptyBy.nilValue,
            .empty,
            .placeholder,
            .whitespace,
        ] {
            for mode in RehearsalSendBy.allCases {
                print(RehearsalRecordFormatter.formatRecord(
                    step: .sendMessage,
                    result: .passed,
                    ms: 42,
                    detail: .ok,
                    sendMessageDiagnostic: defaultSendMessageDiag,
                    sendComposerEmptyBy: reason,
                    sendBy: mode,
                    sendTapGeometry: mode == .coordinate ? defaultSendTapGeometry : nil,
                    issuesBefore: reason == .whitespace ? 1 : nil
                ))
            }
        }
        let guardStepIssue = RehearsalStepIssueDiagnostic(
            issueType: .system,
            issueClass: .snapshotTimeout,
            issueRawType: .code(2),
            issueRawValue: .value(2),
            firstStep: .sendMessage,
            firstPhase: .stepBody
        )
        for (result, detail) in [
            (RehearsalResult.failed, RehearsalDetail.notHittable),
            (.failed, .testIssue),
            (.skipped, .afterFailure),
        ] {
            print(RehearsalRecordFormatter.formatRecord(
                step: .sendMessage,
                result: result,
                ms: 42,
                detail: detail,
                sendMessageDiagnostic: defaultSendMessageDiag,
                sendNotHittableDiagnostic: defaultSendNotHittableDiag,
                sendComposerEmptyBy: .whitespace,
                sendBy: .coordinate,
                sendTapGeometry: defaultSendTapGeometry,
                stepIssue: (result == .failed && detail == .testIssue) ? guardStepIssue : nil,
                issuesBefore: nil
            ))
        }

        // 7. Closed `send_message result=failed detail=not_hittable` diagnostic rows covering
        //    all 4 stages (`composer_inspect`, `composer_tap`, `composer_draft`, `send_tap`),
        //    both targets (`composer`, `send_button`), all `composer_count` values (`0`, `1`,
        //    `ambiguous`, `unknown`), all 5 provenance tokens, fallback `nil` -> `allUnknown`,
        //    widest reachable `not_hittable` line (`composer_inspect` + 11x `budget_exhausted`),
        //    and presence guard proving `passed/ok` and `failed/no_bubble` omit the group.
        let notHittableSamples: [(Int, RehearsalSendNotHittableDiagnostic?, Int?)] = [
            // `composer_inspect` with ambiguous composer count and home cards present
            (1_200, RehearsalSendNotHittableDiagnostic(
                stage: .composerInspect,
                exists: .true,
                hittable: .false,
                enabled: .true,
                inWindow: .true,
                inViewport: .true,
                keyboardUp: .false,
                coveredByKeyboard: .false,
                coveredByTabbar: .false,
                coveredByCards: .true,
                composerCount: .ambiguous,
                homeCardsPresent: .true,
                scrollNeeded: .false
            ), nil),
            // `composer_tap` pushed below viewport bottom (`scroll_needed=true`) and overlapping tab bar
            (11_400, RehearsalSendNotHittableDiagnostic(
                stage: .composerTap,
                exists: .true,
                hittable: .false,
                enabled: .true,
                inWindow: .false,
                inViewport: .false,
                keyboardUp: .false,
                coveredByKeyboard: .false,
                coveredByTabbar: .true,
                coveredByCards: .false,
                composerCount: .one,
                homeCardsPresent: .true,
                scrollNeeded: .true
            ), 1),
            // `composer_draft` with 0 composers and mixed provenance reasons
            (6_800, RehearsalSendNotHittableDiagnostic(
                stage: .composerDraft,
                exists: .false,
                hittable: .unknown,
                enabled: .unknown,
                inWindow: .unknown,
                inViewport: .unknown,
                keyboardUp: .true,
                coveredByKeyboard: .unknown,
                coveredByTabbar: .false,
                coveredByCards: .false,
                composerCount: .zero,
                homeCardsPresent: .false,
                scrollNeeded: .unknown,
                unknownReasons: RehearsalSendNotHittableUnknownReasons(
                    exists: .known,
                    hittable: .queryError,
                    enabled: .lateIssue,
                    inWindow: .notAttempted,
                    inViewport: .notAttempted,
                    keyboardUp: .known,
                    coveredByKeyboard: .notAttempted,
                    coveredByTabbar: .known,
                    coveredByCards: .known,
                    composerCount: .known,
                    homeCardsPresent: .known,
                    scrollNeeded: .notAttempted
                )
            ), nil),
            // `send_tap` with Send obscured behind raised keyboard / QuickPath intro panel
            (14_927, defaultSendNotHittableDiag, 1),
            // `nil` diagnostic fallback -> `allUnknown(stage: .composerInspect)`
            (500, nil, nil),
            // Widest reachable `send_message failed not_hittable` line
            (RehearsalRecordFormatter.maxMilliseconds, RehearsalSendNotHittableDiagnostic(
                stage: .composerInspect,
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
                unknownReasons: RehearsalSendNotHittableUnknownReasons(
                    exists: .budgetExhausted,
                    hittable: .budgetExhausted,
                    enabled: .budgetExhausted,
                    inWindow: .budgetExhausted,
                    inViewport: .budgetExhausted,
                    keyboardUp: .budgetExhausted,
                    coveredByKeyboard: .budgetExhausted,
                    coveredByTabbar: .budgetExhausted,
                    coveredByCards: .budgetExhausted,
                    composerCount: .budgetExhausted,
                    homeCardsPresent: .budgetExhausted,
                    scrollNeeded: .budgetExhausted
                )
            ), 1),
        ]
        for (ms, diag, issuesBefore) in notHittableSamples {
            print(RehearsalRecordFormatter.formatRecord(
                step: .sendMessage,
                result: .failed,
                ms: ms,
                detail: .notHittable,
                sendNotHittableDiagnostic: diag,
                sendComposerEmptyBy: .whitespace,
                issuesBefore: issuesBefore
            ))
        }
        // Presence guard: `passed/ok` and `failed/no_bubble` omit `not_hittable` fields even if passed.
        print(RehearsalRecordFormatter.formatRecord(
            step: .sendMessage,
            result: .passed,
            ms: 42,
            detail: .ok,
            sendNotHittableDiagnostic: defaultSendNotHittableDiag,
            sendComposerEmptyBy: .empty
        ))
        print(RehearsalRecordFormatter.formatRecord(
            step: .sendMessage,
            result: .failed,
            ms: 42,
            detail: .noBubble,
            sendMessageDiagnostic: defaultSendMessageDiag,
            sendNotHittableDiagnostic: defaultSendNotHittableDiag,
            sendComposerEmptyBy: .empty
        ))
    }

    private static let defaultPreSheetSwitchAccountDiag = RehearsalAccountAndDataDiagnostic(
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

    private static let defaultPreSheetAvatarAccountDiag = RehearsalAccountAndDataDiagnostic(
        switchInstanceExists: .true,
        switchInstanceHittable: .true,
        avatarExists: .true,
        avatarHittable: .false,
        accountSheetOpen: .false,
        entryExists: .true,
        entryHittable: .false,
        entryEnabled: .false,
        entryInWindow: .true,
        windowCount: 2,
        windowValidCount: 1,
        sheetPresent: .false,
        keyboardUp: .true,
        orientation: .portrait,
        firstUnmet: .avatar
    )

    private static let defaultAccountSheetClosedDiag = RehearsalAccountAndDataDiagnostic(
        switchInstanceExists: .true,
        switchInstanceHittable: .true,
        avatarExists: .true,
        avatarHittable: .true,
        accountSheetOpen: .false,
        entryExists: .false,
        entryHittable: .false,
        entryEnabled: .false,
        entryInWindow: .unknown,
        windowCount: 1,
        windowValidCount: 1,
        sheetPresent: .false,
        keyboardUp: .false,
        orientation: .portrait,
        firstUnmet: .accountSheet
    )

    private static let defaultAccountSheetOpenEntryDiag = RehearsalAccountAndDataDiagnostic(
        switchInstanceExists: .true,
        switchInstanceHittable: .false,
        avatarExists: .true,
        avatarHittable: .false,
        accountSheetOpen: .true,
        entryExists: .true,
        entryHittable: .false,
        entryEnabled: .true,
        entryInWindow: .true,
        windowCount: 1,
        windowValidCount: 1,
        sheetPresent: .true,
        keyboardUp: .false,
        orientation: .portrait,
        firstUnmet: .entry
    )

    /// Emits closed-set `account_and_data` failure diagnostic rows covering all failure stages
    /// (`switch_instance`, `avatar`, `account_sheet`, `entry`, `unknown`), count clamping (`0..9`/
    /// `unknown`), all orientations (`portrait`/`landscape`/`unknown`), `test_issue` + fallback,
    /// and presence guards proving `passed/ok` and `skipped/after_failure` omit the group.
    private static func emitAccountAndDataDiagnostics() {
        let samples: [(RehearsalDetail, Int, RehearsalAccountAndDataDiagnostic?, Int?)] = [
            (.notHittable, 16_800, defaultPreSheetSwitchAccountDiag, nil),
            (.notHittable, 16_800, defaultPreSheetAvatarAccountDiag, 1),
            (.notFound, 20_100, defaultAccountSheetClosedDiag, nil),
            (.notFound, 20_200, defaultAccountSheetOpenEntryDiag, 1),
            // Insufficient independent sheet evidence (`account_sheet_open` timed out, derived
            // `first_unmet` shares `budget_exhausted`; mixed `query_error` / `budget_exhausted` /
            // `not_attempted`).
            (.notFound, 20_300, RehearsalAccountAndDataDiagnostic(
                switchInstanceExists: .unknown,
                switchInstanceHittable: .unknown,
                avatarExists: .unknown,
                avatarHittable: .unknown,
                accountSheetOpen: .unknown,
                entryExists: .false,
                entryHittable: .unknown,
                entryEnabled: .unknown,
                entryInWindow: .unknown,
                windowCount: 0,
                windowValidCount: 0,
                sheetPresent: .unknown,
                keyboardUp: .false,
                orientation: .landscape,
                firstUnmet: .unknown,
                unknownReasons: RehearsalAccountUnknownReasons(
                    switchInstanceExists: .queryError,
                    switchInstanceHittable: .queryError,
                    avatarExists: .budgetExhausted,
                    avatarHittable: .budgetExhausted,
                    accountSheetOpen: .budgetExhausted,
                    entryExists: .known,
                    entryHittable: .queryError,
                    entryEnabled: .lateIssue,
                    entryInWindow: .queryError,
                    windowCount: .known,
                    windowValidCount: .known,
                    sheetPresent: .budgetExhausted,
                    keyboardUp: .known,
                    orientation: .known,
                    firstUnmet: .budgetExhausted
                )
            ), nil),
            // Clamped count saturation (`12 -> 9`) + Privacy confirm failure (`first_unmet=entry`).
            (.notFound, 15_050, RehearsalAccountAndDataDiagnostic(
                switchInstanceExists: .false,
                switchInstanceHittable: .false,
                avatarExists: .false,
                avatarHittable: .false,
                accountSheetOpen: .true,
                entryExists: .false,
                entryHittable: .false,
                entryEnabled: .false,
                entryInWindow: .false,
                windowCount: 12,
                windowValidCount: 10,
                sheetPresent: .true,
                keyboardUp: .false,
                orientation: .portrait,
                firstUnmet: .entry
            ), nil),
            // Late `test_issue` promotion with an already-captured known-stage snapshot that also
            // had one `query_error` and one `budget_exhausted` field: preserves all 14 values and
            // their original reasons while forcing ONLY `first_unmet=unknown` + `late_issue`.
            (.testIssue, 16_850, RehearsalAccountAndDataDiagnostic(
                switchInstanceExists: .true,
                switchInstanceHittable: .false,
                avatarExists: .true,
                avatarHittable: .true,
                accountSheetOpen: .false,
                entryExists: .true,
                entryHittable: .false,
                entryEnabled: .unknown,
                entryInWindow: .false,
                windowCount: 1,
                windowValidCount: 1,
                sheetPresent: .unknown,
                keyboardUp: .false,
                orientation: .portrait,
                firstUnmet: .switchInstance,
                unknownReasons: RehearsalAccountUnknownReasons(
                    switchInstanceExists: .known,
                    switchInstanceHittable: .known,
                    avatarExists: .known,
                    avatarHittable: .known,
                    accountSheetOpen: .known,
                    entryExists: .known,
                    entryHittable: .known,
                    entryEnabled: .queryError,
                    entryInWindow: .known,
                    windowCount: .known,
                    windowValidCount: .known,
                    sheetPresent: .budgetExhausted,
                    keyboardUp: .known,
                    orientation: .known,
                    firstUnmet: .known
                )
            ), 1),
            // Action-time `strictIssue` (`test_issue` locked at action time, nothing late
            // invalidated snapshot reads): fields 1..14 remain `known`, `first_unmet=unknown`
            // keeps `not_attempted`.
            (.testIssue, 16_860, RehearsalAccountAndDataDiagnostic(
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
                firstUnmet: .unknown
            ), 1),
            // `test_issue` with nil diagnostic (between-steps strict issue -> body never ran):
            // `allUnknownBetweenSteps` (`14x not_attempted,late_issue`).
            (.testIssue, RehearsalRecordFormatter.maxMilliseconds, nil, 1),
            // Maximal reachable `account_and_data` line: `test_issue` + widest `stepIssue` +
            // 14x `budget_exhausted` + `first_unmet=unknown (not_attempted)` + `issues_before=1`.
            (.testIssue, RehearsalRecordFormatter.maxMilliseconds, RehearsalAccountAndDataDiagnostic(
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
                    switchInstanceExists: .budgetExhausted,
                    switchInstanceHittable: .budgetExhausted,
                    avatarExists: .budgetExhausted,
                    avatarHittable: .budgetExhausted,
                    accountSheetOpen: .budgetExhausted,
                    entryExists: .budgetExhausted,
                    entryHittable: .budgetExhausted,
                    entryEnabled: .budgetExhausted,
                    entryInWindow: .budgetExhausted,
                    windowCount: .budgetExhausted,
                    windowValidCount: .budgetExhausted,
                    sheetPresent: .budgetExhausted,
                    keyboardUp: .budgetExhausted,
                    orientation: .budgetExhausted,
                    firstUnmet: .notAttempted
                ),
                actionTimeStrictIssue: true
            ), 1),
        ]
        let maxStepIssue = RehearsalStepIssueDiagnostic(
            issueType: .unmatchedExpected,
            issueClass: .axCannotComplete,
            issueRawType: .other,
            issueRawValue: .value(9_999),
            issueSeverity: .unknown,
            issueIsFailure: .unknown,
            firstStep: .accountAndData,
            firstPhase: .stepBody
        )
        for (detail, ms, diag, issuesBefore) in samples {
            print(RehearsalRecordFormatter.formatRecord(
                step: .accountAndData,
                result: .failed,
                ms: ms,
                detail: detail,
                accountAndDataDiagnostic: diag,
                stepIssue: detail == .testIssue ? maxStepIssue : nil,
                issuesBefore: issuesBefore
            ))
        }
        // Presence guards: `passed/ok` and `skipped/after_failure` NEVER emit the diagnostic group
        // even when a non-nil struct is passed.
        for (result, detail) in [
            (RehearsalResult.passed, RehearsalDetail.ok),
            (.skipped, .afterFailure),
        ] {
            print(RehearsalRecordFormatter.formatRecord(
                step: .accountAndData,
                result: result,
                ms: 42,
                detail: detail,
                accountAndDataDiagnostic: defaultPreSheetSwitchAccountDiag,
                issuesBefore: 1
            ))
        }
    }
}
