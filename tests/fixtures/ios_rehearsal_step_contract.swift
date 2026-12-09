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
            emitFingerprintBars()
            emitFingerprintNavBools()
            emitLateTestIssuePromotions()
        case .nonOpenSteps:
            emitNonOpenSteps()
        case .openSkipped:
            emitOpenSkipped()
        case .openCore:
            emitOpenCore()
        case .fingerprintBars:
            emitFingerprintBars()
        case .fingerprintNavBools:
            emitFingerprintNavBools()
        case .lateTestIssuePromotions:
            emitLateTestIssuePromotions()
        }
    }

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
                for ms in msBounds {
                    print(RehearsalRecordFormatter.formatRecord(step: step, result: result, ms: ms, detail: detail))
                }
            }
        }

        // `agent_reply` closed set (synthetic inputs covering `true`/`false`/`unknown`; current
        // XCTest emits `unknown` -> `ax_unread` on timeout because `ChatPage.tsx` has no AX bubble role).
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
                    axIssues: 0,
                    consentTapped: false,
                    consentOutcome: .notShown,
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
                            axIssues: 0,
                            consentTapped: profile.consentTapped,
                            consentOutcome: profile.consentOutcome,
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
                                    axIssues: ax,
                                    consentTapped: profile.consentTapped,
                                    consentOutcome: profile.consentOutcome,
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
                axIssues: RehearsalRecordFormatter.maxAXIssues,
                consentTapped: false,
                consentOutcome: .notPassed,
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
                    axIssues: RehearsalRecordFormatter.maxAXIssues,
                    consentTapped: false,
                    consentOutcome: .notPassed,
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
                consentTapped: true, consentOutcome: .passed, landingReads: nil,
                landing: .workbenchMember, accountSignedIn: nil, observation: nil, fingerprint: nil
            ),
            // Late issue after passed `workbench` without consent -> stays `not_shown`, no `observation`/`landing_reads`
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: 0,
                consentTapped: false, consentOutcome: .notShown, landingReads: nil,
                landing: .workbench, accountSignedIn: nil, observation: nil, fingerprint: nil
            ),
            // Late issue after transient-consent fail-closed `wrong_landing` (absent + max fp)
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: 2,
                consentTapped: false, consentOutcome: .notPassed, landingReads: nil,
                landing: .workbenchMember, accountSignedIn: nil, observation: .valid, fingerprint: nil
            ),
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: RehearsalRecordFormatter.maxAXIssues,
                consentTapped: false, consentOutcome: .notPassed, landingReads: nil,
                landing: .workbench, accountSignedIn: nil, observation: .valid, fingerprint: maxFingerprint
            ),
            // Late issue after non-workbench `wrong_landing` (`valid` + max fp, and `ax_issue` + absent fp)
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: 2,
                consentTapped: false, consentOutcome: .notShown, landingReads: nil,
                landing: .other, accountSignedIn: .true, observation: .valid, fingerprint: maxFingerprint
            ),
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: RehearsalRecordFormatter.maxAXIssues,
                consentTapped: true, consentOutcome: .notPassed, landingReads: nil,
                landing: .unread, accountSignedIn: .unknown, observation: .axIssue, fingerprint: nil
            ),
            // Late issue after pre-tap `not_hittable` -> no `landing`/`account`/`observation`/`fingerprint`
            RehearsalOpenInstanceObservation(
                issuePhase: .none, issueType: .none, issueClass: nil, axIssues: 0,
                consentTapped: false, consentOutcome: .notShown, landingReads: nil,
                landing: nil, accountSignedIn: nil, observation: nil, fingerprint: nil
            ),
        ]
        for (idx, obs) in sources.enumerated() {
            let kind = nonNoneIssueTypes[idx % nonNoneIssueTypes.count]
            let cls = RehearsalOpenIssueClass.allCases[idx % RehearsalOpenIssueClass.allCases.count]
            let promoted = obs.promotedForLateTestIssue(issueType: kind, issueClass: cls)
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
                let promoted = sources[0].promotedForLateTestIssue(issueType: issueType, issueClass: issueClass)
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
}
