import Network
import SwiftUI
import UserNotifications
import XCTest
import WebKit
@testable import Avibe

final class NavigationPolicyTests: XCTestCase {
    private let instance = WebOrigin.parseConfigured("https://alice-app.avibe.bot")!

    func testConfiguredOriginRequiresHTTPSAndCanonicalizesToOrigin() {
        XCTAssertEqual(
            WebOrigin.parseConfigured("  https://Example.COM:443/chat/ses_1?source=phone  "),
            WebOrigin.parseConfigured("https://example.com/")
        )
        XCTAssertEqual(
            WebOrigin.parseConfigured("https://Example.COM:8443/chat")?.serialized,
            "https://example.com:8443"
        )
        XCTAssertNil(WebOrigin.parseConfigured("http://example.com"))
        XCTAssertNil(WebOrigin.parseConfigured("example.com"))
        XCTAssertNil(WebOrigin.parseConfigured("https://user:password@example.com"))
    }

    func testConfiguredInstanceOriginStaysInWebView() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        XCTAssertEqual(
            policy.destination(for: URL(string: "https://alice-app.avibe.bot/chat/ses_1")!),
            .instance
        )
    }

    func testAuthenticationOriginsStayInWebViewWithoutBroadSubdomainMatching() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        XCTAssertEqual(policy.destination(for: URL(string: "https://avibe.bot/oauth/authorize")!), .authentication)
        XCTAssertEqual(
            policy.destination(for: URL(string: "https://mctppyrqmrjotgkrwdse.supabase.co/auth/v1/authorize")!),
            .authentication
        )
        XCTAssertEqual(
            policy.destination(for: URL(string: "https://auth.avibe.bot/auth/v1/callback?code=1")!),
            .authentication
        )
        XCTAssertEqual(policy.destination(for: URL(string: "https://evil.avibe.bot/login")!), .external)
    }

    /// The page whose passkey lets in a new device stays in the view, by its
    /// exact origin only. It is none of avibe.bot's sign-ins and no page of
    /// the instance, and no Back leads into it.
    func testTheDeviceConfirmationStaysInTheViewAndIsNoSignIn() throws {
        let policy = NavigationPolicy(instanceOrigins: [instance])
        let page = try XCTUnwrap(URL(string: "https://confirm.avibe.bot/#do=prove"))

        XCTAssertEqual(policy.destination(for: page), .deviceConfirmation)
        XCTAssertEqual(policy.disposition(for: page, context: .primaryMainFrame), .allow)
        XCTAssertEqual(policy.disposition(for: page, context: .popupMainFrame), .allow)
        XCTAssertEqual(policy.newWindowDisposition(for: page), .childWebView)
        XCTAssertFalse(policy.allowsBackForwardNavigation(to: page, context: .primaryMainFrame))
        XCTAssertEqual(policy.downloadDisposition(for: page, sourceOrigin: instance, trustedMainFrame: true), .externalBrowser)
        XCTAssertFalse(NavigationPolicy.productionAuthenticationOrigins.contains { $0.host == "confirm.avibe.bot" })
        XCTAssertFalse(NativeBridgePolicy(instanceOrigin: instance).allows(isMainFrame: true, origin: WebOrigin(url: page)))
        for other in ["http://confirm.avibe.bot/", "https://confirm.avibe.bot:444/", "https://a.confirm.avibe.bot/", "https://confirm.avibe.bot.example.com/"] {
            XCTAssertEqual(policy.destination(for: try XCTUnwrap(URL(string: other))), .external, other)
        }
        XCTAssertEqual(NativeShellMetadata.capabilities["newDevicePasskey"], 1)
    }

    func testPrimaryExternalNavigationUsesSafariWhileChildNavigationStaysInWebView() {
        let policy = NavigationPolicy(instanceOrigins: [instance])
        let sandbox = URL(string: "https://sandbox.avibe.bot/v/pinned/index.html")!
        let external = URL(string: "https://example.com/docs")!

        XCTAssertEqual(policy.destination(for: sandbox), .external)
        XCTAssertEqual(policy.disposition(for: sandbox, context: .primaryMainFrame), .external)
        XCTAssertEqual(policy.disposition(for: sandbox, context: .popupMainFrame), .allow)
        XCTAssertEqual(policy.disposition(for: external, context: .primaryMainFrame), .external)
        XCTAssertEqual(policy.disposition(for: external, context: .popupMainFrame), .allow)
    }

    func testPrimaryBackForwardNavigationStaysInsideTheSelectedInstance() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        XCTAssertTrue(
            policy.allowsBackForwardNavigation(
                to: URL(string: "https://alice-app.avibe.bot/chat/ses_1")!,
                context: .primaryMainFrame
            )
        )
        for url in [
            URL(string: "https://avibe.bot/oauth/authorize")!,
            URL(string: "https://github.com/login/oauth/authorize")!,
            URL(string: "https://example.com/docs")!,
        ] {
            XCTAssertFalse(
                policy.allowsBackForwardNavigation(
                    to: url,
                    context: .primaryMainFrame
                )
            )
            XCTAssertTrue(
                policy.allowsBackForwardNavigation(
                    to: url,
                    context: .popupMainFrame
                )
            )
        }
    }

    func testRuntimeAccountAvatarUsesTheAccountLocalPartInitial() {
        XCTAssertEqual(
            runtimeAccountInitial(for: "max@example.com"),
            "M"
        )
        XCTAssertEqual(
            runtimeAccountInitial(for: "  alex@example.com"),
            "A"
        )
        XCTAssertEqual(runtimeAccountInitial(for: nil), "A")
        XCTAssertEqual(runtimeAccountInitial(for: " @example.com"), "A")
    }

    @MainActor
    func testLegacyRuntimeToolbarMatchesTheMobileBrandHeaderHeight() throws {
        for colorScheme in [ColorScheme.light, .dark] {
            let toolbarController = UIHostingController(
                rootView: LegacyRuntimeToolbar(
                    instanceName: "Personal Avibe",
                    accountEmail: "max@example.com",
                    showAccount: {},
                    showInstancePicker: {}
                )
                .environment(\.colorScheme, colorScheme)
                .environment(\.dynamicTypeSize, .large)
            )
            let toolbarSize = toolbarController.sizeThatFits(
                in: CGSize(width: 390, height: 180)
            )
            XCTAssertEqual(toolbarSize.height, 56, accuracy: 0.5)

            let controller = UIHostingController(
                rootView: LegacyRuntimeToolbarScreenshotFixture(
                    instanceName: "Personal Avibe",
                    accountEmail: "max@example.com"
                )
                .environment(\.colorScheme, colorScheme)
                .environment(\.dynamicTypeSize, .large)
            )
            controller.loadViewIfNeeded()
            controller.view.frame = CGRect(
                x: 0,
                y: 0,
                width: 390,
                height: 180
            )
            controller.view.layoutIfNeeded()

            let image = snapshot(of: controller.view)

            let attachment = XCTAttachment(
                data: try XCTUnwrap(image.pngData()),
                uniformTypeIdentifier: "public.png"
            )
            attachment.name = "legacy-runtime-fallback-\(colorScheme)"
            attachment.lifetime = .keepAlways
            add(attachment)
        }
    }

    func testSubframesUseWebKitDefaultsExceptForExternalApplicationSchemes() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        for url in [
            URL(string: "about:srcdoc")!,
            URL(string: "about:blank")!,
            URL(string: "blob:https://alice-app.avibe.bot/preview-id")!,
            URL(string: "data:text/html,hello")!,
            URL(string: "https://example.com/embed")!,
        ] {
            XCTAssertEqual(policy.subframeDisposition(for: url), .allow)
        }

        for url in [
            URL(string: "tel:+15555550123")!,
            URL(string: "mailto:support@avibe.bot")!,
            URL(string: "avibe://settings")!,
        ] {
            XCTAssertEqual(policy.subframeDisposition(for: url), .cancel)
        }
    }

    func testBrowserInternalURLsUseWebKitDefaultsAtTopLevel() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        for url in [
            URL(string: "about:blank")!,
            URL(string: "about:srcdoc")!,
            URL(string: "blob:https://alice-app.avibe.bot/export-id")!,
            URL(string: "data:text/plain,hello")!,
            URL(string: "javascript:void(0)")!,
            URL(fileURLWithPath: "/tmp/example.txt"),
        ] {
            XCTAssertEqual(policy.destination(for: url), .browserInternal)
            XCTAssertEqual(policy.disposition(for: url, context: .primaryMainFrame), .allow)
            XCTAssertEqual(policy.disposition(for: url, context: .popupMainFrame), .allow)
        }
    }

    func testGoogleAuthorizationOriginIsIntercepted() {
        let policy = NavigationPolicy(instanceOrigins: [instance])
        let url = URL(string: "https://accounts.google.com/o/oauth2/v2/auth")!

        XCTAssertEqual(policy.destination(for: url), .thirdPartySignIn(.google))
        XCTAssertEqual(
            policy.disposition(for: url, context: .primaryMainFrame),
            .thirdPartySignIn(.google)
        )
        XCTAssertEqual(
            policy.disposition(for: url, context: .popupMainFrame),
            .thirdPartySignIn(.google)
        )
    }

    // The App signs in only with avibe.bot's own accounts (App Review 4.8),
    // so GitHub authorization for avibe.bot's sign-in is intercepted in every
    // browsing context, as Google's is. GitHub sign-in for anything else and
    // the rest of github.com are an ordinary site.
    // avibe.bot's login card also offers Sign in with Apple (owner, 2026-11-18). Inside the App,
    // the App's own sign-in screen offers it natively, so the web authorization for avibe.bot's
    // sign-in is intercepted like Google's and GitHub's; Apple's other pages are ordinary sites.
    func testAppleWebAuthorizationForAvibeIsInterceptedAndTheRestOfAppleIsExternal() {
        let policy = NavigationPolicy(instanceOrigins: [instance])
        let intercepted = URL(string: "https://appleid.apple.com/auth/authorize?client_id=bot.avibe.web&redirect_uri=https%3A%2F%2Fauth.avibe.bot%2Fauth%2Fv1%2Fcallback&response_mode=form_post")!
        XCTAssertEqual(policy.destination(for: intercepted), .thirdPartySignIn(.apple))
        XCTAssertEqual(policy.disposition(for: intercepted, context: .primaryMainFrame), .thirdPartySignIn(.apple))
        XCTAssertEqual(policy.disposition(for: intercepted, context: .popupMainFrame), .thirdPartySignIn(.apple))
        XCTAssertEqual(policy.newWindowDisposition(for: intercepted), .thirdPartySignIn(.apple))
        for raw in [
            "https://appleid.apple.com/auth/authorize?client_id=other&redirect_uri=https%3A%2F%2Fexample.com%2Fcallback",
            "https://appleid.apple.com/auth/authorize?client_id=other",
            "https://appleid.apple.com/account/manage",
            "https://support.apple.com/en-us/105078",
        ] {
            let url = URL(string: raw)!
            XCTAssertEqual(policy.destination(for: url), .external, raw)
            XCTAssertEqual(policy.newWindowDisposition(for: url), .childWebView, raw)
        }
    }

    func testGitHubAuthorizationIsInterceptedAndTheRestOfGitHubIsExternal() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        for raw in [
            "https://github.com/login/oauth/authorize?client_id=abc&redirect_uri=https%3A%2F%2Fauth.avibe.bot%2Fauth%2Fv1%2Fcallback&scope=user%3Aemail",
            "https://github.com/login/oauth/authorize?client_id=abc&redirect_uri=https%3A%2F%2Fmctppyrqmrjotgkrwdse.supabase.co%2Fauth%2Fv1%2Fcallback",
            "https://github.com/login/oauth/select_account?redirect_uri=https%3A%2F%2Fauth.avibe.bot%2Fauth%2Fv1%2Fcallback",
            "https://GitHub.com/Login/OAuth/authorize?redirect_uri=https%3A%2F%2Fauth.avibe.bot%2Fauth%2Fv1%2Fcallback",
        ] {
            let url = URL(string: raw)!
            XCTAssertEqual(policy.destination(for: url), .thirdPartySignIn(.github), raw)
            XCTAssertEqual(
                policy.disposition(for: url, context: .primaryMainFrame),
                .thirdPartySignIn(.github),
                raw
            )
            XCTAssertEqual(
                policy.disposition(for: url, context: .popupMainFrame),
                .thirdPartySignIn(.github),
                raw
            )
        }

        for raw in [
            // The device-code page an instance's Copilot sign-in opens.
            "https://github.com/login/device",
            // GitHub sign-in for something else, such as an MCP server an
            // instance connects to, or one that names no callback.
            "https://github.com/login/oauth/authorize?client_id=mcp&redirect_uri=https%3A%2F%2Fmcp.example.com%2Fcallback",
            "https://github.com/login/oauth/authorize?client_id=mcp&redirect_uri=https%3A%2F%2Falice-app.avibe.bot%2Foauth%2Fcallback",
            "https://github.com/login/oauth/authorize?client_id=mcp&redirect_uri=https%3A%2F%2Fevil.avibe.bot%2Fauth%2Fv1%2Fcallback",
            "https://github.com/login/oauth/authorize?client_id=abc",
            "https://github.com/login",
            "https://github.com/login/oauthx",
            "https://github.com/avibe-bot/avibe",
            "https://gist.github.com/login/oauth/authorize",
        ] {
            let url = URL(string: raw)!
            XCTAssertEqual(policy.destination(for: url), .external, raw)
            XCTAssertEqual(policy.disposition(for: url, context: .primaryMainFrame), .external, raw)
            XCTAssertEqual(policy.disposition(for: url, context: .popupMainFrame), .allow, raw)
            XCTAssertEqual(policy.newWindowDisposition(for: url), .childWebView, raw)
        }
    }

    func testOtherWebOriginsOpenExternallyAndApplicationSchemesLeaveWebKit() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        XCTAssertEqual(policy.destination(for: URL(string: "https://example.com/docs")!), .external)
        XCTAssertEqual(policy.destination(for: URL(string: "http://example.com/docs")!), .external)
        XCTAssertEqual(policy.destination(for: URL(string: "avibe://settings")!), .browserInternal)
        XCTAssertEqual(
            policy.disposition(
                for: URL(string: "mailto:support@avibe.bot")!,
                context: .primaryMainFrame
            ),
            .externalApplication
        )
    }

    func testInternalSchemesAreNotTreatedAsExternalApplications() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        for url in [
            URL(string: "about:blank")!,
            URL(string: "blob:https://alice-app.avibe.bot/export-id")!,
            URL(string: "data:text/plain,hello")!,
            URL(string: "javascript:void(0)")!,
            URL(fileURLWithPath: "/tmp/example.txt"),
        ] {
            XCTAssertNotEqual(
                policy.disposition(for: url, context: .primaryMainFrame),
                .externalApplication
            )
        }
    }

    func testDownloadsAreLimitedToTheConfiguredInstanceOrigin() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        XCTAssertEqual(
            policy.downloadDisposition(
                for: URL(string: "https://alice-app.avibe.bot/api/files/content?download=1")!,
                sourceOrigin: instance,
                trustedMainFrame: true
            ),
            .download
        )
        XCTAssertEqual(
            policy.downloadDisposition(
                for: URL(string: "https://sandbox.avibe.bot/v/pinned/index.html")!,
                sourceOrigin: instance,
                trustedMainFrame: true
            ),
            .externalBrowser
        )
        XCTAssertEqual(
            policy.downloadDisposition(
                for: URL(string: "https://example.com/archive.zip")!,
                sourceOrigin: instance,
                trustedMainFrame: true
            ),
            .externalBrowser
        )
    }

    func testNewWindowsUseChildWebViewsForEveryWebOrigin() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        for url in [
            URL(string: "https://alice-app.avibe.bot/show/ses_1/")!,
            URL(string: "https://github.com/login/device")!,
            URL(string: "https://sandbox.avibe.bot/v/pinned/index.html")!,
            URL(string: "https://example.com/docs")!,
        ] {
            XCTAssertEqual(policy.newWindowDisposition(for: url), .childWebView)
        }
    }

    func testNewWindowsKeepBrowserInternalURLsAndRouteClosedListExceptions() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        XCTAssertEqual(
            policy.newWindowDisposition(for: URL(string: "about:blank")!),
            .childWebView
        )
        XCTAssertEqual(
            policy.newWindowDisposition(for: URL(string: "mailto:support@avibe.bot")!),
            .externalApplication
        )
        XCTAssertEqual(
            policy.newWindowDisposition(
                for: URL(string: "https://accounts.google.com/o/oauth2/v2/auth")!
            ),
            .thirdPartySignIn(.google)
        )
        XCTAssertEqual(
            policy.newWindowDisposition(
                for: URL(string: "https://github.com/login/oauth/authorize?client_id=abc&redirect_uri=https%3A%2F%2Fauth.avibe.bot%2Fauth%2Fv1%2Fcallback")!
            ),
            .thirdPartySignIn(.github)
        )
    }

    func testChildBrowsingContextsCanOpenFurtherChildBrowsingContexts() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        for url in [
            URL(string: "https://alice-app.avibe.bot/show/ses_1/")!,
            URL(string: "https://github.com/login/device")!,
            URL(string: "about:blank")!,
            URL(string: "https://example.com/docs")!,
        ] {
            XCTAssertEqual(policy.newWindowDisposition(for: url), .childWebView)
        }
    }

    func testBlobDownloadsRequireTheEmbeddedInstanceOrigin() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        XCTAssertEqual(
            policy.downloadDisposition(
                for: URL(string: "blob:https://alice-app.avibe.bot/export-id")!,
                sourceOrigin: nil,
                trustedMainFrame: true
            ),
            .download
        )
        XCTAssertEqual(
            policy.downloadDisposition(
                for: URL(string: "blob:https://example.com/export-id")!,
                sourceOrigin: instance,
                trustedMainFrame: true
            ),
            .blocked
        )
    }

    func testDataDownloadsRequireAnInstanceSourceFrame() {
        let policy = NavigationPolicy(instanceOrigins: [instance])
        let authenticationOrigin = WebOrigin.parseConfigured("https://avibe.bot")!
        let dataURL = URL(string: "data:text/plain,hello")!

        XCTAssertEqual(
            policy.downloadDisposition(
                for: dataURL,
                sourceOrigin: instance,
                trustedMainFrame: true
            ),
            .download
        )
        XCTAssertEqual(
            policy.downloadDisposition(
                for: dataURL,
                sourceOrigin: authenticationOrigin,
                trustedMainFrame: true
            ),
            .blocked
        )
        XCTAssertEqual(
            policy.downloadDisposition(
                for: dataURL,
                sourceOrigin: nil,
                trustedMainFrame: true
            ),
            .blocked
        )
    }

    func testDownloadRequiresATrustedContainingMainFrame() {
        let policy = NavigationPolicy(instanceOrigins: [instance])

        XCTAssertEqual(
            policy.downloadDisposition(
                for: URL(string: "https://alice-app.avibe.bot/api/files/content?download=1")!,
                sourceOrigin: instance,
                trustedMainFrame: false
            ),
            .blocked
        )
        XCTAssertEqual(
            policy.downloadDisposition(
                for: URL(string: "blob:https://alice-app.avibe.bot/export-id")!,
                sourceOrigin: instance,
                trustedMainFrame: false
            ),
            .blocked
        )
        XCTAssertEqual(
            policy.downloadDisposition(
                for: URL(string: "data:text/plain,hello")!,
                sourceOrigin: instance,
                trustedMainFrame: false
            ),
            .blocked
        )
    }

    func testNativeBridgePolicyRequiresTheInstanceMainFrame() {
        let policy = NativeBridgePolicy(instanceOrigin: instance)
        let external = WebOrigin.parseConfigured("https://example.com")!

        XCTAssertTrue(policy.allows(isMainFrame: true, origin: instance))
        XCTAssertFalse(policy.allows(isMainFrame: false, origin: instance))
        XCTAssertFalse(policy.allows(isMainFrame: true, origin: external))
        XCTAssertFalse(policy.allows(isMainFrame: true, origin: nil))
    }

    func testNativeBridgeRequestParserKeepsTheMethodSurfaceClosed() throws {
        let request = try NativeBridgeRequest.parse(
            [
                "method": "haptics.impact",
                "params": ["style": "medium"],
            ]
        ).get()

        XCTAssertEqual(request.method, .hapticsImpact)
        XCTAssertEqual(request.params["style"] as? String, "medium")
        XCTAssertEqual(
            try NativeBridgeRequest.parse(
                [
                    "method": "viewport.setOuterScrollLocked",
                    "params": ["locked": true],
                ]
            ).get().method,
            .viewportSetOuterScrollLocked
        )
        XCTAssertEqual(
            try NativeBridgeRequest.parse(
                [
                    "method": "app.setAccountActionAvailable",
                    "params": ["available": true],
                ]
            ).get().method,
            .appSetAccountActionAvailable
        )
        XCTAssertEqual(
            try NativeBridgeRequest.parse(
                ["method": "navigation.historyChanged"]
            ).get().method,
            .navigationHistoryChanged
        )
        XCTAssertEqual(
            try NativeBridgeRequest.parse(
                [
                    "method": "appearance.colorSchemeChanged",
                    "params": ["scheme": "light"],
                ]
            ).get().method,
            .appearanceColorSchemeChanged
        )
        XCTAssertNil(NativeShellMetadata.capabilities["appearance"])
        XCTAssertEqual(
            NativeBridgeRequest.parse(["method": "app.instances"]).failure,
            .unsupported
        )
        XCTAssertEqual(
            NativeBridgeRequest.parse(["method": "app.info", "params": "bad"]).failure,
            .invalidRequest
        )
    }

    func testAccountRootArgumentsRequireTheDeclaredCapabilityAndExactShape() {
        for capability in [nil, 0, 1] as [Int?] {
            XCTAssertEqual(
                NativeAccountPresentation.parse([:], instancePresentation: capability), .instances
            )
            XCTAssertEqual(
                NativeAccountPresentation.parse(["start": "account"], instancePresentation: capability),
                capability == 1 ? .account : nil
            )
        }
        let invalid: [[String: Any]] = [
            ["start": "instances"], ["start": "Account"], ["start": ""],
            ["start": NSNull()], ["start": true], ["start": 1],
            ["start": ["account"]], ["start": ["page": "account"]],
            ["page": "account"], ["start": "account", "extra": true],
        ]
        for params in invalid {
            XCTAssertNil(NativeAccountPresentation.parse(params, instancePresentation: 1))
        }
    }

    func testNativeExternalURLRequiresAnAbsoluteSupportedTarget() {
        XCTAssertEqual(
            NativeExternalURL.parse(" https://example.com/path?q=1 ")?.absoluteString,
            "https://example.com/path?q=1"
        )
        XCTAssertEqual(
            NativeExternalURL.parse("mailto:hello@example.com")?.absoluteString,
            "mailto:hello@example.com"
        )
        XCTAssertEqual(
            NativeExternalURL.parse("tel:+15551234567")?.absoluteString,
            "tel:+15551234567"
        )

        XCTAssertNil(NativeExternalURL.parse("http:relative"))
        XCTAssertNil(NativeExternalURL.parse("https:///missing-host"))
        XCTAssertNil(NativeExternalURL.parse("mailto:"))
        XCTAssertNil(NativeExternalURL.parse("tel:"))
        XCTAssertNil(NativeExternalURL.parse("javascript:alert(1)"))
    }

    func testNativeBridgeConfigurationInjectsOnlyAtMainFrameDocumentStart() {
        let metadata = NativeShellMetadata(
            shellVersion: "1.2.3 (45)",
            userAgentVersion: "1.2.3"
        )
        let configuration = NativeBridgeConfiguration.make(
            instanceOrigin: instance,
            metadata: metadata,
            setOuterScrollLocked: { _, _ in false }
        )

        XCTAssertEqual(configuration.applicationNameForUserAgent, "AvibeiOS/1.2.3")
        XCTAssertEqual(configuration.userContentController.userScripts.count, 2)
        for userScript in configuration.userContentController.userScripts {
            XCTAssertEqual(userScript.injectionTime, .atDocumentStart)
            XCTAssertTrue(userScript.isForMainFrameOnly)
        }
        let script = configuration.userContentController.userScripts[0]
        XCTAssertTrue(script.source.contains(#""instanceOrigin""#))
        XCTAssertTrue(script.source.contains(instance.host))
        XCTAssertTrue(script.source.contains(#""contract":1"#))
        XCTAssertTrue(script.source.contains(#""keyboardResizesViewport":1"#))
    }

    @MainActor
    func testNativeBridgeQueuesPushOpenedUntilTheWebListenerSubscribes()
        async throws
    {
        var acknowledgedID: String?
        let configuration = NativeBridgeConfiguration.make(
            instanceOrigin: instance,
            setOuterScrollLocked: { _, _ in false },
            pushOpenedAck: { id, origin in
                XCTAssertEqual(origin, self.instance)
                acknowledgedID = id
                return true
            }
        )
        let webView = WKWebView(
            frame: .zero,
            configuration: configuration
        )
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe

        try await probe.loadHTML(
            """
            <!doctype html>
            <script>
              window.dispatchEvent(new CustomEvent(
                "avibe:native:push.opened",
                { detail: { id: "tap-1", url: "/chat/queued" } }
              ));
            </script>
            """,
            baseURL: instance.url,
            in: webView
        )

        let result = try await webView.callAsyncJavaScript(
            """
            return new Promise((resolve) => {
              window.avibeNative.on("push.opened", (payload) => {
                resolve(payload.url);
              });
            });
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )

        XCTAssertEqual(result as? String, "/chat/queued")
        try await waitUntil { acknowledgedID == "tap-1" }
    }

    @MainActor
    func testNativeBridgeKeepsOnlyTheLatestQueuedTapAndDeduplicatesItsID()
        async throws
    {
        var acknowledgedIDs: [String] = []
        let configuration = NativeBridgeConfiguration.make(
            instanceOrigin: instance,
            setOuterScrollLocked: { _, _ in false },
            pushOpenedAck: { id, _ in
                acknowledgedIDs.append(id)
                return true
            }
        )
        let webView = WKWebView(
            frame: .zero,
            configuration: configuration
        )
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe

        try await probe.loadHTML(
            """
            <!doctype html>
            <script>
              for (const detail of [
                { id: "tap-old", url: "/chat/old" },
                { id: "tap-new", url: "/chat/new" }
              ]) {
                window.dispatchEvent(new CustomEvent(
                  "avibe:native:push.opened",
                  { detail }
                ));
              }
            </script>
            """,
            baseURL: instance.url,
            in: webView
        )

        let result = try await webView.callAsyncJavaScript(
            """
            return new Promise((resolve) => {
              const received = [];
              window.avibeNative.on("push.opened", (payload) => {
                received.push(payload.url);
                window.dispatchEvent(new CustomEvent(
                  "avibe:native:push.opened",
                  { detail: payload }
                ));
                queueMicrotask(() => resolve(received));
              });
            });
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )

        XCTAssertEqual(result as? [String], ["/chat/new"])
        try await waitUntil { acknowledgedIDs == ["tap-new"] }
    }

    @MainActor
    func testATapPendingDuringBootstrapOpensBeforeHealthRestorationFinishes()
        async throws
    {
        // Health restoration is held at its manifest for the whole test.
        let healthDirectory = FileManager.default.temporaryDirectory
            .appendingPathComponent("NavigationHealth.\(UUID().uuidString)", isDirectory: true)
        // Paired with instance-1 at the origin the account lists for it.
        let health = HealthCoordinatorFixture(
            directory: healthDirectory, savedIdentity: true, origin: "https://instance-one.example"
        )
        health.client.claims = []
        health.client.holdManifest = true
        // Once released, restoration never waits on an unacknowledged upload.
        health.uploader.autoAcknowledge = true
        let (appModel, _) = try await makeFixtureAppModel(healthSync: health.coordinator) { appModel in
            health.credentials.identity?.websiteDataStoreID = appModel.websiteDataStore.identifier
            // Arrives before bootstrap completes, so it is held as pending.
            appModel.pushCoordinator.handleNotificationTap(
                userInfo: [
                    "account_id": "account-1",
                    "instance_origin": "https://instance-one.example",
                    "url": "/chat/pending",
                ]
            )
        }
        // Registered after the fixture so it runs first: the held restoration keeps
        // bootstrap (which holds the App) running until Health is released.
        addTeardownBlock { @MainActor in
            health.client.holdManifest = false
            health.client.releasePending()
            await health.coordinator.logout()
            try? FileManager.default.removeItem(at: healthDirectory)
        }
        _ = try await waitForPushRuntime(appModel, instanceID: "instance-1")
        try await waitUntil("Health restoration holds its manifest") {
            health.client.manifestContinuation != nil
        }
    }

    @MainActor
    func testPendingPushTapRedeliversAcrossNavigationUntilMatchingAck()
        async throws
    {
        let appModel = try await makePushTapAppModel()
        appModel.pushCoordinator.handleNotificationTap(
            userInfo: [
                "account_id": "account-1",
                "instance_origin": "https://instance-one.example",
                "url": "/chat/redelivered",
            ]
        )
        let runtime = try await waitForPushRuntime(
            appModel,
            instanceID: "instance-1"
        )
        var acknowledgements: [Bool] = []
        let (controller, webView, window) = try makePushRuntimeController(
            appModel: appModel,
            runtime: runtime,
            origin: WebOrigin.parseConfigured(
                "https://instance-one.example"
            )!
        ) { id, origin in
            let accepted = appModel.acknowledgePushOpened(
                id: id,
                origin: origin
            )
            acknowledgements.append(accepted)
            return accepted
        }
        defer {
            window.rootViewController = nil
            window.isHidden = true
        }

        // The first attempt has no document yet. The next document has no
        // listener, and navigation replaces its document-start queue.
        appModel.didFinishRuntimeLoading()
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe
        try await probe.loadHTML(
            "<!doctype html><title>no listener</title>",
            baseURL: runtime.instance.url,
            in: webView
        )
        appModel.didFinishRuntimeLoading()
        XCTAssertTrue(acknowledgements.isEmpty)

        try await probe.loadHTML(
            """
            <!doctype html>
            <script>
              window.receivedPushOpened = [];
              window.avibeNative.on("push.opened", (payload) => {
                window.receivedPushOpened.push(payload.url);
              });
            </script>
            """,
            baseURL: runtime.instance.url,
            in: webView
        )
        appModel.didFinishRuntimeLoading()
        try await waitUntil { acknowledgements == [true] }
        let received = try await webView.evaluateJavaScript(
            "window.receivedPushOpened"
        )
        XCTAssertEqual(received as? [String], ["/chat/redelivered"])

        // A fresh document has an empty JS dedupe set. No second ack proves
        // the matching first ack cleared the native pending tap.
        try await probe.loadHTML(
            """
            <!doctype html>
            <script>
              window.avibeNative.on("push.opened", () => {});
            </script>
            """,
            baseURL: runtime.instance.url,
            in: webView
        )
        appModel.didFinishRuntimeLoading()
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(acknowledgements, [true])
        _ = controller
    }

    @MainActor
    func testPendingPushTapKeepsOnlyLatestAndDropsOnInstanceSwitch()
        async throws
    {
        let appModel = try await makePushTapAppModel()
        for path in ["/chat/old", "/chat/new"] {
            appModel.pushCoordinator.handleNotificationTap(
                userInfo: [
                    "account_id": "account-1",
                    "instance_origin": "https://instance-one.example",
                    "url": path,
                ]
            )
        }
        let latestRuntime = try await waitForPushRuntime(
            appModel,
            instanceID: "instance-1"
        )
        var receivedURLs: [String] = []
        let (_, latestWebView, latestWindow) = try makePushRuntimeController(
            appModel: appModel,
            runtime: latestRuntime,
            origin: WebOrigin.parseConfigured(
                "https://instance-one.example"
            )!
        ) { _, _ in true }
        defer {
            latestWindow.rootViewController = nil
            latestWindow.isHidden = true
        }
        let latestProbe = FixtureDocumentLoadProbe()
        latestWebView.navigationDelegate = latestProbe
        try await latestProbe.loadHTML(
            """
            <!doctype html>
            <script>
              window.avibeNative.on("push.opened", (payload) => {
                window.webkit.messageHandlers.testTap.postMessage(payload.url);
              });
            </script>
            """,
            baseURL: latestRuntime.instance.url,
            in: latestWebView
        )
        let tapHandler = ScriptMessageHandler { value in
            if let path = value as? String {
                receivedURLs.append(path)
            }
        }
        latestWebView.configuration.userContentController.add(
            tapHandler,
            name: "testTap"
        )
        appModel.didFinishRuntimeLoading()
        try await waitUntil { receivedURLs == ["/chat/new"] }

        appModel.pushCoordinator.handleNotificationTap(
            userInfo: [
                "account_id": "account-1",
                "instance_origin": "https://instance-one.example",
                "url": "/chat/drop-on-switch",
            ]
        )
        _ = try appModel.mobileSessionCoordinator.selectInstance(
            id: "instance-2"
        )
        let switched = try await waitForPushRuntime(
            appModel,
            instanceID: "instance-2"
        )
        var switchedAckCount = 0
        let (_, switchedWebView, switchedWindow) = try makePushRuntimeController(
            appModel: appModel,
            runtime: switched,
            origin: WebOrigin.parseConfigured(
                "https://instance-two.example"
            )!
        ) { _, _ in
            switchedAckCount += 1
            return true
        }
        defer {
            switchedWindow.rootViewController = nil
            switchedWindow.isHidden = true
        }
        let switchedProbe = FixtureDocumentLoadProbe()
        switchedWebView.navigationDelegate = switchedProbe
        try await switchedProbe.loadHTML(
            """
            <!doctype html>
            <script>
              window.avibeNative.on("push.opened", () => {});
            </script>
            """,
            baseURL: switched.instance.url,
            in: switchedWebView
        )
        appModel.didFinishRuntimeLoading()
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(switchedAckCount, 0)
    }

    @MainActor
    func testSignedInFixtureRejectsBootstrapFailureOnThePickerRoute() async throws {
        do {
            // What `makePushTapAppModel` does, without recording the
            // rejection this test expects as a failure.
            let (appModel, requests) = try await makeFixtureAppModel(
                sessionResponse: .status(503)
            )
            try await WebKitReadiness.waitForSignedInFixture(
                appModel,
                accountID: "account-1",
                instanceIDs: ["instance-1", "instance-2"],
                requests: requests,
                recordsFailure: false
            )
            XCTFail("A failed bootstrap must not admit a signed-in fixture")
        } catch let error as FixtureReadinessError {
            // A readiness timeout must not satisfy this regression: prove the
            // fixture reached the deliberately failed session response.
            XCTAssertTrue(error.description.contains("bootstrap settled"))
            XCTAssertTrue(error.description.contains("account=nil"))
            XCTAssertTrue(error.description.contains("GET /api/mobile/session -> 503"))
        }
    }

    @MainActor
    func testPendingPushTapExpiresAfterOneHundredTwentySeconds()
        async throws
    {
        let clock = MutableDate(
            Date(timeIntervalSince1970: 1_794_096_000)
        )
        let appModel = try await makePushTapAppModel(
            pushOpenedNow: { clock.value }
        )
        appModel.pushCoordinator.handleNotificationTap(
            userInfo: [
                "account_id": "account-1",
                "instance_origin": "https://instance-one.example",
                "url": "/chat/expired",
            ]
        )
        let runtime = try await waitForPushRuntime(
            appModel,
            instanceID: "instance-1"
        )
        clock.value = clock.value.addingTimeInterval(121)
        var ackCount = 0
        let (_, webView, window) = try makePushRuntimeController(
            appModel: appModel,
            runtime: runtime,
            origin: WebOrigin.parseConfigured(
                "https://instance-one.example"
            )!
        ) { _, _ in
            ackCount += 1
            return true
        }
        defer {
            window.rootViewController = nil
            window.isHidden = true
        }
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe
        try await probe.loadHTML(
            """
            <!doctype html>
            <script>
              window.avibeNative.on("push.opened", () => {});
            </script>
            """,
            baseURL: runtime.instance.url,
            in: webView
        )

        appModel.didFinishRuntimeLoading()
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(ackCount, 0)
    }

    /// A new runtime clears the live page color scheme while keeping the
    /// remembered per-instance fallback until the new page reports.
    @MainActor
    func testANewRuntimeForgetsThePreviousPagesColorScheme() async throws {
        let (appModel, _) = try await makeFixtureAppModel(
            storedSelection: Self.instanceOneSelection
        )
        try await waitUntil("The restored open") {
            appModel.runtimeIdentity == 1
        }
        let firstRuntime = try XCTUnwrap(appModel.route.runtime)
        appModel.recordRuntimePageColorScheme(.dark, for: firstRuntime, runtimeIdentity: 1)
        XCTAssertEqual(appModel.runtimePageColorScheme, .dark)
        XCTAssertEqual(appModel.effectiveRuntimePageColorScheme, .dark)

        appModel.openSelectedInstance(path: "/")
        try await waitUntil("The second open") {
            appModel.runtimeIdentity == 2
        }
        XCTAssertNil(appModel.runtimePageColorScheme)
        XCTAssertEqual(appModel.effectiveRuntimePageColorScheme, .dark)
        XCTAssertEqual(
            appModel.effectivePageColorScheme(forInstanceID: firstRuntime.instance.id),
            .dark
        )

        // A stale report from the retired runtime identity is ignored; a nil
        // report from the live runtime does not erase the remembered scheme.
        let secondRuntime = try XCTUnwrap(appModel.route.runtime)
        appModel.recordRuntimePageColorScheme(.light, for: firstRuntime, runtimeIdentity: 1)
        XCTAssertNil(appModel.runtimePageColorScheme)
        XCTAssertEqual(appModel.effectiveRuntimePageColorScheme, .dark)

        appModel.recordRuntimePageColorScheme(nil, for: secondRuntime, runtimeIdentity: 2)
        XCTAssertNil(appModel.runtimePageColorScheme)
        XCTAssertEqual(appModel.effectiveRuntimePageColorScheme, .dark)

        // A live report from the reopened page updates both live and remembered.
        appModel.recordRuntimePageColorScheme(.light, for: secondRuntime, runtimeIdentity: 2)
        XCTAssertEqual(appModel.runtimePageColorScheme, .light)
        XCTAssertEqual(appModel.effectiveRuntimePageColorScheme, .light)
    }

    /// Settings > Action Button > Shortcut > Avibe runs `OpenMainBotIntent`.
    /// Launched by it, the App gets the request before its bootstrap
    /// restores the selected instance; that instance then opens again, and
    /// its page receives the main Bot's conversation through `push.opened`.
    @MainActor
    func testMainBotShortcutOpensTheSelectedInstanceAtTheMainBotConversation()
        async throws
    {
        let (appModel, _) = try await makeFixtureAppModel(
            storedSelection: Self.instanceOneSelection
        ) { appModel in
            // What `AvibeApp` attaches for its own model. This replaces the
            // test host's handler for the rest of the process; no other test
            // runs a shortcut.
            InstancePathRequests.shared.attach { [weak appModel] path in
                appModel?.openSelectedInstance(path: path)
            }
            _ = try await OpenMainBotIntent().perform()
        }
        // The restored open, then the shortcut's.
        try await waitUntil("The shortcut's open") {
            appModel.runtimeIdentity == 2
        }
        let runtime = try await waitForPushRuntime(
            appModel,
            instanceID: "instance-1"
        )
        var acknowledgements: [Bool] = []
        let (controller, webView, window) = try makePushRuntimeController(
            appModel: appModel,
            runtime: runtime,
            origin: WebOrigin.parseConfigured(
                "https://instance-one.example"
            )!
        ) { id, origin in
            let accepted = appModel.acknowledgePushOpened(
                id: id,
                origin: origin
            )
            acknowledgements.append(accepted)
            return accepted
        }
        defer {
            window.rootViewController = nil
            window.isHidden = true
        }
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe
        try await probe.loadHTML(
            """
            <!doctype html>
            <script>
              window.receivedPushOpened = [];
              window.avibeNative.on("push.opened", (payload) => {
                window.receivedPushOpened.push(payload.url);
              });
            </script>
            """,
            baseURL: runtime.instance.url,
            in: webView
        )
        appModel.didFinishRuntimeLoading()
        try await waitUntil { acknowledgements == [true] }
        let received = try await webView.evaluateJavaScript(
            "window.receivedPushOpened"
        )
        // `from=notification`: a reader who is not the instance Owner has
        // no Bots, and the Web UI sends that 404 to the Inbox.
        XCTAssertEqual(
            received as? [String],
            ["/chat/ses_main?from=notification"]
        )
        XCTAssertTrue(OpenMainBotIntent.openAppWhenRun)
        _ = controller
    }

    /// Signed out, with no instance selected, or with the selected instance
    /// unavailable, the shortcut leaves the App on the screen it shows
    /// anyway: no runtime opens and nothing is presented, whether the
    /// request arrives before the bootstrap settles or after.
    @MainActor
    func testMainBotShortcutKeepsTheCurrentScreenWhenNothingCanOpen()
        async throws
    {
        let cases: [(
            name: String,
            session: LocalHTTPResponse?,
            instanceOneAvailable: Bool,
            selection: String?
        )] = [
            ("signed out", .status(401), true, nil),
            ("no instance selected", nil, true, nil),
            ("selected instance offline", nil, false, Self.instanceOneSelection),
        ]
        for item in cases {
            var launchStore: UUID?
            let (appModel, _) = try await makeFixtureAppModel(
                sessionResponse: item.session,
                instanceOneAvailable: item.instanceOneAvailable,
                storedSelection: item.selection
            ) { appModel in
                launchStore = appModel.websiteDataStore.identifier
                appModel.openSelectedInstance(path: OpenMainBotIntent.path)
            }
            try await waitUntil("\(item.name): bootstrap settles") {
                appModel.route != .loading
            }
            // A signed-out launch moves to a fresh store; remove that one
            // too, once the account transport has let it go.
            let currentStore = appModel.websiteDataStore.identifier
            if currentStore != launchStore {
                let cleanup = NamedDataStoreCleanup()
                cleanup.identifier = currentStore
                cleanup.own(app: appModel)
                // Weak: the App holds its current store, so the store can
                // go only once the App has.
                addTeardownBlock { @MainActor [weak appModel] in
                    appModel?.mobileSessionCoordinator.deactivateAccountSurface()
                    let error = await cleanup.remove()
                    XCTAssertNil(error, "Signed-out store cleanup failed")
                }
            }
            XCTAssertEqual(
                appModel.mobileSessionCoordinator.currentAccount == nil,
                item.name == "signed out",
                item.name
            )

            appModel.openSelectedInstance(path: OpenMainBotIntent.path)
            try await Task.sleep(for: .milliseconds(100))

            XCTAssertEqual(appModel.route, .onboarding(.instances), item.name)
            XCTAssertEqual(appModel.runtimeIdentity, 0, item.name)
            XCTAssertNil(appModel.runtimeOpenAttempt, item.name)
            if item.selection != nil {
                // Still selected, and unavailable: the reason nothing opened.
                XCTAssertEqual(
                    appModel.mobileSessionCoordinator.selectedInstance?.available,
                    false,
                    item.name
                )
            }
        }
    }

    /// On a cold launch the intent can run before the scene attaches the
    /// App's model: the request waits, is delivered once on attach, and a
    /// request after that goes straight through.
    @MainActor
    func testShortcutRequestsWaitForTheAppToAttach() {
        let requests = InstancePathRequests()
        var delivered: [String] = []
        requests.open(path: "/chat/early")
        XCTAssertEqual(delivered, [])

        requests.attach { delivered.append($0) }
        XCTAssertEqual(delivered, ["/chat/early"])

        var reattached: [String] = []
        requests.attach { reattached.append($0) }
        XCTAssertEqual(reattached, [], "A delivered request came back.")

        requests.open(path: "/chat/later")
        XCTAssertEqual(delivered, ["/chat/early"])
        XCTAssertEqual(reattached, ["/chat/later"])
    }

    /// A shortcut usually arrives as the App returns to the foreground, when
    /// the App may be refreshing the account or updating push on its own.
    /// Those keep the selection, so the open waits for them and then opens
    /// the main Bot's conversation instead of being dropped as busy, unless
    /// the user moved on meanwhile (here: opened Account).
    @MainActor
    func testMainBotShortcutWaitsForASelectionKeepingRefresh() async throws {
        for userMovesOn in [false, true] {
            let held = HeldSessionReads()
            addTeardownBlock { held.release.signal() }
            let (appModel, _) = try await makeFixtureAppModel(
                storedSelection: Self.instanceOneSelection,
                heldSessionReads: held
            )
            try await waitUntil("The restored open") {
                appModel.runtimeIdentity == 1
            }
            let refresh = Task { @MainActor in
                try await appModel.mobileSessionCoordinator.refresh()
            }
            try await waitUntil("The refresh's session read") {
                held.count.current == 2
            }
            XCTAssertTrue(
                appModel.mobileSessionCoordinator.isHeldBySelectionKeepingOperation
            )

            appModel.openSelectedInstance(path: OpenMainBotIntent.path)
            try await Task.sleep(for: .milliseconds(200))
            XCTAssertEqual(
                appModel.runtimeIdentity, 1, "It opened during the refresh."
            )
            if userMovesOn {
                appModel.showAccount()
                guard case .accountOverBrowser = appModel.route else {
                    XCTFail("Account did not cover the runtime")
                    return
                }
            }

            held.release.signal()
            _ = try await refresh.value
            if userMovesOn {
                try await Task.sleep(for: .milliseconds(200))
                XCTAssertEqual(appModel.runtimeIdentity, 1)
                guard case .accountOverBrowser = appModel.route else {
                    XCTFail("The waited open replaced Account")
                    return
                }
            } else {
                try await waitUntil("The shortcut's open after the refresh") {
                    appModel.runtimeIdentity == 2
                }
                _ = try await waitForPushRuntime(
                    appModel,
                    instanceID: "instance-1"
                )
            }
        }
    }

    /// A notification tap usually brings the App to the foreground, where it
    /// may be updating push or refreshing the account on its own. Those keep
    /// the selection, so the tap waits for them and then opens its
    /// conversation instead of being dropped to the instance list.
    @MainActor
    func testAPushTapWaitsForASelectionKeepingOperation() async throws {
        let held = HeldSessionReads()
        addTeardownBlock { held.release.signal() }
        let (appModel, _) = try await makeFixtureAppModel(
            storedSelection: Self.instanceOneSelection,
            heldSessionReads: held
        )
        try await waitUntil("The restored open") {
            appModel.runtimeIdentity == 1
        }
        let refresh = Task { @MainActor in
            try await appModel.mobileSessionCoordinator.refresh()
        }
        try await waitUntil("The refresh's session read") {
            held.count.current == 2
        }
        XCTAssertTrue(
            appModel.mobileSessionCoordinator.isHeldBySelectionKeepingOperation
        )

        appModel.pushCoordinator.handleNotificationTap(
            userInfo: [
                "account_id": "account-1",
                "instance_origin": "https://instance-two.example",
                "url": "/chat/waited",
            ]
        )
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertNotEqual(
            appModel.route, .onboarding(.instances),
            "The tap was dropped to the instance list."
        )
        XCTAssertEqual(
            appModel.runtimeIdentity, 1, "It opened during the refresh."
        )

        held.release.signal()
        _ = try await refresh.value
        _ = try await waitForPushRuntime(appModel, instanceID: "instance-2")
    }

    /// The shortcut reaches Settings > Action Button only through the App
    /// Intents metadata Xcode extracts into the App bundle, with its
    /// localized title and Siri phrases beside it.
    @MainActor
    func testMainBotShortcutIsInTheAppIntentsMetadata() throws {
        let metadataURL = try XCTUnwrap(
            Bundle.main.url(
                forResource: "Metadata",
                withExtension: "appintents"
            ),
            "The App bundle has no Metadata.appintents"
        ).appendingPathComponent("extract.actionsdata")
        let metadata = try XCTUnwrap(
            JSONSerialization.jsonObject(
                with: Data(contentsOf: metadataURL)
            ) as? [String: Any]
        )
        let actions = try XCTUnwrap(metadata["actions"] as? [String: Any])
        let action = try XCTUnwrap(
            actions["OpenMainBotIntent"] as? [String: Any]
        )
        XCTAssertEqual(action["openAppWhenRun"] as? Bool, true)
        XCTAssertEqual(
            (action["title"] as? [String: Any])?["key"] as? String,
            "Open Main Bot"
        )
        let shortcuts = try XCTUnwrap(
            metadata["autoShortcuts"] as? [[String: Any]]
        )
        let shortcut = try XCTUnwrap(
            shortcuts.first {
                $0["actionIdentifier"] as? String == "OpenMainBotIntent"
            }
        )
        XCTAssertEqual(
            (shortcut["shortTitle"] as? [String: Any])?["key"] as? String,
            "Open Main Bot"
        )
        XCTAssertEqual(
            shortcut["systemImageName"] as? String,
            "bubble.left.and.bubble.right"
        )
        // Talking to the main Bot is the background voice shortcut.
        let voice = try XCTUnwrap(
            shortcuts.first {
                $0["actionIdentifier"] as? String == "SpeakToMainBotIntent"
            }
        )
        XCTAssertEqual(
            (voice["shortTitle"] as? [String: Any])?["key"] as? String,
            "Talk to Main Bot"
        )
        XCTAssertEqual(
            Set((voice["phraseTemplates"] as? [[String: Any]] ?? []).compactMap { $0["key"] as? String }),
            ["Talk to Main Bot in ${applicationName}"]
        )
        let phrases = Set(
            (shortcut["phraseTemplates"] as? [[String: Any]] ?? []).compactMap {
                $0["key"] as? String
            }
        )
        XCTAssertEqual(phrases, ["Open Main Bot in ${applicationName}"])

        let chinese = try XCTUnwrap(
            Bundle.main.path(forResource: "zh-Hans", ofType: "lproj")
                .flatMap(Bundle.init(path:))
        )
        XCTAssertEqual(
            chinese.localizedString(
                forKey: "Open Main Bot",
                value: nil,
                table: nil
            ),
            "打开主伙伴"
        )
        XCTAssertEqual(
            chinese.localizedString(forKey: "Talk to Main Bot", value: nil, table: nil),
            "和主伙伴说话"
        )
        for phrase in phrases.union(["Talk to Main Bot in ${applicationName}"]) {
            let localized = chinese.localizedString(
                forKey: phrase,
                value: nil,
                table: "AppShortcuts"
            )
            XCTAssertNotEqual(localized, phrase)
            XCTAssertTrue(localized.contains("${applicationName}"), localized)
            XCTAssertTrue(localized.contains("主伙伴"), localized)
        }
    }

    @MainActor
    func testWebViewFactoryUsesTheSameKeyboardLayoutForPrimaryAndChild() {
        let factory = WebViewFactory(
            instanceOrigin: instance,
            websiteDataStore: .nonPersistent()
        )
        let delegate = WebViewDelegateProbe()
        let primary = factory.makeWebView(delegate: delegate)
        let child = factory.makeWebView(
            configuration: primary.configuration,
            delegate: delegate
        )
        let primaryContainer = UIView()
        let childContainer = UIView()

        let primaryConstraints = factory.install(
            primary,
            in: primaryContainer,
            extent: .container
        )
        let childConstraints = factory.install(
            child,
            in: childContainer,
            extent: .safeArea
        )

        XCTAssertTrue(factory.isManaging(primary))
        XCTAssertTrue(factory.isManaging(child))
        assertVerticalConstraints(
            primaryConstraints,
            webView: primary,
            top: primaryContainer,
            bottom: primaryContainer
        )
        assertVerticalConstraints(
            childConstraints,
            webView: child,
            top: childContainer.safeAreaLayoutGuide,
            bottom: childContainer.safeAreaLayoutGuide
        )
        XCTAssertTrue(
            primary.configuration.userContentController
                === child.configuration.userContentController
        )
        #if DEBUG
        XCTAssertTrue(primary.isInspectable)
        XCTAssertTrue(child.isInspectable)
        #else
        XCTAssertFalse(primary.isInspectable)
        XCTAssertFalse(child.isInspectable)
        #endif
    }

    @MainActor
    func testKeyboardViewportUsesDockedFramesAndWillHideRestoresTheBaseline() {
        for bottomEdge in [
            KeyboardViewportLayoutController.BottomEdge.container,
            .safeArea,
        ] {
            assertKeyboardViewportRows(bottomEdge: bottomEdge)
        }
    }

    @MainActor
    private func assertKeyboardViewportRows(
        bottomEdge: KeyboardViewportLayoutController.BottomEdge
    ) {
        let fixture = KeyboardViewportFixture(bottomEdge: bottomEdge)
        let safeAreaBottom = fixture.safeAreaBottom
        let restingBottom = fixture.restingBottom
        let keyboardTop = safeAreaBottom - 278
        let shortcutBarTop = safeAreaBottom - 48
        let rows: [
            (
                name: String,
                notification: Notification.Name,
                frame: CGRect,
                expectedBottom: CGFloat
            )
        ] = [
            (
                "software keyboard",
                UIResponder.keyboardWillChangeFrameNotification,
                fixture.dockedKeyboardFrame(top: keyboardTop),
                keyboardTop
            ),
            (
                "external keyboard shortcut bar",
                UIResponder.keyboardWillChangeFrameNotification,
                fixture.dockedKeyboardFrame(top: shortcutBarTop),
                shortcutBarTop
            ),
            (
                "floating frame above the bottom",
                UIResponder.keyboardWillChangeFrameNotification,
                CGRect(
                    x: 80,
                    y: keyboardTop,
                    width: 220,
                    height: 200
                ),
                restingBottom
            ),
            (
                "frame outside the horizontal safe area",
                UIResponder.keyboardWillChangeFrameNotification,
                CGRect(
                    x: fixture.containerView.bounds.maxX + 10,
                    y: keyboardTop,
                    width: 200,
                    height: fixture.containerView.bounds.maxY - keyboardTop
                ),
                restingBottom
            ),
            (
                "keyboard completely offscreen",
                UIResponder.keyboardWillChangeFrameNotification,
                fixture.offscreenKeyboardFrame(),
                restingBottom
            ),
            (
                "willHide without didHide",
                UIResponder.keyboardWillHideNotification,
                fixture.offscreenKeyboardFrame(),
                restingBottom
            ),
        ]

        for row in rows {
            fixture.postKeyboardFrame(
                row.frame,
                notification: row.notification
            )
            XCTAssertEqual(
                fixture.contentBottom,
                row.expectedBottom,
                accuracy: 0.5,
                "\(row.name) (\(bottomEdge))"
            )
        }
    }

    @MainActor
    func testKeyboardViewportUsesTheUIKitAnimationPath() {
        let fixture = KeyboardViewportFixture(bottomEdge: .container)
        let keyboardTop = fixture.safeAreaBottom - 278

        let animationsWereEnabled = UIView.areAnimationsEnabled
        UIView.setAnimationsEnabled(false)
        defer {
            UIView.setAnimationsEnabled(animationsWereEnabled)
        }
        fixture.postKeyboardFrame(
            fixture.dockedKeyboardFrame(top: keyboardTop),
            duration: 0.31,
            curve: .easeOut
        )

        XCTAssertEqual(fixture.contentBottom, keyboardTop, accuracy: 0.5)
    }

    @MainActor
    func testKeyboardViewportRecalculatesAfterRotationAndBackgrounding() {
        for bottomEdge in [
            KeyboardViewportLayoutController.BottomEdge.container,
            .safeArea,
        ] {
            assertKeyboardViewportRecalculation(bottomEdge: bottomEdge)
        }
    }

    @MainActor
    private func assertKeyboardViewportRecalculation(
        bottomEdge: KeyboardViewportLayoutController.BottomEdge
    ) {
        let fixture = KeyboardViewportFixture(bottomEdge: bottomEdge)
        let portraitKeyboardTop = fixture.safeAreaBottom - 278
        fixture.postKeyboardFrame(
            fixture.dockedKeyboardFrame(top: portraitKeyboardTop)
        )
        XCTAssertEqual(
            fixture.contentBottom,
            portraitKeyboardTop,
            accuracy: 0.5
        )

        fixture.window.bounds = CGRect(
            x: 0,
            y: 0,
            width: fixture.window.bounds.height,
            height: fixture.window.bounds.width
        )
        fixture.containerView.frame = fixture.window.bounds.insetBy(
            dx: 8,
            dy: 20
        )
        fixture.layoutController.refreshForContainerGeometryChange()
        XCTAssertEqual(
            fixture.contentBottom,
            fixture.restingBottom,
            accuracy: 0.5
        )

        let landscapeKeyboardTop = fixture.safeAreaBottom - 119
        fixture.postKeyboardFrame(
            fixture.dockedKeyboardFrame(top: landscapeKeyboardTop)
        )
        XCTAssertEqual(
            fixture.contentBottom,
            landscapeKeyboardTop,
            accuracy: 0.5
        )

        NotificationCenter.default.post(
            name: UIApplication.didEnterBackgroundNotification,
            object: nil
        )
        XCTAssertEqual(
            fixture.contentBottom,
            landscapeKeyboardTop,
            accuracy: 0.5
        )

        fixture.postKeyboardFrame(
            fixture.offscreenKeyboardFrame(),
            notification: UIResponder.keyboardWillHideNotification
        )
        XCTAssertEqual(
            fixture.contentBottom,
            fixture.restingBottom,
            accuracy: 0.5
        )

        NotificationCenter.default.post(
            name: UIApplication.willEnterForegroundNotification,
            object: nil
        )
        XCTAssertEqual(
            fixture.contentBottom,
            fixture.restingBottom,
            accuracy: 0.5
        )
    }

    @MainActor
    func testOuterScrollLockWorksPerWebViewAndResetsOnItsCommit() {
        let factory = WebViewFactory(
            instanceOrigin: instance,
            websiteDataStore: .nonPersistent()
        )
        let delegate = WebViewDelegateProbe()
        let primary = factory.makeWebView(delegate: delegate)
        let child = factory.makeWebView(
            configuration: primary.configuration,
            delegate: delegate
        )
        primary.scrollView.isScrollEnabled = true
        primary.scrollView.bounces = true
        child.scrollView.isScrollEnabled = true
        child.scrollView.bounces = true
        // WebKit keeps deriving the inset policy from viewport-fit only while
        // nothing outside it sets the behavior.
        let webKitInsetBehavior = primary.scrollView.contentInsetAdjustmentBehavior

        XCTAssertTrue(factory.setOuterScrollLocked(true, in: primary))
        XCTAssertFalse(primary.scrollView.isScrollEnabled)
        XCTAssertFalse(primary.scrollView.bounces)
        XCTAssertEqual(
            primary.scrollView.contentInsetAdjustmentBehavior,
            webKitInsetBehavior
        )
        XCTAssertEqual(primary.scrollView.contentOffset, .zero)
        XCTAssertTrue(child.scrollView.isScrollEnabled)

        primary.scrollView.setContentOffset(CGPoint(x: 0, y: 40), animated: false)
        factory.resetLockedContentOffsetsForKeyboardChange()
        XCTAssertEqual(primary.scrollView.contentOffset, .zero)

        XCTAssertTrue(factory.setOuterScrollLocked(true, in: child))
        XCTAssertFalse(child.scrollView.isScrollEnabled)
        XCTAssertFalse(child.scrollView.bounces)

        factory.resetForNavigationCommit(in: child)
        XCTAssertFalse(primary.scrollView.isScrollEnabled)
        XCTAssertTrue(child.scrollView.isScrollEnabled)
        XCTAssertTrue(child.scrollView.bounces)

        factory.resetForNavigationCommit(in: primary)
        XCTAssertTrue(primary.scrollView.isScrollEnabled)
        XCTAssertTrue(primary.scrollView.bounces)
        XCTAssertEqual(
            primary.scrollView.contentInsetAdjustmentBehavior,
            webKitInsetBehavior
        )

        XCTAssertFalse(
            factory.setOuterScrollLocked(true, in: WKWebView(frame: .zero))
        )
    }

    @MainActor
    func testFactoryPinsThePrimaryToTheWindowEdgesAndAChildToTheSafeArea() async throws {
        let rootViewController = UIViewController()
        let window = try await makeHomeIndicatorWindow(
            rootViewController: rootViewController
        )
        defer {
            window.rootViewController = nil
            window.isHidden = true
        }
        let safeAreaTop = window.safeAreaInsets.top
        XCTAssertGreaterThan(
            safeAreaTop,
            0,
            "Top-edge checks need a device with a status bar inset."
        )
        let factory = WebViewFactory(
            instanceOrigin: instance,
            websiteDataStore: .nonPersistent()
        )
        let delegate = WebViewDelegateProbe()
        let primary = factory.makeWebView(delegate: delegate)
        let child = factory.makeWebView(
            configuration: primary.configuration,
            delegate: delegate
        )
        let installations: [(WKWebView, WebViewExtent)] = [
            (primary, .container),
            (child, .safeArea),
        ]
        for (webView, extent) in installations {
            let containerView = UIView(frame: rootViewController.view.bounds)
            containerView.autoresizingMask = [.flexibleWidth, .flexibleHeight]
            rootViewController.view.addSubview(containerView)
            factory.install(webView, in: containerView, extent: extent)
        }
        let windowBottom = window.bounds.maxY
        let safeAreaBottom = windowBottom - window.safeAreaInsets.bottom

        XCTAssertEqual(top(of: primary, in: window), window.bounds.minY, accuracy: 0.5)
        XCTAssertEqual(top(of: child, in: window), safeAreaTop, accuracy: 0.5)
        XCTAssertEqual(bottom(of: primary, in: window), windowBottom, accuracy: 0.5)
        XCTAssertEqual(bottom(of: child, in: window), safeAreaBottom, accuracy: 0.5)

        let keyboardTop = safeAreaBottom - 291
        postKeyboardFrame(
            CGRect(
                x: 0,
                y: keyboardTop,
                width: window.bounds.width,
                height: windowBottom - keyboardTop
            ),
            in: window
        )
        XCTAssertEqual(bottom(of: primary, in: window), keyboardTop, accuracy: 0.5)
        XCTAssertEqual(bottom(of: child, in: window), keyboardTop, accuracy: 0.5)

        postKeyboardFrame(
            CGRect(
                x: 0,
                y: windowBottom,
                width: window.bounds.width,
                height: 291
            ),
            in: window,
            notification: UIResponder.keyboardWillHideNotification
        )
        XCTAssertEqual(bottom(of: primary, in: window), windowBottom, accuracy: 0.5)
        XCTAssertEqual(bottom(of: child, in: window), safeAreaBottom, accuracy: 0.5)
    }

    @MainActor
    func testWorkbenchPadsTheHomeIndicatorOnceAndOrdinaryDocumentsKeepTheAutomaticInset() async throws {
        let instanceServer = try LocalHTTPServer { request in
            switch request.path {
            case "/ordinary":
                return LocalHTTPResponse.html(
                    FullBleedFixture.ordinaryDocument(title: "Instance page")
                )
            default:
                return LocalHTTPResponse.html(FullBleedFixture.workbenchDocument)
            }
        }
        let authServer = try LocalHTTPServer { _ in
            LocalHTTPResponse.html(FullBleedFixture.ordinaryDocument(title: "Consent"))
        }
        let instanceBaseURL = try await instanceServer.start()
        let authBaseURL = try await authServer.start()
        defer {
            instanceServer.stop()
            authServer.stop()
        }
        let instanceOrigin = try XCTUnwrap(
            WebOrigin(url: instanceBaseURL, requiresHTTPS: false)
        )
        let authOrigin = try XCTUnwrap(
            WebOrigin(url: authBaseURL, requiresHTTPS: false)
        )
        let controller = makeRuntimeController(
            instanceOrigin: instanceOrigin,
            navigationPolicy: NavigationPolicy(
                instanceOrigins: [instanceOrigin],
                authenticationOrigins: [authOrigin]
            )
        )
        let window = try await makeHomeIndicatorWindow(
            rootViewController: controller
        )
        defer {
            window.rootViewController = nil
            window.isHidden = true
        }
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        let homeIndicatorInset = window.safeAreaInsets.bottom
        XCTAssertEqual(
            bottom(of: webView, in: window),
            window.bounds.maxY,
            accuracy: 0.5
        )

        // The document locks its outer scroll as the Workbench AppShell does.
        try await waitForTitle("Workbench", in: webView)
        // WebKit applies the cover declaration across separate updates: the
        // inset behavior, the initial containing block, the env() value, and
        // the fixed-position layout viewport. Wait for all of them together;
        // a layout viewport that never reaches the bottom still fails here.
        try await waitUntil {
            let padding = await self.paddingBottom(of: "#tab-bar", in: webView)
            let tabBarBottom = try? await webView.evaluateJavaScript(
                "document.querySelector('#tab-bar').getBoundingClientRect().bottom"
            ) as? Double
            return abs((padding ?? -1) - homeIndicatorInset) < 0.5
                && webView.scrollView.adjustedContentInset.bottom == 0
                && abs((tabBarBottom ?? -1) - Double(webView.bounds.height)) < 0.5
        }
        XCTAssertEqual(webView.scrollView.contentInsetAdjustmentBehavior, .never)
        let lockedResult = try await webView.evaluateJavaScript(
            """
            JSON.stringify({
              tabBarBottom: document.querySelector("#tab-bar")
                .getBoundingClientRect().bottom,
              viewport: document.querySelector('meta[name="viewport"]')
                .getAttribute("content")
            })
            """
        )
        let locked = try jsonObject(from: lockedResult)
        // The tab bar's own background reaches the screen bottom.
        XCTAssertEqual(
            try XCTUnwrap(locked["tabBarBottom"] as? Double),
            Double(webView.bounds.height),
            accuracy: 0.5
        )
        XCTAssertEqual(
            locked["viewport"] as? String,
            FullBleedFixture.workbenchViewport + ", viewport-fit=cover"
        )

        // Unmounting the AppShell returns the same document to its declaration.
        let unlockedViewport = try await webView.callAsyncJavaScript(
            """
            await window.avibeNative.call(
              "viewport.setOuterScrollLocked",
              {locked: false}
            );
            return document.querySelector('meta[name="viewport"]')
              .getAttribute("content");
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? String
        XCTAssertEqual(unlockedViewport, FullBleedFixture.workbenchViewport)
        try await waitForAutomaticBottomInset(
            homeIndicatorInset,
            probe: "#tab-bar",
            in: webView
        )

        // A remounted AppShell locks again; leaving the document releases it.
        _ = try await webView.callAsyncJavaScript(
            """
            await window.avibeNative.call(
              "viewport.setOuterScrollLocked",
              {locked: true}
            );
            return true;
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        try await waitUntil {
            webView.scrollView.adjustedContentInset.bottom == 0
        }
        webView.load(
            URLRequest(url: authBaseURL.appendingPathComponent("consent"))
        )
        try await waitForTitle("Consent", in: webView)
        try await waitForAutomaticBottomInset(
            homeIndicatorInset,
            probe: "#last",
            in: webView
        )

        webView.load(
            URLRequest(url: instanceBaseURL.appendingPathComponent("ordinary"))
        )
        try await waitForTitle("Instance page", in: webView)
        try await waitForAutomaticBottomInset(
            homeIndicatorInset,
            probe: "#last",
            in: webView
        )
    }

    @MainActor
    func testWorkbenchDrawsUnderTheStatusBarAndChildWindowsKeepTheSafeArea() async throws {
        let instanceServer = try LocalHTTPServer { request in
            switch request.path {
            case "/child":
                return LocalHTTPResponse.html(
                    FullBleedFixture.ordinaryDocument(title: "Child")
                )
            default:
                return LocalHTTPResponse.html(
                    FullBleedFixture.topEdgeWorkbenchDocument
                )
            }
        }
        let authServer = try LocalHTTPServer { _ in
            LocalHTTPResponse.html(FullBleedFixture.ordinaryDocument(title: "Consent"))
        }
        let instanceBaseURL = try await instanceServer.start()
        let authBaseURL = try await authServer.start()
        defer {
            instanceServer.stop()
            authServer.stop()
        }
        let instanceOrigin = try XCTUnwrap(
            WebOrigin(url: instanceBaseURL, requiresHTTPS: false)
        )
        let authOrigin = try XCTUnwrap(
            WebOrigin(url: authBaseURL, requiresHTTPS: false)
        )
        let controller = makeRuntimeController(
            instanceOrigin: instanceOrigin,
            navigationPolicy: NavigationPolicy(
                instanceOrigins: [instanceOrigin],
                authenticationOrigins: [authOrigin]
            )
        )
        let window = try await makeHomeIndicatorWindow(
            rootViewController: controller
        )
        defer {
            window.rootViewController = nil
            window.isHidden = true
        }
        let statusBarInset = window.safeAreaInsets.top
        XCTAssertGreaterThan(
            statusBarInset,
            0,
            "Top-edge checks need a device with a status bar inset."
        )
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        XCTAssertEqual(top(of: webView, in: window), window.bounds.minY, accuracy: 0.5)

        // The locked AppShell pads the status bar once, through env().
        try await waitForTitle("Workbench", in: webView)
        try await waitUntil {
            let padding = await self.padding(.top, of: "#app-header", in: webView)
            let headerTop = try? await webView.evaluateJavaScript(
                "document.querySelector('#app-header').getBoundingClientRect().top"
            ) as? Double
            return abs((padding ?? -1) - statusBarInset) < 0.5
                && webView.scrollView.adjustedContentInset.top == 0
                && headerTop.map { abs($0) < 0.5 } == true
        }

        // A child window keeps the safe area, here below its navigation bar,
        // and cannot drive the status bar.
        _ = try await webView.evaluateJavaScript(
            "document.querySelector('#open-child').click()"
        )
        var popupNavigation: UINavigationController?
        try await waitUntil {
            popupNavigation = controller.presentedViewController
                as? UINavigationController
            return popupNavigation != nil
        }
        let popupController = try XCTUnwrap(popupNavigation?.topViewController)
        var childWebView: WKWebView?
        try await waitUntil {
            guard
                let popupView = popupController.viewIfLoaded,
                popupView.window != nil,
                let child = popupView.subviews.compactMap({ $0 as? WKWebView }).first
            else {
                return false
            }
            popupView.layoutIfNeeded()
            childWebView = child
            let safeAreaTop = popupView.safeAreaLayoutGuide.layoutFrame.minY
            return safeAreaTop > 0 && abs(child.frame.minY - safeAreaTop) < 0.5
        }
        let child = try XCTUnwrap(childWebView)
        XCTAssertEqual(
            child.frame.minY,
            popupController.view.safeAreaLayoutGuide.layoutFrame.minY,
            accuracy: 0.5
        )
        try await waitForTitle("Child", in: child)
        let childSchemeResult = try await child.callAsyncJavaScript(
            """
            try {
              await window.avibeNative.call(
                "appearance.colorSchemeChanged",
                {scheme: "dark"}
              );
              return "accepted";
            } catch (error) {
              return error.code;
            }
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? String
        XCTAssertEqual(childSchemeResult, "forbidden")
        XCTAssertNil(controller.pageColorScheme)
        popupNavigation?.dismiss(animated: false)
        try await waitUntil {
            controller.presentedViewController == nil
        }

        // An unlocked document keeps WebKit's automatic top inset.
        webView.load(
            URLRequest(url: authBaseURL.appendingPathComponent("consent"))
        )
        try await waitForTitle("Consent", in: webView)
        try await waitUntil {
            let padding = await self.padding(.top, of: "#first", in: webView)
            return padding == 0
                && abs(
                    webView.scrollView.adjustedContentInset.top - statusBarInset
                ) < 0.5
        }
    }

    /// The owner's report: an explicit Web theme that differs from the
    /// system. The status bar text follows what the page draws under it,
    /// live, while the WebView keeps the system appearance, so
    /// `prefers-color-scheme` stays the system's and a page that follows the
    /// system can still follow it.
    @MainActor
    func testPageSchemeDrivesTheStatusBarWhileTheWebViewKeepsTheSystemAppearance() async throws {
        let server = try LocalHTTPServer { _ in
            LocalHTTPResponse.html(FullBleedFixture.themedDocument)
        }
        let baseURL = try await server.start()
        defer {
            server.stop()
        }
        let instanceOrigin = try XCTUnwrap(
            WebOrigin(url: baseURL, requiresHTTPS: false)
        )
        let scene = try XCTUnwrap(
            UIApplication.shared.connectedScenes
                .compactMap { $0 as? UIWindowScene }
                .first
        )
        // The scene's own appearance stands in for the system setting.
        scene.traitOverrides.userInterfaceStyle = .dark
        defer {
            scene.traitOverrides.remove(UITraitUserInterfaceStyle.self)
        }
        var runtimeController: WebViewController?
        var reportedSchemes: [PageColorScheme?] = []
        let hostingController = UIHostingController(
            rootView: WebViewContainer(
                instanceOrigin: instanceOrigin,
                websiteDataStore: .nonPersistent(),
                showAccount: {},
                accountFallbackVisibilityChanged: { _ in },
                pageColorSchemeChanged: { reportedSchemes.append($0) },
                didCreateController: { runtimeController = $0 },
                didReleaseWebViews: { _ in },
                didStartLoading: {},
                didFinishLoading: {},
                didFailLoading: {}
            )
            .ignoresSafeArea()
        )
        let window = try await makeHomeIndicatorWindow(
            rootViewController: hostingController
        )
        defer {
            _ = runtimeController?.invalidateForAccountTransition()
            window.rootViewController = nil
            window.isHidden = true
        }
        let controller = try XCTUnwrap(runtimeController)
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Themed", in: webView)

        func expectStatusBar(
            page scheme: PageColorScheme,
            style: UIStatusBarStyle,
            systemDark: Bool,
            line: UInt = #line
        ) async throws {
            let systemStyle: UIUserInterfaceStyle = systemDark ? .dark : .light
            try await waitUntil {
                let prefersDark = try? await webView.evaluateJavaScript(
                    "matchMedia('(prefers-color-scheme: dark)').matches"
                ) as? Bool
                return controller.pageColorScheme == scheme
                    && scene.statusBarManager?.statusBarStyle == style
                    && webView.traitCollection.userInterfaceStyle == systemStyle
                    && prefersDark == systemDark
            }
            XCTAssertTrue(hostingController.childForStatusBarStyle === controller, line: line)
            XCTAssertEqual(controller.preferredStatusBarStyle, style, line: line)
            XCTAssertEqual(reportedSchemes.last ?? nil, scheme, line: line)
            // Nothing overrides the WebView's appearance.
            XCTAssertEqual(controller.overrideUserInterfaceStyle, .unspecified, line: line)
            XCTAssertEqual(webView.overrideUserInterfaceStyle, .unspecified, line: line)
            XCTAssertFalse(
                controller.traitOverrides.contains(UITraitUserInterfaceStyle.self),
                line: line
            )
        }
        func setTheme(_ theme: String?) async throws {
            _ = try await webView.callAsyncJavaScript(
                """
                if (theme === null) {
                  document.documentElement.removeAttribute("data-theme");
                } else {
                  document.documentElement.setAttribute("data-theme", theme);
                }
                return true;
                """,
                arguments: ["theme": theme ?? NSNull()],
                in: nil,
                contentWorld: .page
            )
        }

        // Explicit light theme while the system is dark.
        try await setTheme("light")
        try await expectStatusBar(page: .light, style: .darkContent, systemDark: true)
        // A live switch to the dark theme.
        try await setTheme("dark")
        try await expectStatusBar(page: .dark, style: .lightContent, systemDark: true)
        // The system turns light under an explicit dark theme.
        scene.traitOverrides.userInterfaceStyle = .light
        try await expectStatusBar(page: .dark, style: .lightContent, systemDark: false)
        // A live switch to the light theme.
        try await setTheme("light")
        try await expectStatusBar(page: .light, style: .darkContent, systemDark: false)
        // The system theme follows live system changes both ways.
        try await setTheme(nil)
        try await expectStatusBar(page: .light, style: .darkContent, systemDark: false)
        scene.traitOverrides.userInterfaceStyle = .dark
        try await expectStatusBar(page: .dark, style: .lightContent, systemDark: true)
        scene.traitOverrides.userInterfaceStyle = .light
        try await expectStatusBar(page: .light, style: .darkContent, systemDark: false)

        // A layer that is dark in every theme, such as the image viewer,
        // declares its scheme; while it covers the top the text turns light,
        // and it returns to the theme's when the layer leaves.
        try await setTheme("light")
        _ = try await webView.evaluateJavaScript(
            """
            (() => {
              const layer = document.createElement("div");
              layer.id = "dark-layer";
              layer.style.cssText =
                "position: fixed; inset: 0; color-scheme: dark; background: rgb(0 0 0 / 0.8)";
              document.body.append(layer);
              return true;
            })()
            """
        )
        try await expectStatusBar(page: .dark, style: .lightContent, systemDark: false)
        _ = try await webView.evaluateJavaScript(
            "document.querySelector('#dark-layer').remove(); true"
        )
        try await expectStatusBar(page: .light, style: .darkContent, systemDark: false)
    }

    @MainActor
    func testWebViewTintColorFollowsPageColorScheme() async throws {
        func sRGBHex(_ color: UIColor) -> String? {
            var red: CGFloat = 0
            var green: CGFloat = 0
            var blue: CGFloat = 0
            var alpha: CGFloat = 0
            guard color.getRed(&red, green: &green, blue: &blue, alpha: &alpha) else {
                return nil
            }
            XCTAssertEqual(alpha, 1, accuracy: 0.001)
            return String(
                format: "#%02X%02X%02X",
                Int((red * 255).rounded()),
                Int((green * 255).rounded()),
                Int((blue * 255).rounded())
            )
        }

        let lightTraits = UITraitCollection(userInterfaceStyle: .light)
        let darkTraits = UITraitCollection(userInterfaceStyle: .dark)
        let assetAccent = try XCTUnwrap(UIColor(named: "AccentColor"))
        let expectedLightHex = try XCTUnwrap(sRGBHex(assetAccent.resolvedColor(with: lightTraits)))
        let expectedDarkHex = try XCTUnwrap(sRGBHex(assetAccent.resolvedColor(with: darkTraits)))
        XCTAssertEqual(expectedLightHex, "#10B981")
        XCTAssertEqual(expectedDarkHex, "#5BFFA0")

        let instanceServer = try LocalHTTPServer { _ in
            LocalHTTPResponse.html(FullBleedFixture.themedDocument)
        }
        let authServer = try LocalHTTPServer { _ in
            LocalHTTPResponse.html(FullBleedFixture.ordinaryDocument(title: "Consent"))
        }
        let instanceBaseURL = try await instanceServer.start()
        let authBaseURL = try await authServer.start()
        defer {
            instanceServer.stop()
            authServer.stop()
        }
        let instanceOrigin = try XCTUnwrap(
            WebOrigin(url: instanceBaseURL, requiresHTTPS: false)
        )
        let authOrigin = try XCTUnwrap(
            WebOrigin(url: authBaseURL, requiresHTTPS: false)
        )
        let scene = try XCTUnwrap(
            UIApplication.shared.connectedScenes
                .compactMap { $0 as? UIWindowScene }
                .first
        )
        scene.traitOverrides.userInterfaceStyle = .dark
        defer {
            scene.traitOverrides.remove(UITraitUserInterfaceStyle.self)
        }
        let controller = makeRuntimeController(
            instanceOrigin: instanceOrigin,
            navigationPolicy: NavigationPolicy(
                instanceOrigins: [instanceOrigin],
                authenticationOrigins: [authOrigin]
            )
        )
        let window = try await makeHomeIndicatorWindow(
            rootViewController: controller
        )
        let inheritedTint = UIColor(
            red: 0x33 / 255.0,
            green: 0x4D / 255.0,
            blue: 0x66 / 255.0,
            alpha: 1
        )
        window.tintColor = inheritedTint
        defer {
            _ = controller.invalidateForAccountTransition()
            window.rootViewController = nil
            window.isHidden = true
        }
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Themed", in: webView)

        func setTheme(_ theme: String?) async throws {
            _ = try await webView.callAsyncJavaScript(
                """
                if (theme === null) {
                  document.documentElement.removeAttribute("data-theme");
                } else {
                  document.documentElement.setAttribute("data-theme", theme);
                }
                return true;
                """,
                arguments: ["theme": theme ?? NSNull()],
                in: nil,
                contentWorld: .page
            )
        }

        func expectTint(
            page scheme: PageColorScheme,
            hex expectedHex: String,
            oppositeTraits: UITraitCollection,
            systemDark: Bool,
            line: UInt = #line
        ) async throws {
            let systemStyle: UIUserInterfaceStyle = systemDark ? .dark : .light
            try await waitUntil {
                let prefersDark = try? await webView.evaluateJavaScript(
                    "matchMedia('(prefers-color-scheme: dark)').matches"
                ) as? Bool
                return controller.pageColorScheme == scheme
                    && webView.traitCollection.userInterfaceStyle == systemStyle
                    && prefersDark == systemDark
            }
            XCTAssertEqual(sRGBHex(webView.tintColor), expectedHex, line: line)
            XCTAssertEqual(
                sRGBHex(webView.tintColor.resolvedColor(with: oppositeTraits)),
                expectedHex,
                line: line
            )
            XCTAssertEqual(controller.overrideUserInterfaceStyle, .unspecified, line: line)
            XCTAssertEqual(webView.overrideUserInterfaceStyle, .unspecified, line: line)
        }

        // Explicit light page under dark system appearance: calm emerald handles,
        // while prefers-color-scheme still reflects the dark system.
        try await setTheme("light")
        try await expectTint(
            page: .light,
            hex: expectedLightHex,
            oppositeTraits: darkTraits,
            systemDark: true
        )

        // Live switch to dark page after load updates the tint (no stale value).
        try await setTheme("dark")
        try await expectTint(
            page: .dark,
            hex: expectedDarkHex,
            oppositeTraits: lightTraits,
            systemDark: true
        )

        // System flips to light while page stays dark, then page flips back to light.
        scene.traitOverrides.userInterfaceStyle = .light
        try await expectTint(
            page: .dark,
            hex: expectedDarkHex,
            oppositeTraits: lightTraits,
            systemDark: false
        )
        try await setTheme("light")
        try await expectTint(
            page: .light,
            hex: expectedLightHex,
            oppositeTraits: darkTraits,
            systemDark: false
        )

        // Navigating to another origin clears pageColorScheme to nil, which resets
        // webView.tintColor to nil so UIKit inherits the window's default tint.
        webView.load(
            URLRequest(url: authBaseURL.appendingPathComponent("consent"))
        )
        try await waitForTitle("Consent", in: webView)
        try await waitUntil {
            controller.pageColorScheme == nil
        }
        XCTAssertEqual(sRGBHex(webView.tintColor), "#334D66")
        XCTAssertEqual(controller.overrideUserInterfaceStyle, .unspecified)
        XCTAssertEqual(webView.overrideUserInterfaceStyle, .unspecified)
    }

    @MainActor
    func testBrowserRouteLetsThePrimaryWebViewReachTheWindowTopAndBottom() async throws {
        let server = try LocalHTTPServer { request in
            switch (request.method, request.path) {
            case ("GET", "/api/config/auth"):
                return .json("{}")
            case ("GET", "/api/mobile/session"):
                return .json(
                    """
                    {
                      "account": {
                        "id": "account",
                        "email": "max@example.com"
                      },
                      "instances": [
                        {
                          "id": "instance",
                          "name": "Unreachable",
                          "host": "full-bleed.invalid",
                          "url": "https://full-bleed.invalid",
                          "relationship": "owner",
                          "owner_email": "max@example.com",
                          "available": true
                        }
                      ]
                    }
                    """
                )
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        addTeardownBlock {
            server.stop()
        }
        let suiteName = "NavigationPolicyTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        addTeardownBlock {
            defaults.removePersistentDomain(forName: suiteName)
        }
        let storeCleanup = NamedDataStoreCleanup()
        addTeardownBlock {
            _ = await storeCleanup.remove()
        }

        let appModel = makeTestAppModel(
            defaults: defaults,
            controlPlane: MobileControlPlaneConfiguration(
                testBaseURL: baseURL
            )
        )
        storeCleanup.identifier = appModel.websiteDataStore.identifier
        storeCleanup.own(app: appModel)
        try await waitUntil {
            (
                try? appModel.mobileSessionCoordinator.selectInstance(
                    id: "instance"
                )
            ) != nil
        }
        let hostingController = UIHostingController(
            rootView: RootView().environmentObject(appModel)
        )
        let window = try await makeHomeIndicatorWindow(
            rootViewController: hostingController
        )
        defer {
            // The app never destroys its root hosting view, so release the
            // runtime as an account transition does first. Dismantling a live
            // runtime inside SwiftUI's graph teardown writes BrowserScreen
            // state during that teardown.
            if let runtimeController = primaryRuntimeWebView(
                in: hostingController.view
            )?.superview?.next as? WebViewController {
                appModel.recordRuntimeReleaseBarrier(
                    runtimeController.invalidateForAccountTransition()
                )
            }
            window.rootViewController = nil
            window.isHidden = true
        }

        var runtimeWebView: WKWebView?
        try await waitUntil {
            runtimeWebView = self.primaryRuntimeWebView(in: hostingController.view)
            return runtimeWebView != nil
        }
        let webView = try XCTUnwrap(runtimeWebView)
        try await waitUntil {
            abs(self.top(of: webView, in: window) - window.bounds.minY) < 0.5
                && abs(self.bottom(of: webView, in: window) - window.bounds.maxY) < 0.5
        }
        XCTAssertGreaterThan(window.safeAreaInsets.top, 0)
        XCTAssertEqual(
            top(of: webView, in: window),
            window.bounds.minY,
            accuracy: 0.5
        )
        XCTAssertEqual(
            bottom(of: webView, in: window),
            window.bounds.maxY,
            accuracy: 0.5
        )
    }

    @MainActor
    func testColdLaunchPushTapWaitsForAccountBootstrap() async throws {
        let sessionHeaders = FixtureEvent(description: "session response headers")
        let sessionRelease = DispatchSemaphore(value: 0)
        let server = try LocalHTTPServer { request in
            switch (request.method, request.path) {
            case ("GET", "/api/config/auth"):
                return .json("{}")
            case ("GET", "/api/mobile/session"):
                let body = """
                {
                  "account": {
                    "id": "account-1",
                    "email": "max@example.com"
                  },
                  "instances": [
                    {
                      "id": "instance-1",
                      "name": "Push target",
                      "host": "instance.example",
                      "url": "https://instance.example",
                      "relationship": "owner",
                      "owner_email": "max@example.com",
                      "available": true
                    }
                  ]
                }
                """
                return LocalHTTPResponse(
                    status: 200,
                    headers: [("Content-Type", "application/json")],
                    body: Data(body.utf8),
                    headersSentEvent: sessionHeaders,
                    bodyRelease: sessionRelease
                )
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        addTeardownBlock {
            sessionRelease.signal()
            server.stop()
        }
        let suiteName = "NavigationPolicyTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        addTeardownBlock {
            defaults.removePersistentDomain(forName: suiteName)
        }

        addTeardownBlock { @MainActor [self] in
            server.requests.attach(to: self, name: "cold launch bootstrap requests")
        }

        let appModel = makeTestAppModel(
            defaults: defaults,
            controlPlane: MobileControlPlaneConfiguration(
                testBaseURL: baseURL
            )
        )
        // The App's first session request, as long as the App itself
        // allows one account operation (its account page's readiness and
        // the request), not less: a loaded CI runner took 15.7 s here
        // (rc18's backstop, run 45360245740), and a shorter wait fails a
        // bootstrap the App would have finished. The request log, attached
        // at teardown, names the step of one that really stalls.
        await fulfillment(
            of: [sessionHeaders.expectation],
            timeout: WebKitReadiness.standardTransportOperationSeconds
        )

        NotificationCenter.default.post(
            name: .avibePushNotificationTapped,
            object: nil,
            userInfo: [
                "payload": [
                    "account_id": "account-1",
                    "instance_origin": "https://instance.example",
                    "url": "/chat/ses_1?from=notification",
                ],
            ]
        )
        sessionRelease.signal()

        try await waitUntil {
            guard case .browser(let runtime) = appModel.route else {
                return false
            }
            return runtime.instance.id == "instance-1"
        }
    }

    /// SwiftUI's root hosting controller hands the status bar to its newest
    /// representable controller. The bundled sign-in page follows the system
    /// theme, and so does its status bar; over a runtime, the runtime
    /// controller owns it until Account covers that runtime.
    @MainActor
    func testRootViewHandsTheStatusBarToTheSurfaceOnTop() async throws {
        let server = try LocalHTTPServer { request in
            switch (request.method, request.path) {
            case ("GET", "/api/config/auth"):
                return .json("{}")
            case ("GET", "/api/mobile/session"):
                return .json(
                    """
                    {
                      "account": {
                        "id": "account",
                        "email": "max@example.com"
                      },
                      "instances": [
                        {
                          "id": "instance",
                          "name": "Unreachable",
                          "host": "status-bar.invalid",
                          "url": "https://status-bar.invalid",
                          "relationship": "owner",
                          "owner_email": "max@example.com",
                          "available": true
                        }
                      ]
                    }
                    """
                )
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        addTeardownBlock {
            server.stop()
        }
        let suiteName = "NavigationPolicyTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        addTeardownBlock {
            defaults.removePersistentDomain(forName: suiteName)
        }
        let storeCleanup = NamedDataStoreCleanup()
        addTeardownBlock {
            _ = await storeCleanup.remove()
        }
        let appModel = makeTestAppModel(
            defaults: defaults,
            controlPlane: MobileControlPlaneConfiguration(
                testBaseURL: baseURL
            )
        )
        storeCleanup.identifier = appModel.websiteDataStore.identifier
        storeCleanup.own(app: appModel)
        let hostingController = UIHostingController(
            rootView: RootView().environmentObject(appModel)
        )
        let window = try await makeHomeIndicatorWindow(
            rootViewController: hostingController
        )
        let scene = try XCTUnwrap(window.windowScene)
        defer {
            scene.traitOverrides.remove(UITraitUserInterfaceStyle.self)
            if let runtimeController = primaryRuntimeWebView(
                in: hostingController.view
            )?.superview?.next as? WebViewController {
                appModel.recordRuntimeReleaseBarrier(
                    runtimeController.invalidateForAccountTransition()
                )
            }
            window.rootViewController = nil
            window.isHidden = true
        }

        // Sign-in: the bundled page and the status bar follow the system.
        for style in [UIUserInterfaceStyle.dark, .light] {
            scene.traitOverrides.userInterfaceStyle = style
            try await waitUntil {
                guard
                    let onboarding = hostingController.childForStatusBarStyle
                        as? MobileOnboardingViewController,
                    let page = onboarding.viewIfLoaded?.subviews
                        .compactMap({ $0 as? WKWebView }).first
                else {
                    return false
                }
                return onboarding.preferredStatusBarStyle == .default
                    && scene.statusBarManager?.statusBarStyle == .default
                    && page.traitCollection.userInterfaceStyle == style
                    && onboarding.overrideUserInterfaceStyle == .unspecified
            }
        }

        // A runtime owns the status bar; its page has not reported a scheme.
        try await waitUntil {
            (
                try? appModel.mobileSessionCoordinator.selectInstance(
                    id: "instance"
                )
            ) != nil
        }
        var runtime: WebViewController?
        try await waitUntil {
            runtime = hostingController.childForStatusBarStyle
                as? WebViewController
            return runtime != nil
        }
        let runtimeController = try XCTUnwrap(runtime)
        XCTAssertNil(runtimeController.pageColorScheme)
        XCTAssertEqual(runtimeController.preferredStatusBarStyle, .default)

        // Account covers the runtime in a native sheet and takes the status
        // bar, then hands it back to the same runtime.
        appModel.showAccount()
        var coveredOnboarding: MobileOnboardingViewController?
        try await waitUntil {
            coveredOnboarding = self.mobileOnboardingController(
                in: hostingController
            )
            return coveredOnboarding != nil
        }
        XCTAssertEqual(coveredOnboarding?.preferredStatusBarStyle, .default)
        XCTAssertTrue(appModel.route.coversRuntime)
        XCTAssertTrue(appModel.returnToRuntime())
        try await waitUntil {
            hostingController.presentedViewController == nil
                && hostingController.childForStatusBarStyle === runtimeController
        }

        // Consume B through the actual SwiftUI root, not just AppModel's mode.
        appModel.showInstances()
        var namedSheet: MobileOnboardingViewController?
        try await waitUntil {
            namedSheet = self.mobileOnboardingController(in: hostingController)
            let page = namedSheet?.viewIfLoaded?.subviews.compactMap { $0 as? WKWebView }.first
            return page?.url?.fragment == "sheet-instances"
        }
        appModel.showInstances()
        appModel.showAccount()
        XCTAssertTrue(self.mobileOnboardingController(in: hostingController) === namedSheet)
        XCTAssertTrue(appModel.returnToRuntime())
        try await waitUntil {
            hostingController.presentedViewController == nil
                && hostingController.childForStatusBarStyle === runtimeController
        }
        // Consume the parameterized call through RootView's real Runtime
        // bridge wiring, including factory/container callbacks.
        let runtimePage = try XCTUnwrap(runtimeController.livePrimaryWebView)
        // The App's own first navigation of this page (to a host that does
        // not exist) ends first, so the fixture document below always
        // replaces a settled page, not a navigation still under way.
        try await waitUntil("The App's first navigation of the runtime page settles") {
            !runtimePage.isLoading
        }
        let rootProbe = FixtureDocumentLoadProbe()
        runtimePage.navigationDelegate = rootProbe
        try await rootProbe.loadHTML(
            "<!doctype html><title>Selected runtime</title>",
            baseURL: URL(string: "https://status-bar.invalid")!, in: runtimePage
        )
        runtimePage.navigationDelegate = runtimeController
        let accountRootResult = try await runtimePage.callAsyncJavaScript(
            "return JSON.stringify(await window.avibeNative.call('app.showAccount', {start: 'account'}));",
            arguments: [:], in: nil, contentWorld: .page
        )
        XCTAssertEqual(accountRootResult as? String, "null")
        var accountRoot: MobileOnboardingViewController?
        try await waitUntil {
            accountRoot = self.mobileOnboardingController(in: hostingController)
            let page = accountRoot?.viewIfLoaded?.subviews.compactMap { $0 as? WKWebView }.first
            return page?.url?.fragment == "sheet-account"
        }
        appModel.showAccount()
        appModel.showInstances()
        appModel.showAccountRoot()
        XCTAssertTrue(self.mobileOnboardingController(in: hostingController) === accountRoot)
        XCTAssertTrue(appModel.returnToRuntime())
        try await waitUntil {
            hostingController.presentedViewController == nil
                && hostingController.childForStatusBarStyle === runtimeController
        }
    }

    @MainActor
    func testAppInfoWithholdsIdentityUntilTheEnvelopeCommits() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("I3AppInfo.\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        var failing = true
        let store = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"),
            fileIO: FaultingSystemScheduleFileIO(checkpoint: { if failing && $0 == .beforeDirectorySync { throw CocoaError(.fileWriteUnknown) } }))
        let webView = WKWebView(frame: .zero, configuration: NativeBridgeConfiguration.make(
            instanceOrigin: instance, setOuterScrollLocked: { _, _ in false },
            deviceID: { store.installationID }))
        let loader = FixtureDocumentLoadProbe()
        webView.navigationDelegate = loader
        try await loader.loadHTML("<!doctype html><title>Identity</title>", baseURL: instance.url, in: webView)
        func readID() async throws -> String? {
            try await webView.callAsyncJavaScript(
                "return (await window.avibeNative.call('app.info')).device?.id ?? null;",
                arguments: [:], in: nil, contentWorld: .page) as? String
        }
        let uncommitted = try await readID()
        XCTAssertNil(uncommitted)
        failing = false
        XCTAssertTrue(store.retryCommit())
        let committed = try await readID()
        XCTAssertEqual(committed, store.installationID)
        XCTAssertNotNil(committed)
    }

    @MainActor
    func testNativeBridgeIsDiscoverableOnlyInTheInstanceMainFrame() async throws {
        let metadata = NativeShellMetadata(
            shellVersion: "1.2.3 (45)",
            userAgentVersion: "1.2.3"
        )
        var outerScrollRequests: [Bool] = []
        var accountActionRequests: [Bool] = []
        var historyChangeRequests = 0
        weak var primaryWebView: WKWebView?
        let accountShown = expectation(description: "runtime bridge opens account surface")
        let instancesShown = expectation(description: "runtime bridge opens named instances surface")
        let accountRootShown = expectation(description: "runtime bridge opens Account root")
        var accountRootRequestCount = 0
        var nativeName: String? = "Studio"
        let webView = WKWebView(
            frame: .zero,
            configuration: NativeBridgeConfiguration.make(
                instanceOrigin: instance,
                metadata: metadata,
                setOuterScrollLocked: { _, locked in
                    outerScrollRequests.append(locked)
                    return true
                },
                setAccountActionAvailable: { sourceWebView, available in
                    guard sourceWebView === primaryWebView else {
                        return false
                    }
                    accountActionRequests.append(available)
                    return true
                },
                historyDidChange: { sourceWebView in
                    guard sourceWebView === primaryWebView else {
                        return false
                    }
                    historyChangeRequests += 1
                    return true
                },
                showAccount: {
                    accountShown.fulfill()
                },
                showAccountRoot: {
                    accountRootRequestCount += 1
                    accountRootShown.fulfill()
                },
                showInstances: {
                    instancesShown.fulfill()
                },
                instanceName: { nativeName },
                instanceID: { "instance-1" },
                deviceID: { "device-1" }
            )
        )
        primaryWebView = webView
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe

        try await probe.loadHTML(
            """
            <!doctype html>
            <iframe id="child" srcdoc="<p>subframe</p>"></iframe>
            """,
            baseURL: instance.url,
            in: webView
        )

        let instanceResult = try await webView.callAsyncJavaScript(
            """
            const info = await window.avibeNative.call("app.info");
            await window.avibeNative.call(
              "viewport.setOuterScrollLocked",
              {locked: true}
            );
            await window.avibeNative.call(
              "app.setAccountActionAvailable",
              {available: true}
            );
            await window.avibeNative.call("navigation.historyChanged");
            let invalidHistory = null;
            try {
              await window.avibeNative.call(
                "navigation.historyChanged",
                {url: window.location.href}
              );
            } catch (error) {
              invalidHistory = error.code;
            }
            const legacyAccountResult = await window.avibeNative.call("app.showAccount");
            const invalidAccountArguments = [];
            for (const params of [
              {start: "instances"}, {start: "Account"}, {start: ""},
              {start: null}, {start: true}, {start: 1},
              {start: ["account"]}, {start: {page: "account"}},
              {page: "account"}, {start: "account", extra: true}
            ]) {
              try {
                await window.avibeNative.call("app.showAccount", params);
                invalidAccountArguments.push("accepted");
              } catch (error) {
                invalidAccountArguments.push(error.code);
              }
            }
            const accountRootResult = await window.avibeNative.call("app.showAccount", {start: "account"});
            let invalidInstances = null;
            try {
              await window.avibeNative.call("app.showInstances", {url: "https://example.com"});
            } catch (error) {
              invalidInstances = error.code;
            }
            const instancesResult = await window.avibeNative.call("app.showInstances");
            let unsupported = null;
            try {
              await window.avibeNative.call("app.instances");
            } catch (error) {
              unsupported = error.code;
            }
            return JSON.stringify({
              bridge: typeof window.avibeNative,
              contract: info.contract,
              platform: info.platform,
              shellVersion: info.shellVersion,
              accountPresentationCapability: info.capabilities.accountPresentation,
              instancePresentationCapability: info.capabilities.instancePresentation,
              instanceInfo: info.instance,
              deviceInfo: info.device,
              legacyAccountResult,
              accountRootResult,
              invalidAccountArguments,
              instancesResult,
              invalidInstances,
              appCapability: info.capabilities.app,
              keyboardResizesViewport: info.capabilities.keyboardResizesViewport,
              viewportCapability: info.capabilities.viewport,
              subframeBridge: typeof document.querySelector("#child").contentWindow.avibeNative,
              subframeTransport: await document.querySelector("#child").contentWindow.webkit
                .messageHandlers.avibeNative.postMessage({method: "app.info", params: {}}),
              invalidHistory,
              unsupported
            });
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        let instancePayload = try jsonObject(from: instanceResult)
        XCTAssertEqual(instancePayload["bridge"] as? String, "object")
        XCTAssertEqual(instancePayload["contract"] as? Int, 1)
        XCTAssertEqual(instancePayload["platform"] as? String, "ios")
        XCTAssertEqual(instancePayload["shellVersion"] as? String, "1.2.3 (45)")
        XCTAssertEqual(
            instancePayload["accountPresentationCapability"] as? Int,
            2
        )
        XCTAssertEqual(instancePayload["instancePresentationCapability"] as? Int, 1)
        XCTAssertEqual(
            instancePayload["instanceInfo"] as? [String: String],
            ["id": "instance-1", "name": "Studio"]
        )
        XCTAssertEqual(
            instancePayload["deviceInfo"] as? [String: String],
            ["id": "device-1"]
        )
        XCTAssertTrue(instancePayload["legacyAccountResult"] is NSNull)
        XCTAssertTrue(instancePayload["accountRootResult"] is NSNull)
        XCTAssertEqual(instancePayload["invalidAccountArguments"] as? [String],
                       Array(repeating: "invalid_argument", count: 10))
        XCTAssertTrue(instancePayload["instancesResult"] is NSNull)
        XCTAssertEqual(instancePayload["invalidInstances"] as? String, "invalid_argument")
        XCTAssertEqual(instancePayload["appCapability"] as? Int, 1)
        XCTAssertEqual(instancePayload["keyboardResizesViewport"] as? Int, 1)
        XCTAssertEqual(instancePayload["viewportCapability"] as? Int, 1)
        XCTAssertEqual(outerScrollRequests, [true])
        XCTAssertEqual(accountActionRequests, [true])
        XCTAssertEqual(historyChangeRequests, 1)
        XCTAssertEqual(instancePayload["subframeBridge"] as? String, "undefined")
        XCTAssertEqual(instancePayload["invalidHistory"] as? String, "invalid_argument")
        XCTAssertEqual(instancePayload["unsupported"] as? String, "unsupported")
        assertForbiddenReply(instancePayload["subframeTransport"])
        await fulfillment(of: [accountShown, accountRootShown, instancesShown], timeout: 2)
        XCTAssertEqual(accountRootRequestCount, 1)

        // The Runtime reads app.info on document load; no rename event or
        // caller-supplied identity is involved. Empty/missing names are safe.
        for (name, expected) in [("Renamed Studio" as String?, "Renamed Studio"), (nil, "Avibe"), (" \n", "Avibe")] {
            nativeName = name
            try await probe.loadHTML("<!doctype html><title>Reloaded</title>", baseURL: instance.url, in: webView)
            let info = try await webView.callAsyncJavaScript(
                "return JSON.stringify((await window.avibeNative.call('app.info')).instance);",
                arguments: [:], in: nil, contentWorld: .page
            )
            XCTAssertEqual(
                try jsonObject(from: info) as? [String: String],
                ["id": "instance-1", "name": expected]
            )
        }

        try await probe.loadHTML(
            "<!doctype html><title>External</title>",
            baseURL: URL(string: "https://example.com/")!,
            in: webView
        )
        let externalResult = try await webView.callAsyncJavaScript(
            """
            return JSON.stringify({
              bridge: typeof window.avibeNative,
              transport: await window.webkit.messageHandlers.avibeNative.postMessage({
                method: "app.info",
                params: {}
              })
            });
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        let externalPayload = try jsonObject(from: externalResult)
        XCTAssertEqual(externalPayload["bridge"] as? String, "undefined")
        assertForbiddenReply(externalPayload["transport"])

        let childWebView = WKWebView(
            frame: .zero,
            configuration: webView.configuration
        )
        let childProbe = FixtureDocumentLoadProbe()
        childWebView.navigationDelegate = childProbe
        try await childProbe.loadHTML(
            "<!doctype html><title>Child instance</title>",
            baseURL: instance.url,
            in: childWebView
        )
        let childResult = try await childWebView.callAsyncJavaScript(
            """
            const info = await window.avibeNative.call("app.info");
            await window.avibeNative.call(
              "viewport.setOuterScrollLocked",
              {locked: false}
            );
            let registration = null;
            try {
              await window.avibeNative.call(
                "app.setAccountActionAvailable",
                {available: true}
              );
            } catch (error) {
              registration = error.code;
            }
            let history = null;
            try {
              await window.avibeNative.call("navigation.historyChanged");
            } catch (error) {
              history = error.code;
            }
            return JSON.stringify({
              bridge: typeof window.avibeNative,
              keyboardResizesViewport: info.capabilities.keyboardResizesViewport,
              registration,
              history
            });
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        let childPayload = try jsonObject(from: childResult)
        XCTAssertEqual(childPayload["bridge"] as? String, "object")
        XCTAssertEqual(childPayload["keyboardResizesViewport"] as? Int, 1)
        XCTAssertEqual(childPayload["registration"] as? String, "forbidden")
        XCTAssertEqual(childPayload["history"] as? String, "forbidden")
        XCTAssertEqual(historyChangeRequests, 1)
        XCTAssertEqual(outerScrollRequests, [true, false])
        XCTAssertEqual(accountActionRequests, [true])
    }

    @MainActor
    func testPrimaryWebViewTraversesSPAHistoryWithTheInteractiveGestureEnabled() async throws {
        let server = try LocalHTTPServer { request in
            LocalHTTPResponse.html(
                """
                <!doctype html>
                <title>Workbench</title>
                <p>\(request.path)</p>
                """
            )
        }
        let baseURL = try await server.start()
        defer {
            server.stop()
        }
        let instanceOrigin = try XCTUnwrap(
            WebOrigin(url: baseURL, requiresHTTPS: false)
        )
        let controller = makeRuntimeController(instanceOrigin: instanceOrigin)
        let window = host(controller)
        defer {
            window.isHidden = true
        }
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Workbench", in: webView)

        _ = try await webView.evaluateJavaScript(
            """
            history.pushState({idx: 1}, "", "/inbox");
            history.pushState({idx: 2}, "", "/chat/ses_1");
            """
        )
        try await waitUntil {
            webView.allowsBackForwardNavigationGestures
                && webView.backForwardList.backItem?.url.path == "/inbox"
        }

        XCTAssertNotNil(webView.goBack())
        try await waitUntil {
            webView.url?.path == "/inbox"
        }
        XCTAssertEqual(webView.url?.path, "/inbox")
    }

    @MainActor
    func testPrimaryBackGestureAndForcedBackCannotEnterAuthenticationHistory() async throws {
        let instanceServer = try LocalHTTPServer { request in
            LocalHTTPResponse.html(
                """
                <!doctype html>
                <title>\(request.path == "/returned" ? "Instance returned" : "Instance start")</title>
                """
            )
        }
        let authServer = try LocalHTTPServer { _ in
            LocalHTTPResponse.html(
                "<!doctype html><title>Consent</title>"
            )
        }
        let instanceBaseURL = try await instanceServer.start()
        let authBaseURL = try await authServer.start()
        defer {
            instanceServer.stop()
            authServer.stop()
        }
        let instanceOrigin = try XCTUnwrap(
            WebOrigin(url: instanceBaseURL, requiresHTTPS: false)
        )
        let authOrigin = try XCTUnwrap(
            WebOrigin(url: authBaseURL, requiresHTTPS: false)
        )
        let policy = NavigationPolicy(
            instanceOrigins: [instanceOrigin],
            authenticationOrigins: [authOrigin]
        )
        let controller = makeRuntimeController(
            instanceOrigin: instanceOrigin,
            navigationPolicy: policy
        )
        let window = host(controller)
        defer {
            window.isHidden = true
        }
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Instance start", in: webView)
        webView.load(
            URLRequest(
                url: authBaseURL.appendingPathComponent("consent")
            )
        )
        try await waitForTitle("Consent", in: webView)
        webView.load(
            URLRequest(
                url: instanceBaseURL.appendingPathComponent("returned")
            )
        )
        try await waitForTitle("Instance returned", in: webView)
        try await waitUntil {
            WebOrigin(
                url: webView.backForwardList.backItem?.url
                    ?? URL(fileURLWithPath: "/"),
                requiresHTTPS: false
            ) == authOrigin
        }

        XCTAssertFalse(webView.allowsBackForwardNavigationGestures)
        XCTAssertNotNil(webView.goBack())
        // WebKit reports the back item's URL from `goBack()` until the App's
        // cancel reaches it, one round trip through the web content process
        // (a fixed 400 ms was too short on a loaded runner). A back that
        // committed would keep the authentication page, and this wait would
        // run out.
        try await waitUntil("The refused back returned to the instance") {
            webView.url.flatMap { WebOrigin(url: $0, requiresHTTPS: false) } == instanceOrigin
        }
        let returnedTitle = try await webView.evaluateJavaScript(
            "document.title"
        ) as? String
        XCTAssertEqual(
            returnedTitle,
            "Instance returned"
        )
        let remainingBackOrigin = webView.backForwardList.backItem.flatMap {
            WebOrigin(url: $0.url, requiresHTTPS: false)
        }
        XCTAssertEqual(remainingBackOrigin, authOrigin)
        XCTAssertFalse(webView.allowsBackForwardNavigationGestures)

        let returnedURL = try XCTUnwrap(webView.url)
        _ = try await webView.evaluateJavaScript(
            "history.pushState({idx: 3}, '', window.location.href)"
        )
        try await waitUntil {
            webView.allowsBackForwardNavigationGestures
                && WebOrigin(
                    url: webView.backForwardList.backItem?.url
                        ?? URL(fileURLWithPath: "/"),
                    requiresHTTPS: false
                ) == instanceOrigin
        }
        XCTAssertEqual(webView.url, returnedURL)
    }

    @MainActor
    private func screenEdgePanRecognizers(
        in rootView: UIView,
        includeSubviews: Bool
    ) -> [(view: UIView, recognizer: UIScreenEdgePanGestureRecognizer)] {
        var result: [(view: UIView, recognizer: UIScreenEdgePanGestureRecognizer)] = []
        func collect(from view: UIView) {
            for recognizer in view.gestureRecognizers ?? [] {
                if let edgePan = recognizer as? UIScreenEdgePanGestureRecognizer {
                    result.append((view, edgePan))
                }
            }
            if includeSubviews {
                for subview in view.subviews {
                    collect(from: subview)
                }
            }
        }
        collect(from: rootView)
        return result
    }

    @MainActor
    private func describeScreenEdgePanRecognizers(in webView: WKWebView) -> String {
        let all = screenEdgePanRecognizers(in: webView, includeSubviews: true)
        if all.isEmpty {
            return "none"
        }
        return all.map { entry in
            let owner = entry.view === webView
                ? "webView"
                : "subview(\(type(of: entry.view)))"
            return "\(owner):edges=\(entry.recognizer.edges.rawValue):enabled=\(entry.recognizer.isEnabled)"
        }.joined(separator: ", ")
    }

    @MainActor
    private func assertPrimaryLeftBackEnabledAndRightForwardDisabled(
        in webView: WKWebView,
        context: String,
        file: StaticString = #filePath,
        line: UInt = #line
    ) {
        let summary = describeScreenEdgePanRecognizers(in: webView)
        XCTAssertTrue(
            webView.allowsBackForwardNavigationGestures,
            "\(context): expected allowsBackForwardNavigationGestures == true (\(summary))",
            file: file,
            line: line
        )
        let direct = screenEdgePanRecognizers(in: webView, includeSubviews: false)
            .map(\.recognizer)
        let leftDirect = direct.filter { $0.edges == .left }
        let rightDirect = direct.filter { $0.edges == .right }
        XCTAssertFalse(
            leftDirect.isEmpty,
            "\(context): expected WebKit left-edge UIScreenEdgePanGestureRecognizer on webView (\(summary))",
            file: file,
            line: line
        )
        // On iOS 27.2 WebKit attaches two left-edge recognizers (the active edge
        // swipe and a disabled content-swipe recognizer), so require at least one
        // enabled left-edge recognizer rather than every one enabled.
        XCTAssertTrue(
            leftDirect.contains(where: \.isEnabled),
            "\(context): expected an enabled left-edge Back recognizer (\(summary))",
            file: file,
            line: line
        )
        // Fail loudly if WebKit stops attaching a right-edge UIScreenEdgePanGestureRecognizer
        // directly on WKWebView so any WebKit change is caught immediately.
        XCTAssertFalse(
            rightDirect.isEmpty,
            "\(context): expected WebKit right-edge UIScreenEdgePanGestureRecognizer on webView (\(summary))",
            file: file,
            line: line
        )
        XCTAssertTrue(
            rightDirect.allSatisfy { !$0.isEnabled },
            "\(context): expected every right-edge Forward recognizer on webView to be disabled (\(summary))",
            file: file,
            line: line
        )
        let allEnabledRight = screenEdgePanRecognizers(in: webView, includeSubviews: true)
            .map(\.recognizer)
            .filter { $0.edges == .right && $0.isEnabled }
        XCTAssertTrue(
            allEnabledRight.isEmpty,
            "\(context): found enabled right-edge recognizer in webView hierarchy (\(summary))",
            file: file,
            line: line
        )
    }

    @MainActor
    func testPrimaryBackGestureDisablesRightEdgeForwardAcrossHistoryAuthNewDocumentAndRestart() async throws {
        let instanceServer = try LocalHTTPServer { request in
            let title: String
            switch request.path {
            case "/returned":
                title = "Instance returned"
            case "/second":
                title = "Instance second"
            case "/third":
                title = "Instance third"
            default:
                title = "Instance start"
            }
            return LocalHTTPResponse.html(
                "<!doctype html><title>\(title)</title><p>\(request.path)</p>"
            )
        }
        let authServer = try LocalHTTPServer { _ in
            LocalHTTPResponse.html(
                "<!doctype html><title>Consent</title>"
            )
        }
        let instanceBaseURL = try await instanceServer.start()
        let authBaseURL = try await authServer.start()
        defer {
            instanceServer.stop()
            authServer.stop()
        }
        let instanceOrigin = try XCTUnwrap(
            WebOrigin(url: instanceBaseURL, requiresHTTPS: false)
        )
        let authOrigin = try XCTUnwrap(
            WebOrigin(url: authBaseURL, requiresHTTPS: false)
        )
        let policy = NavigationPolicy(
            instanceOrigins: [instanceOrigin],
            authenticationOrigins: [authOrigin]
        )
        let controller = makeRuntimeController(
            instanceOrigin: instanceOrigin,
            navigationPolicy: policy
        )
        let window = host(controller)
        defer {
            window.isHidden = true
        }
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Instance start", in: webView)
        XCTAssertFalse(webView.allowsBackForwardNavigationGestures)
        XCTAssertTrue(
            screenEdgePanRecognizers(in: webView, includeSubviews: true)
                .map(\.recognizer)
                .filter(\.isEnabled)
                .isEmpty
        )

        // 1. Eligible SPA back item, then Back so a live forward item exists.
        _ = try await webView.evaluateJavaScript(
            """
            history.pushState({idx: 1}, "", "/inbox");
            history.pushState({idx: 2}, "", "/chat/ses_1");
            """
        )
        try await waitUntil("SPA back item enabled gesture") {
            webView.allowsBackForwardNavigationGestures
                && webView.backForwardList.backItem?.url.path == "/inbox"
        }
        assertPrimaryLeftBackEnabledAndRightForwardDisabled(
            in: webView,
            context: "eligible SPA back item"
        )

        XCTAssertNotNil(webView.goBack())
        try await waitUntil("Back returned to /inbox with live forward item") {
            webView.url?.path == "/inbox"
                && webView.backForwardList.forwardItem?.url.path == "/chat/ses_1"
                && webView.backForwardList.backItem?.url.path == "/"
        }
        assertPrimaryLeftBackEnabledAndRightForwardDisabled(
            in: webView,
            context: "after Back with live forward item"
        )

        // 2. Blocked by authentication history and forced Back, then allowed again.
        webView.load(
            URLRequest(url: authBaseURL.appendingPathComponent("consent"))
        )
        try await waitForTitle("Consent", in: webView)
        webView.load(
            URLRequest(url: instanceBaseURL.appendingPathComponent("returned"))
        )
        try await waitForTitle("Instance returned", in: webView)
        try await waitUntil("Auth back item recorded") {
            WebOrigin(
                url: webView.backForwardList.backItem?.url
                    ?? URL(fileURLWithPath: "/"),
                requiresHTTPS: false
            ) == authOrigin
        }
        XCTAssertFalse(webView.allowsBackForwardNavigationGestures)
        XCTAssertNotNil(webView.goBack())
        try await waitUntil("Refused auth back returned to instance") {
            webView.url.flatMap { WebOrigin(url: $0, requiresHTTPS: false) } == instanceOrigin
        }
        XCTAssertFalse(webView.allowsBackForwardNavigationGestures)

        _ = try await webView.evaluateJavaScript(
            "history.pushState({idx: 3}, '', '/returned-topic')"
        )
        try await waitUntil("Gesture re-enabled after blocked auth back") {
            webView.allowsBackForwardNavigationGestures
                && webView.backForwardList.backItem?.url.path == "/returned"
        }
        assertPrimaryLeftBackEnabledAndRightForwardDisabled(
            in: webView,
            context: "re-enabled after blocked auth back"
        )
        XCTAssertNotNil(webView.goBack())
        try await waitUntil("Back worked after blocked auth back recovery") {
            webView.url?.path == "/returned"
        }

        // 3. New documents.
        webView.load(
            URLRequest(url: instanceBaseURL.appendingPathComponent("second"))
        )
        try await waitForTitle("Instance second", in: webView)
        try await waitUntil("New document /second enabled gesture") {
            webView.allowsBackForwardNavigationGestures
                && webView.backForwardList.backItem?.url.path == "/returned"
        }
        assertPrimaryLeftBackEnabledAndRightForwardDisabled(
            in: webView,
            context: "after new document /second"
        )

        webView.load(
            URLRequest(url: instanceBaseURL.appendingPathComponent("third"))
        )
        try await waitForTitle("Instance third", in: webView)
        try await waitUntil("New document /third kept gesture enabled") {
            webView.allowsBackForwardNavigationGestures
                && webView.backForwardList.backItem?.url.path == "/second"
        }
        assertPrimaryLeftBackEnabledAndRightForwardDisabled(
            in: webView,
            context: "after new document /third (true -> true)"
        )

        // 4. After a web content process restart.
        controller.webViewWebContentProcessDidTerminate(webView)
        try await waitForTitle("Instance start", in: webView)
        try await waitUntil("Restarted document kept eligible back item") {
            webView.allowsBackForwardNavigationGestures
                && webView.backForwardList.backItem?.url.path == "/third"
        }
        assertPrimaryLeftBackEnabledAndRightForwardDisabled(
            in: webView,
            context: "after web content process restart"
        )
        XCTAssertNotNil(webView.goBack())
        try await waitForTitle("Instance third", in: webView)
        try await waitUntil("Back after restart settled on /third") {
            webView.url?.path == "/third"
                && webView.backForwardList.backItem?.url.path == "/second"
                && webView.allowsBackForwardNavigationGestures
        }
        assertPrimaryLeftBackEnabledAndRightForwardDisabled(
            in: webView,
            context: "after Back following web content process restart"
        )
    }

    @MainActor
    func testWebKitAttachesEdgeRecognizersImmediatelyAndChildWindowKeepsBothOff() async throws {
        // Establish where and when WebKit attaches its back/forward recognizers on this SDK.
        let rawWebView = WKWebView(frame: CGRect(x: 0, y: 0, width: 390, height: 700))
        XCTAssertFalse(rawWebView.allowsBackForwardNavigationGestures)
        rawWebView.allowsBackForwardNavigationGestures = true
        let immediateSummary = describeScreenEdgePanRecognizers(in: rawWebView)
        let directImmediate = screenEdgePanRecognizers(in: rawWebView, includeSubviews: false)
            .map(\.recognizer)
        let immediateLeft = directImmediate.filter { $0.edges == .left }
        let immediateRight = directImmediate.filter { $0.edges == .right }
        print("[WEBKIT_GESTURE_PROBE] immediate=\(immediateSummary)")
        XCTAssertFalse(
            immediateLeft.isEmpty,
            "Expected immediate left-edge recognizer on WKWebView (\(immediateSummary))"
        )
        XCTAssertTrue(
            immediateLeft.contains(where: \.isEnabled),
            "Expected an enabled immediate left-edge recognizer (\(immediateSummary))"
        )
        XCTAssertFalse(
            immediateRight.isEmpty,
            "Expected immediate right-edge recognizer on WKWebView (\(immediateSummary))"
        )
        XCTAssertTrue(
            immediateRight.contains(where: \.isEnabled),
            "Expected an enabled immediate right-edge recognizer before shell disables it (\(immediateSummary))"
        )

        // Verify toggling false -> true attaches recognizers synchronously too.
        immediateRight.forEach { $0.isEnabled = false }
        rawWebView.allowsBackForwardNavigationGestures = false
        rawWebView.allowsBackForwardNavigationGestures = true
        let afterToggleSummary = describeScreenEdgePanRecognizers(in: rawWebView)
        let afterToggleRight = screenEdgePanRecognizers(in: rawWebView, includeSubviews: false)
            .map(\.recognizer)
            .filter { $0.edges == .right }
        print("[WEBKIT_GESTURE_PROBE] afterToggle=\(afterToggleSummary)")
        XCTAssertFalse(
            afterToggleRight.isEmpty,
            "Expected right-edge recognizer on WKWebView after false -> true toggle (\(afterToggleSummary))"
        )

        // Verify a child window keeps both recognizers off even with SPA history.
        let server = try LocalHTTPServer { request in
            switch request.path {
            case "/child":
                return LocalHTTPResponse.html("<!doctype html><title>Child</title>")
            default:
                return LocalHTTPResponse.html(
                    """
                    <!doctype html>
                    <title>Workbench</title>
                    <button id="open-child" onclick="window.open('/child', '_blank')">Open child</button>
                    """
                )
            }
        }
        let baseURL = try await server.start()
        defer {
            server.stop()
        }
        let instanceOrigin = try XCTUnwrap(
            WebOrigin(url: baseURL, requiresHTTPS: false)
        )
        let controller = makeRuntimeController(instanceOrigin: instanceOrigin)
        let window = host(controller)
        defer {
            window.isHidden = true
        }
        let primary = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Workbench", in: primary)

        _ = try await primary.evaluateJavaScript(
            "document.querySelector('#open-child').click()"
        )
        var popupNavigation: UINavigationController?
        try await waitUntil("Child popup presented") {
            popupNavigation = controller.presentedViewController as? UINavigationController
            return popupNavigation != nil
        }
        defer {
            popupNavigation?.dismiss(animated: false)
        }
        let popupController = try XCTUnwrap(popupNavigation?.topViewController)
        var childWebView: WKWebView?
        try await waitUntil("Child WebView mounted") {
            guard
                let popupView = popupController.viewIfLoaded,
                popupView.window != nil,
                let child = popupView.subviews.compactMap({ $0 as? WKWebView }).first
            else {
                return false
            }
            childWebView = child
            return true
        }
        let child = try XCTUnwrap(childWebView)
        try await waitForTitle("Child", in: child)
        _ = try await child.evaluateJavaScript(
            """
            history.pushState({idx: 1}, "", "/child-step-1");
            history.pushState({idx: 2}, "", "/child-step-2");
            """
        )
        try await waitUntil("Child history updated") {
            child.backForwardList.backItem?.url.path == "/child-step-1"
        }
        XCTAssertFalse(child.allowsBackForwardNavigationGestures)
        let childEnabledEdges = screenEdgePanRecognizers(in: child, includeSubviews: true)
            .map(\.recognizer)
            .filter(\.isEnabled)
        XCTAssertTrue(
            childEnabledEdges.isEmpty,
            "Child window must keep both edge gestures off (\(describeScreenEdgePanRecognizers(in: child)))"
        )
    }

    @MainActor
    func testAccountBridgeTransitionDoesNotRecreateReleasedRuntimeWebView() async throws {
        for (method, params) in [
            ("app.showAccount", "{}"),
            ("app.showAccount", #"{"start":"account"}"#),
            ("app.showInstances", "{}"),
        ] {
            try await exerciseReleasedRuntimeSurfaceCallback(method, params: params)
        }
    }

    @MainActor
    private func exerciseReleasedRuntimeSurfaceCallback(_ method: String, params: String) async throws {
        let accountShown = expectation(description: "runtime surface bridge requested")
        var accountRequestCount = 0
        var loadingStarted = 0
        var loadingFinished = 0
        var loadingFailed = 0
        var controller: WebViewController!
        let showSurface: () -> Void = {
            accountRequestCount += 1
            accountShown.fulfill()
            _ = controller.invalidateForAccountTransition()
        }
        controller = WebViewController(
            instanceOrigin: instance,
            websiteDataStore: .nonPersistent(),
            showAccount: showSurface,
            showAccountRoot: showSurface,
            showInstances: showSurface,
            didStartLoading: {
                loadingStarted += 1
            },
            didFinishLoading: {
                loadingFinished += 1
            },
            didFailLoading: {
                loadingFailed += 1
            }
        )
        let window = host(controller)
        defer {
            window.isHidden = true
        }
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe
        try await probe.loadHTML(
            """
            <!doctype html>
            <button id="account">Account</button>
            <script>
              document.querySelector('#account').addEventListener('click', () => {
                window.avibeNative.call('\(method)', \(params));
              });
            </script>
            """,
            baseURL: instance.url,
            in: webView
        )

        _ = try await webView.callAsyncJavaScript(
            "document.querySelector('#account').click()",
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        await fulfillment(of: [accountShown], timeout: 2)

        let lateBridgeResult = try await webView.callAsyncJavaScript(
            """
            const result = {};
            await window.avibeNative.call("\(method)", \(params));
            try {
              await window.avibeNative.call(
                "app.setAccountActionAvailable",
                {available: true}
              );
            } catch (error) {
              result.registration = error.code;
            }
            try {
              await window.avibeNative.call("navigation.historyChanged");
            } catch (error) {
              result.history = error.code;
            }
            return JSON.stringify(result);
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        let lateBridgePayload = try jsonObject(from: lateBridgeResult)
        XCTAssertEqual(lateBridgePayload["registration"] as? String, "forbidden")
        XCTAssertEqual(lateBridgePayload["history"] as? String, "forbidden")
        XCTAssertEqual(accountRequestCount, 1)

        let cancelled = NSError(
            domain: NSURLErrorDomain,
            code: NSURLErrorCancelled
        )
        controller.webView(
            webView,
            didStartProvisionalNavigation: nil
        )
        controller.webView(
            webView,
            didCommit: nil
        )
        controller.webView(
            webView,
            didFinish: nil
        )
        controller.webView(
            webView,
            didFailProvisionalNavigation: nil,
            withError: cancelled
        )
        controller.webView(
            webView,
            didFail: nil,
            withError: cancelled
        )
        controller.webViewWebContentProcessDidTerminate(webView)
        controller.webViewDidClose(webView)
        XCTAssertEqual(loadingStarted, 0)
        XCTAssertEqual(loadingFinished, 0)
        XCTAssertEqual(loadingFailed, 0)
    }

    @MainActor
    func testAccountCoversTheRuntimeUntilASwitchOrLogoutReleasesIt() async throws {
        let server = try LocalHTTPServer { request in
            switch (request.method, request.path) {
            case ("GET", "/api/config/auth"):
                return .json("{}")
            case ("GET", "/api/mobile/session"):
                return .json(
                    """
                    {
                      "account": {
                        "id": "account",
                        "email": "max@example.com"
                      },
                      "instances": [
                        {
                          "id": "instance",
                          "name": "Alice",
                          "host": "alice-app.avibe.bot",
                          "url": "https://alice-app.avibe.bot",
                          "relationship": "owner",
                          "owner_email": "max@example.com",
                          "available": true
                        },
                        {
                          "id": "instance-2",
                          "name": "Bob",
                          "host": "bob-app.avibe.bot",
                          "url": "https://bob-app.avibe.bot",
                          "relationship": "owner",
                          "owner_email": "max@example.com",
                          "available": true
                        }
                      ]
                    }
                    """
                )
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        addTeardownBlock {
            server.stop()
        }
        let suiteName = "NavigationPolicyTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        addTeardownBlock {
            defaults.removePersistentDomain(forName: suiteName)
        }

        // The launch store, and the fresh store sign-out rotates to.
        let storeCleanups = [NamedDataStoreCleanup(), NamedDataStoreCleanup()]
        addTeardownBlock {
            for storeCleanup in storeCleanups {
                _ = await storeCleanup.remove()
            }
        }

        try await exerciseAppModelAccountTransition(
            defaults: defaults,
            controlPlaneURL: baseURL,
            storeCleanups: storeCleanups,
            requests: server.requests
        )
        // Nothing of ours holds the launch store or the one sign-out
        // rotated to: the App was released, and no page uses either. That
        // WebKit itself may still hold one for a while is no failure of the
        // App, which never needs a store removed at once (its sweep keeps a
        // store listed until WebKit drops it), so such a store is left to
        // later removals (`FixtureStoreRemoval`).
        for storeCleanup in storeCleanups {
            let removalError = await storeCleanup.remove()
            XCTAssertNil(removalError)
        }
    }

    @MainActor
    func testInvalidatedRuntimeCancelsAccountFallbackWork() async throws {
        var visibility: [Bool] = []
        let controller = WebViewController(
            instanceOrigin: instance,
            websiteDataStore: .nonPersistent(),
            accountFallbackVisibilityChanged: {
                visibility.append($0)
            },
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        let window = host(controller)
        defer {
            window.isHidden = true
        }
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe
        try await probe.loadHTML(
            "<!doctype html><title>Workbench</title>",
            baseURL: instance.url,
            in: webView
        )

        controller.webView(webView, didFinish: nil)
        _ = controller.invalidateForAccountTransition()
        try await Task.sleep(for: .milliseconds(500))

        XCTAssertFalse(visibility.contains(true))
    }

    @MainActor
    func testInvalidatedRuntimeIgnoresRealLateWebKitUIDelegateCallbacks() async throws {
        let controller = WebViewController(
            instanceOrigin: instance,
            websiteDataStore: .nonPersistent(),
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        let window = host(controller)
        defer {
            window.isHidden = true
        }
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        _ = controller.invalidateForAccountTransition()

        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe
        webView.uiDelegate = controller
        try await probe.loadHTML(
            """
            <!doctype html>
            <button id="callbacks" onclick="runCallbacks()">Run</button>
            <script>
              function runCallbacks() {
                alert("late");
                confirm("late");
                prompt("late", "default");
                window.open("about:blank", "_blank");
              }
            </script>
            """,
            baseURL: instance.url,
            in: webView
        )

        _ = try await webView.callAsyncJavaScript(
            "document.querySelector('#callbacks').click()",
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
    }

    @MainActor
    func testTrackedAttachmentReportsRealBytesAndExportReadinessWithoutPath() async throws {
        let attempt = "0123456789abcdef0123456789abcdef"
        let headersSent = FixtureEvent(description: "attachment prefix delivered")
        let release = DispatchSemaphore(value: 0)
        let bodyCount = 256 * 1024
        let server = try LocalHTTPServer { request in
            if request.path == "/api/media/sample",
               request.queryItems.contains(URLQueryItem(name: "avibe_attempt", value: attempt)) {
                return LocalHTTPResponse(
                    status: 200,
                    headers: [
                        ("Content-Type", "application/octet-stream"),
                        ("Content-Disposition", "attachment; filename=\"sample.bin\""),
                    ],
                    body: Data(repeating: 0x41, count: bodyCount),
                    headersSentEvent: headersSent,
                    bodyRelease: release
                )
            }
            return .html("""
                <!doctype html><title>Attachment fixture</title>
                <a id="download" download href="/api/media/sample?download=1&amp;avibe_attempt=\(attempt)">Download</a>
                <script>
                  window.__avibeOwnsAttachmentAttempt = id => id === '\(attempt)';
                  window.reports = [];
                  window.addEventListener('avibe:attachment-progress', e => window.reports.push(e.detail));
                </script>
                """)
        }
        let base = try await server.start()
        defer { release.signal(); server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: base, requiresHTTPS: false))
        let controller = makeRuntimeController(instanceOrigin: origin)
        let window = host(controller)
        defer {
            window.isHidden = true
            _ = controller.invalidateForAccountTransition()
        }
        let webView = try XCTUnwrap(controller.view.subviews.compactMap { $0 as? WKWebView }.first)
        let probe = NavigationResponseProbe()
        webView.navigationDelegate = probe
        webView.load(URLRequest(url: base))
        await fulfillment(of: [probe.finishedExpectation], timeout: 30)
        // Production admits only HTTPS. Let this loopback fixture create a real
        // WKDownload, then exercise the production action/delegate callbacks.
        probe.downloadFixture = controller
        _ = try await webView.evaluateJavaScript("document.querySelector('#download').click()")
        await fulfillment(of: [headersSent.expectation], timeout: 15)
        try await waitUntil("WKDownload read exactly the 64 KiB server prefix") {
            let value = try? await webView.evaluateJavaScript("""
                reports.some(r => r.id === '\(attempt)' && r.kind === 'progress'
                  && r.received === 65536 && r.total === \(bodyCount))
                """)
            return (value as? Bool) == true
        }
        release.signal()
        try await waitUntil("WKDownload completed its temporary export without reporting a save location") {
            let value = try? await webView.evaluateJavaScript("""
                reports.some(r => r.id === '\(attempt)' && r.kind === 'exportReady'
                  && Object.keys(r).sort().join(',') === 'id,kind')
                  && !reports.some(r => r.kind === 'saved')
                """)
            return (value as? Bool) == true
        }
    }

    @MainActor
    func testInvalidatedRuntimeCancelsDownloadsAndRemovesTemporaryDestinations() async throws {
        let headersSent = FixtureEvent(
            description: "download response prefix sent"
        )
        let releaseBody = DispatchSemaphore(value: 0)
        let server = try LocalHTTPServer { request in
            if request.path != "/account-export.txt" {
                return .html(
                    "<!doctype html><title>Download fixture</title>"
                )
            }
            return LocalHTTPResponse(
                status: 200,
                headers: [
                    ("Content-Type", "application/octet-stream"),
                    (
                        "Content-Disposition",
                        "attachment; filename=\"account-export.txt\""
                    ),
                ],
                body: Data(repeating: 0x41, count: 1_048_576),
                headersSentEvent: headersSent,
                bodyRelease: releaseBody
            )
        }
        let baseURL = try await server.start()
        defer {
            releaseBody.signal()
            server.stop()
        }
        let instanceOrigin = try XCTUnwrap(
            WebOrigin(url: baseURL, requiresHTTPS: false)
        )
        let controller = makeRuntimeController(instanceOrigin: instanceOrigin)
        let window = host(controller)
        defer {
            window.isHidden = true
        }
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        let responseProbe = NavigationResponseProbe()
        webView.navigationDelegate = responseProbe
        webView.load(URLRequest(url: baseURL))
        await fulfillment(
            of: [responseProbe.finishedExpectation],
            timeout: 30
        )
        let navigationResponse = try XCTUnwrap(
            responseProbe.navigationResponse
        )
        webView.navigationDelegate = controller
        let directoriesBeforeDownload = temporaryDownloadDirectories()
        // The controller takes the download inside WebKit's start callback, as
        // `beginDownload` does in production. WebKit asks for a destination in
        // a later message; a delegate registered after an `await` can miss it,
        // and a download with no delegate gets no destination and is cancelled.
        let download = await withCheckedContinuation { continuation in
            webView.startDownload(
                using: URLRequest(
                    url: baseURL.appending(path: "account-export.txt")
                )
            ) { download in
                controller.webView(
                    webView,
                    navigationResponse: navigationResponse,
                    didBecome: download
                )
                continuation.resume(returning: download)
            }
        }
        await fulfillment(
            of: [headersSent.expectation],
            timeout: 30
        )
        var createdDirectories: Set<URL> = []
        try await waitUntil(
            "A temporary download directory exists",
            timeout: .seconds(30)
        ) {
            createdDirectories =
                self.temporaryDownloadDirectories().subtracting(
                    directoriesBeforeDownload
                )
            return !createdDirectories.isEmpty
        }

        _ = controller.invalidateForAccountTransition()
        releaseBody.signal()
        try await waitUntil(
            "Every temporary download directory is removed",
            timeout: .seconds(30)
        ) {
            createdDirectories.allSatisfy {
                !FileManager.default.fileExists(atPath: $0.path)
            }
        }
        controller.downloadDidFinish(download)
        controller.download(
            download,
            didFailWithError: URLError(.cancelled),
            resumeData: nil
        )
        XCTAssertNil(controller.presentedViewController)
    }

    @MainActor
    func testAccountFallbackTracksRegistrationAndPrimaryNavigationLifecycle() async throws {
        var visibility: [Bool] = []
        let controller = WebViewController(
            instanceOrigin: instance,
            websiteDataStore: .nonPersistent(),
            accountFallbackVisibilityChanged: {
                visibility.append($0)
            },
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        let window = host(controller)
        defer {
            window.isHidden = true
        }
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        webView.stopLoading()
        webView.loadHTMLString(
            """
            <!doctype html>
            <meta name="viewport" content="width=device-width">
            <style>
              * { box-sizing: border-box; }
              body {
                margin: 0;
                color: #111827;
                background: #ffffff;
                font: 15px -apple-system, sans-serif;
              }
              header {
                height: 56px;
                display: flex;
                align-items: center;
                gap: 12px;
                padding: 0 16px;
                border-bottom: 1px solid #dfe3eb;
                background: #f4f6fb;
              }
              .avatar {
                width: 28px;
                height: 28px;
                display: grid;
                place-items: center;
                margin-left: auto;
                border: 1px solid rgba(8, 145, 178, 0.35);
                border-radius: 50%;
                color: #0891b2;
                background: rgba(8, 145, 178, 0.08);
                font-size: 11px;
                font-weight: 600;
              }
              main { padding: 24px 16px; }
            </style>
            <title>Current Workbench</title>
            <header>
              <strong>Avibe</strong>
              <span>Chat</span>
              <span class="avatar">M</span>
            </header>
            <main>Current Workbench account action</main>
            """,
            baseURL: instance.url
        )
        try await waitForTitle("Current Workbench", in: webView)
        _ = try await webView.callAsyncJavaScript(
            """
            await window.avibeNative.call(
              "app.setAccountActionAvailable",
              {available: true}
            );
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        visibility.removeAll()
        try await Task.sleep(for: .milliseconds(500))
        XCTAssertFalse(visibility.contains(true))
        let attachment = XCTAttachment(
            data: try XCTUnwrap(snapshot(of: controller.view).pngData()),
            uniformTypeIdentifier: "public.png"
        )
        attachment.name = "current-runtime-native-fallback-hidden"
        attachment.lifetime = .keepAlways
        add(attachment)

        _ = try await webView.callAsyncJavaScript(
            """
            await window.avibeNative.call(
              "app.setAccountActionAvailable",
              {available: false}
            );
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        visibility.removeAll()
        try await waitUntil {
            visibility.last == true
        }

        _ = try await webView.callAsyncJavaScript(
            """
            await window.avibeNative.call(
              "app.setAccountActionAvailable",
              {available: true}
            );
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        visibility.removeAll()
        controller.webView(
            webView,
            didStartProvisionalNavigation: nil
        )
        _ = try await webView.callAsyncJavaScript(
            """
            await window.avibeNative.call(
              "app.setAccountActionAvailable",
              {available: false}
            );
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        try await Task.sleep(for: .milliseconds(500))
        XCTAssertFalse(visibility.contains(true))

        webView.loadHTMLString(
            "<!doctype html><title>Legacy Workbench</title>",
            baseURL: instance.url
        )
        try await waitForTitle("Legacy Workbench", in: webView)
        try await waitUntil {
            visibility.last == true
        }

        let child = WKWebView(
            frame: .zero,
            configuration: webView.configuration
        )
        let childProbe = FixtureDocumentLoadProbe()
        child.navigationDelegate = childProbe
        try await childProbe.loadHTML(
            "<!doctype html><title>Child</title>",
            baseURL: instance.url,
            in: child
        )
        let childResult = try await child.callAsyncJavaScript(
            """
            try {
              await window.avibeNative.call(
                "app.setAccountActionAvailable",
                {available: true}
              );
              return "allowed";
            } catch (error) {
              return error.code;
            }
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        XCTAssertEqual(childResult as? String, "forbidden")
        XCTAssertFalse(child.allowsBackForwardNavigationGestures)
    }

    @MainActor
    func testNavigatorShareIsAvailableInTheSimulatorWebView() async throws {
        let webView = WKWebView(frame: .zero)
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe

        try await probe.loadHTML(
            "<!doctype html><title>Capability probe</title>",
            baseURL: instance.url,
            in: webView
        )

        let result = try await webView.evaluateJavaScript(
            """
            JSON.stringify({
              secureContext: window.isSecureContext,
              navigatorShare: typeof navigator.share
            })
            """
        )
        let output = result as? String
        print("AVIBE_CAPABILITY navigator.share=\(output ?? "unavailable")")
        XCTAssertEqual(
            output,
            #"{"secureContext":true,"navigatorShare":"function"}"#
        )
    }

    private func jsonObject(from value: Any?) throws -> [String: Any] {
        let string = try XCTUnwrap(value as? String)
        let data = try XCTUnwrap(string.data(using: .utf8))
        return try XCTUnwrap(
            JSONSerialization.jsonObject(with: data) as? [String: Any]
        )
    }

    private func temporaryDownloadDirectories() -> Set<URL> {
        let temporaryDirectory = FileManager.default.temporaryDirectory
        let contents = (
            try? FileManager.default.contentsOfDirectory(
                at: temporaryDirectory,
                includingPropertiesForKeys: nil
            )
        ) ?? []
        return Set(
            contents.filter {
                $0.lastPathComponent.hasPrefix("Avibe-")
            }
        )
    }

    @MainActor
    private func exerciseAppModelAccountTransition(
        defaults: UserDefaults,
        controlPlaneURL: URL,
        storeCleanups: [NamedDataStoreCleanup],
        requests: FixtureRequestLog
    ) async throws {
        // Its account transport's page may take a web content launch: the
        // App's clock that allows for it, and waits bounded to match.
        var appModel: AppModel? = makeTestAppModel(
            defaults: defaults,
            controlPlane: MobileControlPlaneConfiguration(
                testBaseURL: controlPlaneURL
            ),
            runtimeOpenTiming: WebKitReadiness.LaunchTolerantTiming()
        )
        storeCleanups[0].identifier = try XCTUnwrap(
            appModel?.websiteDataStore.identifier
        )
        storeCleanups[0].own(app: try XCTUnwrap(appModel))
        try await exerciseRuntimeAccountTransition(
            appModel: try XCTUnwrap(appModel),
            storeCleanups: storeCleanups,
            requests: requests
        )
        appModel = nil
        try? await Task.sleep(for: .milliseconds(100))
    }

    @MainActor
    private func exerciseRuntimeAccountTransition(
        appModel: AppModel,
        storeCleanups: [NamedDataStoreCleanup],
        requests: FixtureRequestLog
    ) async throws {
        try await waitForSignedInInstances(
            appModel, accountID: "account", instanceIDs: ["instance", "instance-2"],
            requests: requests, budget: WebKitReadiness.launchedTransportOperation
        )
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance")

        guard case .browser(let runtime) = appModel.route else {
            XCTFail("Selecting an instance did not open the runtime.")
            return
        }
        var receivedShowAccount = false
        let (controller, webView, window) = try await openRuntimeDocument(
            for: runtime,
            origin: instance,
            in: appModel,
            onShowAccount: { receivedShowAccount = true }
        )
        defer {
            window.rootViewController = nil
            window.isHidden = true
        }

        // Account covers the runtime and leaves its document as it was.
        _ = try await webView.callAsyncJavaScript(
            """
            window.avibeRuntimeState = "kept";
            document.querySelector('#account').click();
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        try await waitUntil(diagnostic: {
            let termination = appModel.lastRuntimeOpenTermination.map { "\($0.attemptID):\($0.reason)" } ?? "none"
            return "native showAccount=\(receivedShowAccount), route=\(appModel.route), last termination=\(termination)"
        }) {
            appModel.route == .accountOverBrowser(runtime)
        }
        XCTAssertNotNil(webView.superview)
        appModel.showAccount()
        XCTAssertEqual(appModel.route, .accountOverBrowser(runtime))

        XCTAssertTrue(appModel.returnToRuntime())
        XCTAssertEqual(appModel.route, .browser(runtime))
        XCTAssertFalse(appModel.returnToRuntime())
        let returnedState = try await webView.callAsyncJavaScript(
            """
            await window.avibeNative.call(
              "app.setAccountActionAvailable",
              {available: true}
            );
            return window.avibeRuntimeState;
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        XCTAssertEqual(returnedState as? String, "kept")
        XCTAssertNotNil(webView.superview)
        let runtimeIdentity = appModel.runtimeIdentity

        // Switching instance from that account page releases the runtime.
        appModel.showAccount()
        XCTAssertEqual(appModel.route, .accountOverBrowser(runtime))
        _ = try appModel.mobileSessionCoordinator.selectInstance(
            id: "instance-2"
        )
        guard case .browser(let switched) = appModel.route else {
            XCTFail("Switching instance did not open the new runtime.")
            return
        }
        XCTAssertEqual(switched.instance.id, "instance-2")
        XCTAssertEqual(appModel.runtimeIdentity, runtimeIdentity + 1)
        XCTAssertNil(webView.superview)

        let lateBridgeResult = try await webView.callAsyncJavaScript(
            """
            const result = {};
            await window.avibeNative.call("app.showAccount");
            try {
              await window.avibeNative.call(
                "app.setAccountActionAvailable",
                {available: true}
              );
            } catch (error) {
              result.registration = error.code;
            }
            try {
              await window.avibeNative.call("navigation.historyChanged");
            } catch (error) {
              result.history = error.code;
            }
            return JSON.stringify(result);
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        let lateBridgePayload = try jsonObject(from: lateBridgeResult)
        XCTAssertEqual(lateBridgePayload["registration"] as? String, "forbidden")
        XCTAssertEqual(lateBridgePayload["history"] as? String, "forbidden")
        XCTAssertEqual(appModel.route, .browser(switched))

        controller.webView(
            webView,
            didStartProvisionalNavigation: nil
        )
        controller.webView(
            webView,
            didCommit: nil
        )
        controller.webView(
            webView,
            didFinish: nil
        )
        controller.webViewWebContentProcessDidTerminate(webView)
        controller.webViewDidClose(webView)

        // Signing out from the account page over a runtime releases it too.
        let switchedOrigin = try XCTUnwrap(
            WebOrigin(url: switched.instance.url)
        )
        let (_, switchedWebView, switchedWindow) = try await openRuntimeDocument(
            for: switched,
            origin: switchedOrigin,
            in: appModel
        )
        defer {
            switchedWindow.rootViewController = nil
            switchedWindow.isHidden = true
        }
        appModel.showAccount()
        XCTAssertEqual(appModel.route, .accountOverBrowser(switched))

        let signedOut = try await appModel.mobileSessionCoordinator.logout()
        storeCleanups[1].identifier = appModel.websiteDataStore.identifier
        storeCleanups[1].own(app: appModel)
        XCTAssertEqual(signedOut, .signedOut)
        XCTAssertEqual(appModel.route, .onboarding(.account))
        XCTAssertNil(switchedWebView.superview)
        XCTAssertFalse(appModel.returnToRuntime())
        appModel.mobileSessionCoordinator.deactivateAccountSurface()
    }

    @MainActor
    private func openRuntimeDocument(
        for runtime: MobileRuntimeContext,
        origin: WebOrigin,
        in appModel: AppModel,
        onShowAccount: @escaping () -> Void = {}
    ) async throws -> (WebViewController, WKWebView, UIWindow) {
        let controller = WebViewController(
            instanceOrigin: origin,
            websiteDataStore: appModel.runtimeWebsiteDataStore,
            showAccount: {
                onShowAccount()
                appModel.showAccount()
            },
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        appModel.registerRuntimeController(controller, for: runtime)
        let window = host(controller)
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe
        try await probe.loadHTML(
            """
            <!doctype html>
            <button id="account" onclick="window.avibeNative.call('app.showAccount')">
              Account
            </button>
            """,
            baseURL: origin.url,
            in: webView
        )
        return (controller, webView, window)
    }

    private func assertForbiddenReply(
        _ value: Any?,
        file: StaticString = #filePath,
        line: UInt = #line
    ) {
        let reply = value as? [String: Any]
        XCTAssertEqual(reply?["ok"] as? Bool, false, file: file, line: line)
        let error = reply?["error"] as? [String: Any]
        XCTAssertEqual(error?["code"] as? String, "forbidden", file: file, line: line)
    }

    @MainActor
    private func makeTestAppModel(
        defaults: UserDefaults,
        controlPlane: MobileControlPlaneConfiguration,
        pushOpenedNow: @escaping () -> Date = Date.init,
        healthSync: HealthSyncCoordinator? = nil,
        runtimeOpenTiming: (any RuntimeOpenTiming)? = nil
    ) -> AppModel {
        let scheduleDirectory = FileManager.default.temporaryDirectory
            .appendingPathComponent("I3Fixture.\(UUID().uuidString)", isDirectory: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: scheduleDirectory) }
        let scheduleStore = FileSystemSystemScheduleStore(
            fileURL: scheduleDirectory.appendingPathComponent("ledger.json")
        )
        return AppModel(
            defaults: defaults,
            controlPlane: controlPlane,
            pushKeychain: InMemoryPushKeychainStore(),
            pushGenerationStore: InMemoryPushGenerationStore(),
            pushInstallationMarker: InMemoryPushInstallationMarkerStore(),
            pushNotificationCenter: NavigationTestPushNotificationCenter(),
            pushOpenedNow: pushOpenedNow,
            // Never the test host's own badge.
            systemScheduleStore: scheduleStore,
            runtimeOpenTiming: runtimeOpenTiming,
            badgeCenter: NavigationTestBadgeCenter(),
            healthSync: healthSync
        )
    }

    @MainActor
    private func makePushTapAppModel(
        pushOpenedNow: @escaping () -> Date = Date.init,
        sessionResponse: LocalHTTPResponse? = nil,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async throws -> AppModel {
        let (appModel, requests) = try await makeFixtureAppModel(
            pushOpenedNow: pushOpenedNow,
            sessionResponse: sessionResponse
        )
        try await waitForSignedInInstances(
            appModel, requests: requests, file: file, line: line
        )
        return appModel
    }

    /// The selection the App keeps for instance-1 of `account-1`.
    private static let instanceOneSelection =
        #"{"accountID":"account-1","instanceID":"instance-1","url":"https://instance-one.example"}"#

    /// An `AppModel` on a local control plane whose session lists
    /// `account-1` with instances one and two, returned before its
    /// bootstrap settles. `storedSelection` launches it with that stored
    /// selection; `whenTheAppExists` runs right after it is made.
    @MainActor
    private func makeFixtureAppModel(
        pushOpenedNow: @escaping () -> Date = Date.init,
        sessionResponse: LocalHTTPResponse? = nil,
        instanceOneAvailable: Bool = true,
        storedSelection: String? = nil,
        heldSessionReads: HeldSessionReads? = nil,
        healthSync: HealthSyncCoordinator? = nil,
        whenTheAppExists: @MainActor (AppModel) async throws -> Void = { _ in }
    ) async throws -> (AppModel, FixtureRequestLog) {
        let server = try LocalHTTPServer { request in
            switch (request.method, request.path) {
            case ("GET", "/api/config/auth"):
                return .json("{}")
            case ("GET", "/api/mobile/session"):
                let read = heldSessionReads?.count.next() ?? 1
                let response = sessionResponse ?? .json(
                    """
                    {
                      "account": {
                        "id": "account-1",
                        "email": "max@example.com"
                      },
                      "instances": [
                        {
                          "id": "instance-1",
                          "name": "One",
                          "host": "instance-one.example",
                          "url": "https://instance-one.example",
                          "relationship": "owner",
                          "owner_email": "max@example.com",
                          "available": \(instanceOneAvailable)
                        },
                        {
                          "id": "instance-2",
                          "name": "Two",
                          "host": "instance-two.example",
                          "url": "https://instance-two.example",
                          "relationship": "owner",
                          "owner_email": "max@example.com",
                          "available": true
                        }
                      ]
                    }
                    """
                )
                guard let heldSessionReads, read > 1 else {
                    return response
                }
                // The server sends the first 64 KiB at once and holds the
                // rest: pad the JSON past that so the read really waits.
                var body = response.body
                body.append(Data(repeating: UInt8(ascii: " "), count: 70_000))
                return LocalHTTPResponse(
                    status: response.status,
                    headers: response.headers,
                    body: body,
                    bodyRelease: heldSessionReads.release
                )
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        addTeardownBlock {
            server.stop()
        }
        let suiteName = "NavigationPolicyTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        addTeardownBlock {
            defaults.removePersistentDomain(forName: suiteName)
        }
        if let storedSelection {
            defaults.set(
                Data(storedSelection.utf8),
                forKey: "avibe.mobile.selection"
            )
        }
        let appModel = makeTestAppModel(
            defaults: defaults,
            controlPlane: MobileControlPlaneConfiguration(
                testBaseURL: baseURL
            ),
            pushOpenedNow: pushOpenedNow,
            healthSync: healthSync
        )
        let storeCleanup = NamedDataStoreCleanup()
        storeCleanup.identifier = appModel.websiteDataStore.identifier
        storeCleanup.own(app: appModel)
        addTeardownBlock { @MainActor [weak appModel, self] in
            appModel?.showInstancePicker()
            appModel?.mobileSessionCoordinator.deactivateAccountSurface()
            print("[iOS fixture] stage=push App views invalidated before store removal")
            let error = await storeCleanup.remove()
            XCTAssertNil(error, "Push fixture named-store cleanup failed")
            server.requests.attach(to: self, name: "push App bootstrap requests")
        }
        try await whenTheAppExists(appModel)
        return (appModel, server.requests)
    }

    /// A settled picker is not enough: bootstrap errors also land there.
    @MainActor
    private func waitForSignedInInstances(
        _ appModel: AppModel,
        accountID: String = "account-1",
        instanceIDs: Set<String> = ["instance-1", "instance-2"],
        requests: FixtureRequestLog,
        budget: Duration = WebKitReadiness.standardTransportOperation,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async throws {
        try await WebKitReadiness.waitForSignedInFixture(
            appModel, accountID: accountID, instanceIDs: instanceIDs, requests: requests,
            budget: budget, file: file, line: line
        )
    }

    @MainActor
    private func waitForPushRuntime(
        _ appModel: AppModel,
        instanceID: String
    ) async throws -> MobileRuntimeContext {
        try await waitUntil {
            guard case .browser(let runtime) = appModel.route else {
                return false
            }
            return runtime.instance.id == instanceID
        }
        guard case .browser(let runtime) = appModel.route else {
            throw TestWaitError.timedOut
        }
        return runtime
    }

    @MainActor
    private func makePushRuntimeController(
        appModel: AppModel,
        runtime: MobileRuntimeContext,
        origin: WebOrigin,
        pushOpenedAck: @escaping (String, WebOrigin) -> Bool
    ) throws -> (WebViewController, WKWebView, UIWindow) {
        let controller = WebViewController(
            instanceOrigin: origin,
            websiteDataStore: appModel.runtimeWebsiteDataStore,
            pushOpenedAck: pushOpenedAck,
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        appModel.registerRuntimeController(controller, for: runtime)
        let window = host(controller)
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        return (controller, webView, window)
    }

    @MainActor
    private func makeRuntimeController(
        instanceOrigin: WebOrigin? = nil,
        navigationPolicy: NavigationPolicy? = nil
    ) -> WebViewController {
        WebViewController(
            instanceOrigin: instanceOrigin ?? instance,
            websiteDataStore: .nonPersistent(),
            navigationPolicy: navigationPolicy,
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
    }

    @MainActor
    private func mobileOnboardingController(
        in controller: UIViewController
    ) -> MobileOnboardingViewController? {
        if let onboarding = controller as? MobileOnboardingViewController {
            return onboarding
        }
        if let presented = controller.presentedViewController,
           let onboarding = mobileOnboardingController(in: presented) {
            return onboarding
        }
        for child in controller.children {
            if let onboarding = mobileOnboardingController(in: child) {
                return onboarding
            }
        }
        return nil
    }
    @MainActor
    private func host(_ controller: UIViewController) -> UIWindow {
        let window = UIWindow(
            frame: CGRect(x: 0, y: 0, width: 390, height: 700)
        )
        window.rootViewController = controller
        window.makeKeyAndVisible()
        controller.loadViewIfNeeded()
        controller.view.frame = window.bounds
        controller.view.layoutIfNeeded()
        return window
    }

    @MainActor
    private func waitForTitle(
        _ title: String,
        in webView: WKWebView,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async throws {
        try await WebKitReadiness.waitForDocument(
            in: webView,
            file: file,
            line: line
        )
        try await waitUntil("The title \(title)", file: file, line: line) {
            let value = try? await webView.evaluateJavaScript("document.title")
            return value as? String == title
        }
    }

    /// Polls `condition` until it holds. A timeout is reported at the caller's
    /// line with `description`, so a failure names the wait that expired rather
    /// than this helper.
    @MainActor
    private func waitUntil(
        _ description: String = "Condition",
        timeout: Duration = .seconds(20),
        file: StaticString = #filePath,
        line: UInt = #line,
        condition: @escaping @MainActor () async -> Bool
    ) async throws {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        while clock.now < deadline {
            if await condition() {
                return
            }
            // Use libdispatch's main-queue timer rather than Task.sleep, which
            // has fired 100–392 s late on CI simulators (see WebKitReadiness).
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(50)) {
                    continuation.resume()
                }
            }
            try Task.checkCancellation()
        }
        XCTFail(
            "\(description) did not become true within \(timeout).",
            file: file,
            line: line
        )
        throw TestWaitError.timedOut
    }

    @MainActor
    private func snapshot(of view: UIView) -> UIImage {
        let format = UIGraphicsImageRendererFormat()
        format.scale = 1
        let renderer = UIGraphicsImageRenderer(
            bounds: view.bounds,
            format: format
        )
        return renderer.image { _ in
            view.drawHierarchy(in: view.bounds, afterScreenUpdates: true)
        }
    }

    @MainActor
    private func assertVerticalConstraints(
        _ constraints: [NSLayoutConstraint],
        webView: WKWebView,
        top topOwner: AnyObject,
        bottom bottomOwner: AnyObject,
        file: StaticString = #filePath,
        line: UInt = #line
    ) {
        for (attribute, owner) in [(NSLayoutConstraint.Attribute.top, topOwner), (.bottom, bottomOwner)] {
            let pinned = constraints.contains { constraint in
                constraint.firstItem === webView
                    && constraint.firstAttribute == attribute
                    && constraint.secondItem === owner
                    && constraint.secondAttribute == attribute
            }
            XCTAssertTrue(pinned, "\(attribute.rawValue)", file: file, line: line)
        }
    }

    @MainActor
    private func top(of view: UIView, in window: UIWindow) -> CGFloat {
        window.layoutIfNeeded()
        return view.convert(view.bounds, to: window).minY
    }

    @MainActor
    private func bottom(of view: UIView, in window: UIWindow) -> CGFloat {
        window.layoutIfNeeded()
        return view.convert(view.bounds, to: window).maxY
    }

    @MainActor
    private func postKeyboardFrame(
        _ frame: CGRect,
        in window: UIWindow,
        notification: Notification.Name =
            UIResponder.keyboardWillChangeFrameNotification
    ) {
        postKeyboardNotification(
            notification,
            frameInScreenCoordinates: window.convert(
                frame,
                to: window.screen.coordinateSpace
            )
        )
    }

    @MainActor
    private func paddingBottom(
        of selector: String,
        in webView: WKWebView
    ) async -> CGFloat? {
        await padding(.bottom, of: selector, in: webView)
    }

    private enum PaddingSide: String {
        case top = "paddingTop"
        case bottom = "paddingBottom"
    }

    @MainActor
    private func padding(
        _ side: PaddingSide,
        of selector: String,
        in webView: WKWebView
    ) async -> CGFloat? {
        let value = try? await webView.callAsyncJavaScript(
            """
            const element = document.querySelector(selector);
            return element
              ? parseFloat(getComputedStyle(element)[side])
              : -1;
            """,
            arguments: ["selector": selector, "side": side.rawValue],
            in: nil,
            contentWorld: .page
        )
        guard let number = value as? NSNumber, number.doubleValue >= 0 else {
            return nil
        }
        return CGFloat(number.doubleValue)
    }

    /// An ordinary document keeps WebKit's automatic inset above the Home
    /// indicator and reads no safe-area padding of its own.
    @MainActor
    private func waitForAutomaticBottomInset(
        _ homeIndicatorInset: CGFloat,
        probe selector: String,
        in webView: WKWebView
    ) async throws {
        try await waitUntil {
            let padding = await self.paddingBottom(of: selector, in: webView)
            return padding == 0
                && abs(
                    webView.scrollView.adjustedContentInset.bottom
                        - homeIndicatorInset
                ) < 0.5
        }
    }

    @MainActor
    private func primaryRuntimeWebView(in view: UIView) -> WKWebView? {
        for subview in view.subviews {
            if let webView = subview as? WKWebView,
               webView.superview?.next is WebViewController {
                return webView
            }
            if let webView = primaryRuntimeWebView(in: subview) {
                return webView
            }
        }
        return nil
    }
}

@MainActor
private final class NavigationTestBadgeCenter: AppBadgeCentering {
    func badgeAllowed() async -> Bool {
        true
    }

    func setBadgeCount(_ count: Int) async throws {}
}

private final class NavigationTestPushNotificationCenter:
    PushNotificationCentering
{
    func authorizationStatus() async -> UNAuthorizationStatus {
        .notDetermined
    }

    func deliveredNotifications() async -> [PushNotificationCenterEntry] {
        []
    }

    func pendingNotificationRequests() async -> [PushNotificationCenterEntry] {
        []
    }

    func removeDeliveredNotifications(withIdentifiers identifiers: [String]) {}

    func removePendingNotificationRequests(withIdentifiers identifiers: [String]) {}
}

@MainActor
private final class MutableDate {
    var value: Date

    init(_ value: Date) {
        self.value = value
    }
}

private final class ScriptMessageHandler: NSObject, WKScriptMessageHandler {
    private let handler: (Any) -> Void

    init(_ handler: @escaping (Any) -> Void) {
        self.handler = handler
    }

    func userContentController(
        _ userContentController: WKUserContentController,
        didReceive message: WKScriptMessage
    ) {
        handler(message.body)
    }
}

private enum FullBleedFixture {
    /// The instance `ui/index.html` viewport declaration.
    static let workbenchViewport =
        "width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no"

    static let workbenchDocument = """
        <!doctype html>
        <html>
          <head>
            <meta name="viewport" content="\(workbenchViewport)">
            <title>Workbench</title>
            <style>
              html, body { margin: 0; height: 100%; overflow: hidden; }
              #tab-bar {
                position: fixed;
                left: 0;
                right: 0;
                bottom: 0;
                height: 56px;
                padding-bottom: env(safe-area-inset-bottom);
                background: #0891b2;
              }
            </style>
          </head>
          <body>
            <nav id="tab-bar"></nav>
            <script>
              window.avibeNative.call("viewport.setOuterScrollLocked", {locked: true});
            </script>
          </body>
        </html>
        """

    /// A locked AppShell whose header pads the status bar, as
    /// `MobileBrandHeader` does, and which opens a child window.
    static let topEdgeWorkbenchDocument = """
        <!doctype html>
        <html>
          <head>
            <meta name="viewport" content="\(workbenchViewport)">
            <title>Workbench</title>
            <style>
              html, body { margin: 0; height: 100%; overflow: hidden; }
              #app-header {
                position: fixed;
                left: 0;
                right: 0;
                top: 0;
                height: 44px;
                padding-top: env(safe-area-inset-top);
                background: #f4f6fb;
              }
              #open-child { position: fixed; top: 200px; left: 16px; }
            </style>
          </head>
          <body>
            <header id="app-header"></header>
            <button id="open-child" onclick="window.open('/child', '_blank')">Open</button>
            <script>
              window.avibeNative.call("viewport.setOuterScrollLocked", {locked: true});
            </script>
          </body>
        </html>
        """

    /// The theme rules of `ui/src/index.css`: dark by default, light under a
    /// light system unless the dark theme is picked, and an explicit light
    /// theme.
    static let themedDocument = """
        <!doctype html>
        <html>
          <head>
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <title>Themed</title>
            <style>
              :root, [data-theme="dark"] { color-scheme: dark; background: #080812; }
              @media (prefers-color-scheme: light) {
                :root:not([data-theme="dark"]) { color-scheme: light; background: #f4f6fb; }
              }
              [data-theme="light"] { color-scheme: light; background: #f4f6fb; }
            </style>
          </head>
          <body></body>
        </html>
        """

    static func ordinaryDocument(title: String) -> String {
        """
        <!doctype html>
        <html>
          <head>
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <title>\(title)</title>
          </head>
          <body style="margin: 0">
            <p id="first" style="margin: 0; padding-top: env(safe-area-inset-top)">Start</p>
            <div style="height: 3000px"></div>
            <p id="last" style="padding-bottom: env(safe-area-inset-bottom)">End</p>
          </body>
        </html>
        """
    }
}

private enum HomeIndicatorWindowError: Error {
    case missingBottomInset
}

/// Hosts `rootViewController` in a key window that fills the app's scene, so
/// its safe area is the simulated device's. A device without a bottom inset
/// fails here instead of letting full-bleed checks pass vacuously.
@MainActor
func makeHomeIndicatorWindow(
    rootViewController: UIViewController,
    file: StaticString = #filePath,
    line: UInt = #line
) async throws -> UIWindow {
    let windowScene = try XCTUnwrap(
        UIApplication.shared.connectedScenes
            .compactMap { $0 as? UIWindowScene }
            .first,
        "Full-bleed checks need the app's window scene.",
        file: file,
        line: line
    )
    let window = UIWindow(windowScene: windowScene)
    window.frame = windowScene.screen.bounds
    window.rootViewController = rootViewController
    window.makeKeyAndVisible()
    rootViewController.view.frame = window.bounds
    window.layoutIfNeeded()
    let clock = ContinuousClock()
    let deadline = clock.now.advanced(by: .seconds(5))
    while window.safeAreaInsets.bottom <= 0, clock.now < deadline {
        try await Task.sleep(for: .milliseconds(50))
        window.layoutIfNeeded()
    }
    guard window.safeAreaInsets.bottom > 0 else {
        window.rootViewController = nil
        window.isHidden = true
        XCTFail(
            """
            The test device reports no bottom safe-area inset, so full-bleed \
            behavior cannot be verified. Run on an iPhone with a Home indicator.
            """,
            file: file,
            line: line
        )
        throw HomeIndicatorWindowError.missingBottomInset
    }
    return window
}

func postKeyboardNotification(
    _ notification: Notification.Name,
    frameInScreenCoordinates: CGRect,
    duration: TimeInterval = 0,
    curve: UIView.AnimationCurve = .easeInOut
) {
    NotificationCenter.default.post(
        name: notification,
        object: nil,
        userInfo: [
            UIResponder.keyboardFrameEndUserInfoKey: NSValue(
                cgRect: frameInScreenCoordinates
            ),
            UIResponder.keyboardAnimationDurationUserInfoKey: duration,
            UIResponder.keyboardAnimationCurveUserInfoKey: curve.rawValue,
        ]
    )
}

@MainActor
private final class KeyboardViewportFixture {
    let window: UIWindow
    let containerView: UIView
    let contentView = UIView()
    let layoutController: KeyboardViewportLayoutController
    private let bottomEdge: KeyboardViewportLayoutController.BottomEdge

    var safeAreaBottom: CGFloat {
        containerView.layoutIfNeeded()
        return containerView.safeAreaLayoutGuide.layoutFrame.maxY
    }

    /// Where the content ends while no docked keyboard covers it.
    var restingBottom: CGFloat {
        switch bottomEdge {
        case .container:
            return containerView.bounds.maxY
        case .safeArea:
            return safeAreaBottom
        }
    }

    var contentBottom: CGFloat {
        containerView.layoutIfNeeded()
        return contentView.frame.maxY
    }

    init(bottomEdge: KeyboardViewportLayoutController.BottomEdge) {
        self.bottomEdge = bottomEdge
        guard let windowScene = UIApplication.shared.connectedScenes
            .compactMap({ $0 as? UIWindowScene })
            .first
        else {
            preconditionFailure("Keyboard viewport tests require a window scene.")
        }
        let screenBounds = windowScene.screen.bounds
        window = UIWindow(windowScene: windowScene)
        window.frame = screenBounds
        containerView = UIView(
            frame: screenBounds.insetBy(dx: 8, dy: 20)
        )
        let rootViewController = UIViewController()
        rootViewController.view = UIView(frame: screenBounds)
        window.rootViewController = rootViewController
        window.isHidden = false
        rootViewController.view.addSubview(containerView)
        contentView.translatesAutoresizingMaskIntoConstraints = false
        containerView.addSubview(contentView)
        layoutController = KeyboardViewportLayoutController(
            contentView: contentView,
            containerView: containerView,
            bottomEdge: bottomEdge
        )
        NSLayoutConstraint.activate([
            contentView.topAnchor.constraint(equalTo: containerView.topAnchor),
            contentView.leadingAnchor.constraint(
                equalTo: containerView.leadingAnchor
            ),
            contentView.trailingAnchor.constraint(
                equalTo: containerView.trailingAnchor
            ),
            layoutController.bottomConstraint,
        ])
        containerView.layoutIfNeeded()
    }

    deinit {
        window.isHidden = true
    }

    func dockedKeyboardFrame(top: CGFloat) -> CGRect {
        CGRect(
            x: containerView.bounds.minX,
            y: top,
            width: containerView.bounds.width,
            height: containerView.bounds.maxY - top
        )
    }

    func offscreenKeyboardFrame() -> CGRect {
        CGRect(
            x: containerView.bounds.minX,
            y: containerView.bounds.maxY,
            width: containerView.bounds.width,
            height: max(containerView.bounds.height / 3, 1)
        )
    }

    func postKeyboardFrame(
        _ frame: CGRect,
        notification: Notification.Name =
            UIResponder.keyboardWillChangeFrameNotification,
        duration: TimeInterval = 0,
        curve: UIView.AnimationCurve = .easeInOut
    ) {
        guard let screen = containerView.window?.screen else {
            XCTFail("Keyboard viewport fixture is not attached to a window.")
            return
        }
        postKeyboardNotification(
            notification,
            frameInScreenCoordinates: containerView.convert(
                frame,
                to: screen.coordinateSpace
            ),
            duration: duration,
            curve: curve
        )
    }
}

private enum TestWaitError: Error {
    case timedOut
}

/// Holds the body of every account session read after the bootstrap's
/// until `release` is signalled, counting the reads.
private final class HeldSessionReads: @unchecked Sendable {
    final class Counter: @unchecked Sendable {
        private let lock = NSLock()
        private var value = 0

        func next() -> Int {
            lock.lock()
            defer { lock.unlock() }
            value += 1
            return value
        }

        var current: Int {
            lock.lock()
            defer { lock.unlock() }
            return value
        }
    }

    let count = Counter()
    let release = DispatchSemaphore(value: 0)
}

/// One named store a test made, and what of the test holds it
/// (`FixtureStoreRemoval`).
@MainActor
private final class NamedDataStoreCleanup {
    var identifier: UUID?
    private var owners: [@MainActor () -> Bool] = []

    /// `object` holds the store while it is alive (an App holds its
    /// current store). Weakly.
    func own(_ object: AnyObject) {
        owners.append { [weak object] in object != nil }
    }

    /// The App and its account store, which holds the App's current
    /// WebKit store without a page and could outlive the App.
    func own(app: AppModel) {
        own(app)
        own(app.websiteDataStore)
    }

    /// `nil` when the store is gone, or when WebKit alone still holds it
    /// with nothing of the test alive (it is then left to later removals).
    func remove() async -> Error? {
        guard let identifier else {
            return nil
        }
        let owners = owners
        let failure = await FixtureStoreRemoval.remove(identifier) {
            owners.contains { $0() }
        }
        if failure == nil {
            self.identifier = nil
        }
        return failure
    }
}

private final class NavigationResponseProbe: NSObject, WKNavigationDelegate {
    let finishedExpectation = XCTestExpectation(
        description: "fixture navigation finished"
    )
    private(set) var navigationResponse: WKNavigationResponse?
    weak var downloadFixture: WebViewController?

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        decisionHandler(downloadFixture != nil && navigationAction.shouldPerformDownload ? .download : .allow)
    }

    func webView(
        _ webView: WKWebView,
        navigationAction: WKNavigationAction,
        didBecome download: WKDownload
    ) {
        downloadFixture?.webView(webView, navigationAction: navigationAction, didBecome: download)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        self.navigationResponse = navigationResponse
        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView,
        didFinish navigation: WKNavigation?
    ) {
        finishedExpectation.fulfill()
    }
}

private struct LegacyRuntimeToolbarScreenshotFixture: View {
    @Environment(\.colorScheme) private var colorScheme

    let instanceName: String
    let accountEmail: String?

    var body: some View {
        VStack(spacing: 0) {
            LegacyRuntimeToolbar(
                instanceName: instanceName,
                accountEmail: accountEmail,
                showAccount: {},
                showInstancePicker: {}
            )

            HStack(spacing: 10) {
                Image(systemName: "chevron.left")
                Text("Chat")
                    .font(.subheadline.weight(.semibold))
                Spacer()
                Image(systemName: "rectangle.on.rectangle")
            }
            .padding(.horizontal, 16)
            .frame(height: 48)
            .background(webFixtureBackground)

            Spacer()
        }
        .background(webFixtureBackground)
    }

    private var webFixtureBackground: Color {
        colorScheme == .dark
            ? Color(red: 8 / 255, green: 8 / 255, blue: 18 / 255)
            : .white
    }
}

private extension Result where Failure == NativeBridgeError {
    var failure: NativeBridgeError? {
        guard case .failure(let error) = self else {
            return nil
        }
        return error
    }
}

@MainActor
private final class WebViewDelegateProbe: NSObject, WKNavigationDelegate, WKUIDelegate {}

final class ShakeToUndoTests: XCTestCase {
    @MainActor
    func testAShakeOffersUndoOnlyWhileTheAppsOwnKeyboardIsUp() {
        let application = UIApplication.shared
        let before = application.applicationSupportsShakeToEdit
        defer { application.applicationSupportsShakeToEdit = before }
        application.applicationSupportsShakeToEdit = true

        let center = NotificationCenter()
        let shakeToUndo = ShakeToUndo()
        shakeToUndo.start(center: center)
        XCTAssertFalse(application.applicationSupportsShakeToEdit, "off from the start")

        let show = UIResponder.keyboardWillShowNotification
        let hide = UIResponder.keyboardWillHideNotification
        let another = [UIResponder.keyboardIsLocalUserInfoKey: false]
        let own = [UIResponder.keyboardIsLocalUserInfoKey: true]
        center.post(name: show, object: nil, userInfo: another)
        XCTAssertFalse(application.applicationSupportsShakeToEdit, "another process's keyboard")
        center.post(name: show, object: nil, userInfo: own)
        XCTAssertTrue(application.applicationSupportsShakeToEdit)
        center.post(name: hide, object: nil, userInfo: another)
        XCTAssertTrue(application.applicationSupportsShakeToEdit, "another process's keyboard")
        center.post(name: hide, object: nil, userInfo: own)
        XCTAssertFalse(application.applicationSupportsShakeToEdit)
    }

    /// The App starts it at launch, on UIKit's own notifications.
    @MainActor
    func testTheAppFollowsItsKeyboard() {
        let application = UIApplication.shared
        defer { NotificationCenter.default.post(name: UIResponder.keyboardWillHideNotification, object: nil) }
        NotificationCenter.default.post(name: UIResponder.keyboardWillShowNotification, object: nil)
        XCTAssertTrue(application.applicationSupportsShakeToEdit)
        NotificationCenter.default.post(name: UIResponder.keyboardWillHideNotification, object: nil)
        XCTAssertFalse(application.applicationSupportsShakeToEdit)
    }
}

final class FormAccessoryBarTests: XCTestCase {
    private let instance = WebOrigin.parseConfigured("https://alice-app.avibe.bot")!

    @MainActor
    func testInstanceWebViewsShowNoFormAccessoryBar() throws {
        let factory = WebViewFactory(
            instanceOrigin: instance,
            websiteDataStore: .nonPersistent()
        )
        let delegate = WebViewDelegateProbe()
        let primary = factory.makeWebView(delegate: delegate)
        let child = factory.makeWebView(
            configuration: primary.configuration,
            delegate: delegate
        )

        let primaryContent = try XCTUnwrap(FormAccessoryBar.contentView(of: primary))
        let childContent = try XCTUnwrap(FormAccessoryBar.contentView(of: child))
        for content in [primaryContent, childContent] {
            XCTAssertTrue(
                NSStringFromClass(type(of: content)).hasSuffix(FormAccessoryBar.subclassSuffix)
            )
            XCTAssertNil(content.inputAccessoryView)
        }
        // Both content views share one runtime subclass.
        XCTAssertEqual(
            NSStringFromClass(type(of: primaryContent)),
            NSStringFromClass(type(of: childContent))
        )
    }

    @MainActor
    func testHidingTwiceKeepsTheSameSubclass() throws {
        let webView = WKWebView(frame: .zero)
        XCTAssertTrue(FormAccessoryBar.hide(in: webView))
        let first = NSStringFromClass(
            type(of: try XCTUnwrap(FormAccessoryBar.contentView(of: webView)))
        )
        XCTAssertTrue(FormAccessoryBar.hide(in: webView))
        let second = NSStringFromClass(
            type(of: try XCTUnwrap(FormAccessoryBar.contentView(of: webView)))
        )
        XCTAssertEqual(first, second)
        XCTAssertTrue(second.hasSuffix(FormAccessoryBar.subclassSuffix))
    }

    @MainActor
    func testTheSignInPageKeepsWebKitsDefaultAccessory() throws {
        // The bundled sign-in WebView is not made by the instance factory, so
        // its keyboard keeps WebKit's default accessory.
        let webView = WKWebView(frame: .zero)
        let content = try XCTUnwrap(FormAccessoryBar.contentView(of: webView))
        XCTAssertFalse(
            NSStringFromClass(type(of: content)).hasSuffix(FormAccessoryBar.subclassSuffix)
        )
    }

    // App Store 5.1.2(i): a Workbench that asks before voice goes to a third-party
    // AI service carries the marker and gets the microphone with no second
    // question; an older Workbench is told to update; any other page is denied
    // without that message.
    @MainActor
    func testVoiceConsentMarkerIsReadFromTheInstancePage() async throws {
        let workbench = #"<link rel="manifest" href="/manifest.webmanifest">"#
        let cases: [(String, String, String, VoiceConsentMarker)] = [
            ("/chat", #"<meta name="avibe-voice-consent" content="1">"# + workbench, "<div id=\"root\"></div>", .marked),
            // Embedded Show Page inside a chat or /apps/show/ host keeps the Workbench's consent marker.
            ("/chat/ses_1", #"<meta name="avibe-voice-consent" content="1">"# + workbench, "<div id=\"root\"><iframe srcdoc=\"<p>show</p>\"></iframe></div>", .marked),
            ("/apps/show/ses_1", #"<meta name="avibe-voice-consent" content="1">"# + workbench, "<div id=\"root\"><iframe srcdoc=\"<p>show</p>\"></iframe></div>", .marked),
            ("/chat", workbench, "<div id=\"root\"></div>", .unmarkedWorkbench),
            ("/chat", #"<meta name="avibe-voice-consent" content="0">"# + workbench, "<div id=\"root\"></div>", .unmarkedWorkbench),
            ("/show/ses_1/", workbench, "<div id=\"root\"></div>", .other),
            // Standalone /show/ and /p/ pages are refused even if they carry the consent meta tag.
            ("/show/ses_1/", #"<meta name="avibe-voice-consent" content="1">"# + workbench, "<div id=\"root\"></div>", .other),
            ("/show", #"<meta name="avibe-voice-consent" content="1">"#, "", .other),
            ("/p/share_1/", #"<meta name="avibe-voice-consent" content="1">"# + workbench, "<div id=\"root\"></div>", .other),
            ("/p", #"<meta name="avibe-voice-consent" content="1">"#, "", .other),
            ("/chat", "", "<div id=\"root\"></div>", .other),
        ]
        for (path, head, body, expected) in cases {
            let webView = WKWebView(frame: .zero)
            webView.loadHTMLString(
                "<!doctype html><html><head>\(head)</head><body>\(body)</body></html>",
                baseURL: URL(string: "https://alice-app.avibe.bot\(path)")
            )
            try await WebKitReadiness.waitForDocument(in: webView)
            let result = try? await webView.evaluateJavaScript(VoiceConsentMarker.script)
            XCTAssertEqual(VoiceConsentMarker(result: result), expected, "\(path) \(head)")
        }
        XCTAssertEqual(VoiceConsentMarker(result: nil), .other)
        XCTAssertEqual(VoiceConsentMarker(result: true), .other)
    }
}

// MARK: The instance's last page from the cache (cold-start plan, step 2)

private final class LockedFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var stored = false
    var value: Bool {
        lock.lock()
        defer { lock.unlock() }
        return stored
    }
    func set(_ newValue: Bool) {
        lock.lock()
        stored = newValue
        lock.unlock()
    }
}

private final class LockedCounter: @unchecked Sendable {
    private let lock = NSLock()
    private var value = 0
    func next() -> Int {
        lock.lock()
        defer { lock.unlock() }
        value += 1
        return value
    }
    var count: Int {
        lock.lock()
        defer { lock.unlock() }
        return value
    }
}

extension NavigationPolicyTests {
    private static let cachedShell = """
        <!doctype html><html><head><title>Workbench</title>
        <script>window.inlineRan = true;</script></head>
        <body><p>served</p></body></html>
        """
    private static let shellCSP = "default-src 'self'; script-src 'self'"
    /// An instance that answers the cached page's session check as signed
    /// in (so the page is not replaced by a live load during the test) and
    /// serves `document` at its root.
    @MainActor
    private func signedInInstance(serving document: String) async throws -> (LocalHTTPServer, WebOrigin) {
        let server = try LocalHTTPServer { request in
            switch request.path {
            case "/api/session": return .json(#"{"authenticated":true}"#)
            case "/": return .html(document)
            default: return .status(404)
            }
        }
        let baseURL = try await server.start()
        return (server, try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false)))
    }

    @MainActor
    private func primaryWebView(of controller: WebViewController) throws -> WKWebView {
        try XCTUnwrap(controller.view.subviews.compactMap { $0 as? WKWebView }.first)
    }

    @MainActor
    private func waitUntil(
        diagnostic: (() -> String)? = nil,
        _ condition: @MainActor () async throws -> Bool,
        timeout: Duration = WebKitReadiness.webContentLaunch
    ) async throws {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        while clock.now < deadline {
            if try await condition() { return }
            try await Task.sleep(for: .milliseconds(50))
        }
        let detail = diagnostic.map { " (\($0()))" } ?? ""
        XCTFail("The condition did not become true within \(timeout).\(detail)")
        throw CancellationError()
    }

    /// After a live load, the page fetches its own URL once more and that
    /// response is kept only when its status is 200 and every security
    /// header equals the live navigation response's: a changed CSP, a
    /// missing Permissions-Policy or a failed fetch keeps nothing. What is
    /// kept is the served bytes and the instance's own headers, minus the
    /// transfer ones. Nothing is kept either when the stored pages were
    /// removed while the capture was under way (`RuntimePageCacheAccess.epoch`):
    /// what it fetched is of before the removal.
    @MainActor
    func testALiveLoadKeepsItsPageOnlyWhenItsSecurityHeadersMatch() async throws {
        let marked = Self.cachedShell.replacingOccurrences(
            of: "<head>",
            with: #"<head><meta name="avibe-cached-shell" content="1" />"#
        )
        let rows: [(name: String, second: [(String, String)], status: Int, keeps: Bool, document: String, keepsShell: Bool, removedMeanwhile: Bool)] = [
            ("same headers", [("Content-Security-Policy", Self.shellCSP), ("Permissions-Policy", "camera=()")], 200, true, Self.cachedShell, false, false),
            ("same headers, the shell marked", [("Content-Security-Policy", Self.shellCSP), ("Permissions-Policy", "camera=()")], 200, true, marked, true, false),
            ("CSP changed", [("Content-Security-Policy", "default-src *"), ("Permissions-Policy", "camera=()")], 200, false, Self.cachedShell, false, false),
            ("Permissions-Policy dropped", [("Content-Security-Policy", Self.shellCSP)], 200, false, Self.cachedShell, false, false),
            ("not 200", [("Content-Security-Policy", Self.shellCSP), ("Permissions-Policy", "camera=()")], 503, false, Self.cachedShell, false, false),
            ("same headers, the stored pages removed while it was fetched", [("Content-Security-Policy", Self.shellCSP), ("Permissions-Policy", "camera=()")], 200, false, Self.cachedShell, false, true),
        ]
        for row in rows {
            let documents = LockedCounter()
            let second = row.second
            let status = row.status
            let document = row.document
            let removedMeanwhile = row.removedMeanwhile
            let epoch = LockedCounter()
            let server = try LocalHTTPServer { request in
                guard request.path == "/" else { return .status(404) }
                let first = documents.next() == 1
                if !first, removedMeanwhile {
                    // The capture's own fetch is under way.
                    _ = epoch.next()
                }
                return LocalHTTPResponse(
                    status: first ? 200 : status,
                    headers: [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store, private")]
                        + (first
                            ? [("Content-Security-Policy", Self.shellCSP), ("Permissions-Policy", "camera=()")]
                            : second),
                    body: Data(document.utf8)
                )
            }
            let baseURL = try await server.start()
            defer { server.stop() }
            let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
            var stored: [RuntimeCachedPage] = []
            var finished: [RuntimeNavigationEvent] = []
            let controller = WebViewController(
                instanceOrigin: origin,
                websiteDataStore: .nonPersistent(),
                runtimeNavigationChanged: { if $0.stage == .finished { finished.append($0) } },
                pageCache: RuntimePageCacheAccess(load: { nil }, store: { stored.append($0) }, epoch: { epoch.count }),
                didStartLoading: {},
                didFinishLoading: {},
                didFailLoading: {}
            )
            let window = host(controller)
            defer { window.isHidden = true }

            try await waitUntil { documents.count >= 2 }
            XCTAssertEqual(finished.map(\.fromCache), [false], row.name)
            if row.keeps {
                try await waitUntil { !stored.isEmpty }
                let page = try XCTUnwrap(stored.first, row.name)
                XCTAssertEqual(page.body, Data(document.utf8), row.name)
                // Read from the stored bytes: may this page show uncovered.
                XCTAssertEqual(page.keepsShell, row.keepsShell, row.name)
                XCTAssertEqual(page.headers.first { $0.key.lowercased() == "content-security-policy" }?.value, Self.shellCSP, row.name)
                XCTAssertEqual(page.headers.first { $0.key.lowercased() == "permissions-policy" }?.value, "camera=()", row.name)
                XCTAssertNil(page.headers.first { $0.key.lowercased() == "content-length" }, row.name)
                XCTAssertEqual(page.url, origin.url, row.name)
            } else {
                // The capture's fetch has been answered; what remains is
                // local. Give it the same bound a keeping row needs.
                let clock = ContinuousClock()
                let settled = clock.now.advanced(by: .seconds(2))
                while clock.now < settled, stored.isEmpty {
                    try await Task.sleep(for: .milliseconds(50))
                }
                XCTAssertTrue(stored.isEmpty, row.name)
            }
        }
    }

    /// A cached page loads as the instance's own document with the headers
    /// it was served with: its CSP is enforced exactly as on the live load
    /// (the inline script is blocked with it and runs without it), its
    /// origin is the instance's, and the open hears it as from the cache.
    @MainActor
    func testACachedPageEnforcesTheCSPItWasServedWith() async throws {
        for (label, csp, inlineRuns) in [("with CSP", Optional(Self.shellCSP), false), ("without CSP", nil, true)] {
            let (server, instanceOrigin) = try await signedInInstance(serving: Self.cachedShell)
            defer { server.stop() }
            var headers = ["Content-Type": "text/html; charset=utf-8"]
            if let csp { headers["Content-Security-Policy"] = csp }
            let page = RuntimeCachedPage(url: instanceOrigin.url, headers: headers, body: Data(Self.cachedShell.utf8), capturedAt: Date())
            var finished: [RuntimeNavigationEvent] = []
            let controller = WebViewController(
                instanceOrigin: instanceOrigin,
                websiteDataStore: .nonPersistent(),
                runtimeNavigationChanged: { if $0.stage == .finished { finished.append($0) } },
                pageCache: RuntimePageCacheAccess(load: { page }, store: { _ in }),
                didStartLoading: {},
                didFinishLoading: {},
                didFailLoading: {}
            )
            let window = host(controller)
            defer { window.isHidden = true }
            let webView = try primaryWebView(of: controller)
            try await waitUntil { !finished.isEmpty }

            XCTAssertEqual(finished.map(\.fromCache), [true], label)
            let ran = try await webView.evaluateJavaScript("window.inlineRan === true") as? Bool
            XCTAssertEqual(ran, inlineRuns, label)
            let origin = try await webView.evaluateJavaScript("location.origin") as? String
            XCTAssertEqual(origin, instanceOrigin.serialized, label)
        }
    }

    /// Before the instance answers, the cached page is the instance's page
    /// for the shell: switching instances works from it.
    @MainActor
    func testTheCachedPageSwitchesInstancesBeforeConnecting() async throws {
        let shell = "<!doctype html><title>Workbench</title>"
        let (server, instanceOrigin) = try await signedInInstance(serving: shell)
        defer { server.stop() }
        let page = RuntimeCachedPage(
            url: instanceOrigin.url,
            headers: ["Content-Type": "text/html; charset=utf-8"],
            body: Data(shell.utf8),
            capturedAt: Date()
        )
        var finished = false
        var instancesShown = 0
        var accountShown = 0
        let controller = WebViewController(
            instanceOrigin: instanceOrigin,
            websiteDataStore: .nonPersistent(),
            showAccount: { accountShown += 1 },
            showInstances: { instancesShown += 1 },
            runtimeNavigationChanged: { if $0.stage == .finished { finished = true } },
            pageCache: RuntimePageCacheAccess(load: { page }, store: { _ in }),
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        let window = host(controller)
        defer { window.isHidden = true }
        let webView = try primaryWebView(of: controller)
        try await waitUntil { finished }

        _ = try await webView.callAsyncJavaScript(
            "await window.avibeNative.call('app.showInstances'); await window.avibeNative.call('app.showAccount');",
            contentWorld: .page
        )
        XCTAssertEqual(instancesShown, 1)
        XCTAssertEqual(accountShown, 1)
    }

    /// The cached page asks the instance for its session once. A signed-in
    /// answer ends the open, and the instance's page as it is now is
    /// compared with the one shown: if it changed, the stored entry is
    /// dropped (the next launch loads live) and the live page replaces the
    /// cached one now. An answer that needs sign-in,
    /// or none, loads the instance live, which signs in natively as any
    /// first load does.
    @MainActor
    func testTheCachedPageConnectsOrLoadsLiveForSignIn() async throws {
        let cached = "<!doctype html><title>cached</title>"
        let rows: [(name: String, signedIn: Bool, sessionStatus: Int, served: String, drops: Bool)] = [
            ("signed in, page current", true, 200, cached, false),
            ("signed in, page changed", true, 200, "<!doctype html><title>new build</title>", true),
            ("sign-in needed", false, 200, cached, false),
            ("no answer (unreachable)", false, 530, cached, false),
        ]
        for row in rows {
            let documents = LockedCounter()
            let signedIn = row.signedIn
            let sessionStatus = row.sessionStatus
            let served = row.served
            let server = try LocalHTTPServer { request in
                switch request.path {
                case "/api/session":
                    if sessionStatus != 200 { return .status(sessionStatus) }
                    return .json(signedIn ? #"{"authenticated":true}"# : #"{"remote":true,"authenticated":false}"#)
                case "/":
                    _ = documents.next()
                    return .html(served)
                default:
                    return .status(404)
                }
            }
            let baseURL = try await server.start()
            defer { server.stop() }
            let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
            let page = RuntimeCachedPage(
                url: origin.url,
                headers: ["Content-Type": "text/html; charset=utf-8"],
                body: Data(cached.utf8),
                capturedAt: Date()
            )
            var connected = 0
            var removed = 0
            var events: [RuntimeNavigationEvent] = []
            let controller = WebViewController(
                instanceOrigin: origin,
                websiteDataStore: .nonPersistent(),
                runtimeNavigationChanged: { events.append($0) },
                pageCache: RuntimePageCacheAccess(
                    load: { page }, store: { _ in }, remove: { removed += 1 }
                ),
                cachedPageConnected: { connected += 1 },
                didStartLoading: {},
                didFinishLoading: {},
                didFailLoading: {}
            )
            let window = host(controller)
            defer { window.isHidden = true }

            if row.signedIn {
                try await waitUntil { connected == 1 }
                // The comparison's own fetch of the root URL.
                try await waitUntil { documents.count >= 1 }
                if row.drops {
                    try await waitUntil { removed == 1 }
                    // Another build: the live page replaces the cached one.
                    try await waitUntil { events.contains { $0.stage == .finished && !$0.fromCache } }
                    let webView = try primaryWebView(of: controller)
                    let title = try await webView.evaluateJavaScript("document.title") as? String
                    XCTAssertEqual(title, "new build", row.name)
                } else {
                    let clock = ContinuousClock()
                    let settled = clock.now.advanced(by: .seconds(2))
                    while clock.now < settled, removed == 0 {
                        try await Task.sleep(for: .milliseconds(50))
                    }
                    XCTAssertEqual(removed, 0, row.name)
                    XCTAssertFalse(events.contains { $0.stage == .started && !$0.fromCache }, row.name)
                }
            } else {
                try await waitUntil { documents.count >= 1 }
                try await waitUntil { events.contains { $0.stage == .finished && !$0.fromCache } }
                XCTAssertEqual(connected, 0, row.name)
            }
            XCTAssertTrue(events.contains { $0.stage == .finished && $0.fromCache }, row.name)
        }
    }

    /// The old bridge's legacy evidence (#4510 D1): the verified primary
    /// document's own fresh `/api/version`, a 200 JSON object naming its
    /// version and no `device_channel`. Anything else is no evidence.
    @MainActor
    func testLegacyEvidenceComesOnlyFromAFreshVersionAnswerOfAVerifiedDocument() async throws {
        let page = "<!doctype html><title>workbench</title>"
        let rows: [(name: String, marked: Bool, version: LocalHTTPResponse, expected: Bool?)] = [
            ("legacy instance", true, .json(#"{"current":"3.2.9","latest":null}"#), true),
            ("v1 instance", true, .json(#"{"current":"3.3.0","device_channel":1}"#), false),
            ("no version answer", true, .status(404), nil),
            ("redirected", true, LocalHTTPResponse(status: 302, headers: [("Location", "/elsewhere")], body: Data()), nil),
            ("not JSON", true, .html("<p>hello</p>"), nil),
            ("no version field", true, .json(#"{"ok":true}"#), nil),
            ("unverified document", false, .json(#"{"current":"3.2.9"}"#), nil),
        ]
        for row in rows {
            let marked = row.marked
            let version = row.version
            let server = try LocalHTTPServer { request in
                switch request.path {
                case "/": return marked ? .html(page, headers: [("X-Avibe-Workbench", "1")]) : .html(page)
                case "/api/version": return version
                case "/elsewhere": return .json(#"{"current":"3.2.9"}"#)
                default: return .status(404)
                }
            }
            let baseURL = try await server.start()
            defer { server.stop() }
            let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
            var events: [RuntimeNavigationEvent] = []
            let controller = WebViewController(
                instanceOrigin: origin,
                websiteDataStore: .nonPersistent(),
                runtimeNavigationChanged: { events.append($0) },
                didStartLoading: {},
                didFinishLoading: {},
                didFailLoading: {}
            )
            let window = host(controller)
            defer { window.isHidden = true }
            try await waitUntil { events.contains { $0.stage == .finished } }
            if marked { try await waitUntil { controller.hasLivePrimaryDocument } }
            let evidence = await controller.legacyVersionEvidence()
            XCTAssertEqual(evidence, row.expected, row.name)
        }
    }

    /// The way to a live document (#4510): the start and every redirect's
    /// target on the instance's own origin or avibe.bot's sign-in, one hop
    /// per redirect plus the start. The first open after a fresh sign-in
    /// comes through the instance's sign-in handshake and counts; a sign-in
    /// provider, any other site (another instance on avibe.bot included),
    /// the instance's other address or plain http, or a way not fully seen
    /// does not.
    func testANavigationCountsTowardALiveDocumentOnlyThroughTheInstanceAndItsSignIn() throws {
        let policy = NavigationPolicy(instanceOrigins: [instance])
        func url(_ string: String) throws -> URL { try XCTUnwrap(URL(string: string)) }
        let home = try url("https://alice-app.avibe.bot/")
        let login = try url("https://alice-app.avibe.bot/auth/login?next=%2F")
        let callback = try url("https://alice-app.avibe.bot/auth/callback?code=c&state=s")
        let authorize = try url("https://avibe.bot/oauth/authorize?client_id=alice")
        let consent = try url("https://avibe.bot/oauth/consent?id=1")
        let rows: [(name: String, hops: [URL]?, redirects: Int, live: Bool)] = [
            ("no redirect", [home], 0, true),
            ("redirected within the instance", [login, home], 1, true),
            ("the sign-in handshake", [login, authorize, consent, callback, home], 4, true),
            ("avibe.bot's auth domains", [login, try url("https://auth.avibe.bot/auth/v1/callback"), callback, home], 3, true),
            ("through a sign-in provider", [login, authorize, try url("https://accounts.google.com/o/oauth2/auth"), callback, home], 4, false),
            ("through another site", [login, try url("https://example.com/r"), home], 2, false),
            // The page goes back by a navigation of its own, not a redirect.
            ("back from the device confirmation", [try url("https://alice-app.avibe.bot/new-device/passkey")], 0, true),
            ("redirected through the device confirmation", [login, try url("https://confirm.avibe.bot/"), home], 2, false),
            ("through another instance on avibe.bot", [login, try url("https://evil.avibe.bot/"), home], 2, false),
            ("through the instance over http", [try url("http://alice-app.avibe.bot/"), home], 1, false),
            ("through a browser page", [try url("about:blank"), home], 1, false),
            ("the instance's previous address", [try url("https://alice-old.avibe.bot/auth/login"), home], 1, false),
            ("a hop missing", [login, home], 2, false),
            ("a hop too many", [login, callback, home], 1, false),
            ("the way not known", nil, 0, false),
        ]
        for row in rows {
            XCTAssertEqual(
                WebViewController.isTrustedNavigationPath(row.hops, redirects: row.redirects, of: instance, policy: policy),
                row.live, row.name
            )
        }
    }

    /// The page for a new device's passkey cannot be reached: the page that
    /// sent there stays as it is, with the person's other ways in, and no
    /// failure is shown over it.
    @MainActor
    func testADeviceConfirmationThatCannotBeReachedLeavesThePageThatSentThere() async throws {
        let server = try LocalHTTPServer { request in
            request.path == "/" ? .html("<!doctype html><title>waiting</title>") : .status(404)
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        // Nothing listens there: the load fails before any document of it.
        let store = WKWebsiteDataStore.nonPersistent()
        var nowhere = ProxyConfiguration(httpCONNECTProxy: .hostPort(host: "127.0.0.1", port: 1))
        nowhere.matchDomains = ["confirm.avibe.bot"]
        nowhere.allowFailover = false
        store.proxyConfigurations = [nowhere]
        var events: [RuntimeNavigationEvent] = []
        var failures = 0
        let controller = WebViewController(
            instanceOrigin: origin,
            websiteDataStore: store,
            runtimeNavigationChanged: { events.append($0) },
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: { failures += 1 }
        )
        let window = host(controller)
        defer { window.isHidden = true }
        try await waitUntil { events.contains { $0.stage == .finished } }
        let webView = try primaryWebView(of: controller)
        events.removeAll()

        _ = try await webView.evaluateJavaScript("location.assign('https://confirm.avibe.bot/#do=prove'); 0")
        try await waitUntil { events.contains { $0.stage != .started } }
        XCTAssertEqual(events, [
            RuntimeNavigationEvent(stage: .started, destination: .deviceConfirmation),
            RuntimeNavigationEvent(stage: .cancelled, destination: .deviceConfirmation),
        ])
        XCTAssertEqual(failures, 0)
        let title = try await webView.evaluateJavaScript("document.title") as? String
        XCTAssertEqual(title, "waiting")
    }

    /// The first open after a fresh sign-in, end to end: the instance sends
    /// the WebView to avibe.bot's sign-in, which sends it back to the
    /// instance's callback, which redirects to the Workbench. That document
    /// is live (#4510: the link is made at this open).
    @MainActor
    func testTheDocumentAfterTheSignInHandshakeIsLive() async throws {
        let page = "<!doctype html><title>workbench</title>"
        // avibe.bot's authorize: straight back to the instance's callback.
        let account = try LocalHTTPServer { request in
            guard request.path == "/oauth/authorize",
                  let back = request.queryItems.first(where: { $0.name == "redirect_uri" })?.value
            else {
                return .status(404)
            }
            return LocalHTTPResponse(status: 302, headers: [("Location", back + "?code=c&state=s")], body: Data())
        }
        let accountURL = try await account.start()
        defer { account.stop() }
        let accountOrigin = try XCTUnwrap(WebOrigin(url: accountURL, requiresHTTPS: false))
        let server = try LocalHTTPServer { request in
            switch request.path {
            case "/auth/login":
                let back = request.headers["host"].map { "http://\($0)/auth/callback" } ?? ""
                var authorize = URLComponents(url: accountURL, resolvingAgainstBaseURL: false)
                authorize?.path = "/oauth/authorize"
                authorize?.queryItems = [URLQueryItem(name: "redirect_uri", value: back)]
                return LocalHTTPResponse(
                    status: 302, headers: [("Location", authorize?.url?.absoluteString ?? "/")], body: Data()
                )
            case "/auth/callback": return LocalHTTPResponse(status: 302, headers: [("Location", "/")], body: Data())
            case "/": return .html(page, headers: [("X-Avibe-Workbench", "1")])
            default: return .status(404)
            }
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        var events: [RuntimeNavigationEvent] = []
        let controller = WebViewController(
            instanceOrigin: origin,
            websiteDataStore: .nonPersistent(),
            navigationPolicy: NavigationPolicy(instanceOrigins: [origin], authenticationOrigins: [accountOrigin]),
            runtimeNavigationChanged: { events.append($0) },
            startURL: { origin.url.appendingPathComponent("auth/login") },
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        let window = host(controller)
        defer { window.isHidden = true }
        try await waitUntil { events.contains { $0.stage == .finished || $0.stage == .failed } }
        XCTAssertEqual(account.requests.served().map(\.path), ["/oauth/authorize"])
        XCTAssertEqual(
            server.requests.served().map(\.path).filter { $0 != "/favicon.ico" }, ["/auth/login", "/auth/callback", "/"]
        )
        try await waitUntil { controller.hasLivePrimaryDocument }
    }

    /// A live document counts for the device link only on positive evidence
    /// (#4510): a main-frame 200 for a Workbench URL of the instance, reached
    /// through the instance (or its sign-in) alone, and no service worker
    /// controlling it. A wrong status, a Show page, an unreachable instance
    /// or a worker's answer each leave it not live.
    @MainActor
    func testALiveDocumentCountsOnlyOnPositiveEvidence() async throws {
        let page = "<!doctype html><title>workbench</title>"
        let worker = """
            self.addEventListener('install', e => self.skipWaiting());
            self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
            self.addEventListener('fetch', e => e.respondWith(new Response(
              '<!doctype html><title>worker</title>', {headers: {'Content-Type': 'text/html'}})));
            """
        let rows: [(name: String, path: String, live: Bool)] = [
            ("200 at the root", "/", true),
            ("200 deeper in the Workbench", "/chat/abc", true),
            ("200 without the Workbench mark", "/notice", false),
            ("404", "/missing", false),
            ("500", "/broken", false),
            ("redirected within the instance", "/moved", true),
            ("a Show page", "/show/ses1/", false),
            ("unreachable", "/", false),
            ("answered by a service worker", "/", false),
        ]
        for row in rows {
            let server = try LocalHTTPServer { request in
                switch request.path {
                case "/", "/chat/abc", "/landing", "/show/ses1/": return .html(page, headers: [("X-Avibe-Workbench", "1")])
                case "/notice": return .html(page)
                case "/broken": return LocalHTTPResponse(status: 500, headers: [("Content-Type", "text/html")], body: Data(page.utf8))
                case "/moved": return LocalHTTPResponse(status: 302, headers: [("Location", "/landing")], body: Data())
                case "/sw.js": return LocalHTTPResponse(status: 200, headers: [("Content-Type", "text/javascript")], body: Data(worker.utf8))
                case "/api/session": return .json(#"{"authenticated":true}"#)
                default: return LocalHTTPResponse(status: 404, headers: [("Content-Type", "text/html")], body: Data(page.utf8))
                }
            }
            let baseURL = try await server.start()
            defer { server.stop() }
            let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
            if row.name == "unreachable" { server.stop() }
            var events: [RuntimeNavigationEvent] = []
            let path = row.path
            let controller = WebViewController(
                instanceOrigin: origin,
                websiteDataStore: .nonPersistent(),
                runtimeNavigationChanged: { events.append($0) },
                startURL: { path == "/" ? nil : origin.url.appendingPathComponent(String(path.dropFirst())) },
                didStartLoading: {},
                didFinishLoading: {},
                didFailLoading: {}
            )
            let window = host(controller)
            defer { window.isHidden = true }
            let webView = try primaryWebView(of: controller)
            try await waitUntil { events.contains { $0.stage == .finished || $0.stage == .failed } }
            if row.name == "answered by a service worker" {
                // Only where this WebView offers service workers at all.
                let offered = try await webView.evaluateJavaScript("'serviceWorker' in navigator") as? Bool
                guard offered == true else { continue }
                _ = try? await webView.callAsyncJavaScript(
                    "await navigator.serviceWorker.register('/sw.js'); await navigator.serviceWorker.ready; return true",
                    contentWorld: .page
                )
                try await waitUntil {
                    (try? await webView.evaluateJavaScript("Boolean(navigator.serviceWorker.controller)") as? Bool) == true
                }
                let before = events.count
                webView.reload()
                try await waitUntil { events.dropFirst(before).contains { $0.stage == .finished } }
            }
            if row.live {
                try await waitUntil { controller.hasLivePrimaryDocument }
            } else {
                let clock = ContinuousClock()
                let settled = clock.now.advanced(by: .seconds(1))
                while clock.now < settled {
                    XCTAssertFalse(controller.hasLivePrimaryDocument, row.name)
                    try await Task.sleep(for: .milliseconds(50))
                }
            }
        }
    }

    /// What counts as the instance's own live document for the device
    /// link's admission (#4510): a live commit, or the cached page once the
    /// instance positively served the same bytes at its own URL in this
    /// navigation generation. Connecting, a redirect to the same bytes, or a
    /// cached page left behind by a held live load does not count.
    @MainActor
    func testOnlyALiveOrPositivelyMatchedDocumentCountsAsLive() async throws {
        let cached = "<!doctype html><title>cached</title>"
        let rows: [(name: String, cache: Bool, signedIn: Bool, redirects: Bool, holdAfterCache: Bool, live: Bool, back: Bool)] = [
            ("live load", false, true, false, false, true, false),
            ("cached, matched", true, true, false, false, true, false),
            // Captured before the instance marked its Workbench: the fresh
            // answer's mark does not make the old copy one. (Its replacement
            // by the live page is held, so the old copy stays on screen.)
            ("cached without the mark, matched bytes", true, true, false, true, false, false),
            ("cached, same bytes behind a redirect", true, true, true, false, false, false),
            ("cached, sign-in needed, live load held", true, false, false, true, false, false),
            // Away to another live page and back: the cached document may
            // come back from WebKit's back-forward cache, with no response.
            ("cached, matched, away and back", true, true, false, false, true, true),
        ]
        for row in rows {
            let signedIn = row.signedIn
            let redirects = row.redirects
            let server = try LocalHTTPServer { request in
                switch request.path {
                case "/api/session":
                    return .json(signedIn ? #"{"authenticated":true}"# : #"{"remote":true,"authenticated":false}"#)
                case "/" where redirects:
                    return LocalHTTPResponse(status: 302, headers: [("Location", "/landing")], body: Data())
                case "/other":
                    return .html("<!doctype html><title>other</title>", headers: [("X-Avibe-Workbench", "1")])
                case "/", "/landing":
                    return .html(cached, headers: [("X-Avibe-Workbench", "1")])
                default:
                    return .status(404)
                }
            }
            let baseURL = try await server.start()
            defer { server.stop() }
            let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
            var cachedHeaders = ["Content-Type": "text/html; charset=utf-8"]
            if !row.name.contains("without the mark") { cachedHeaders["X-Avibe-Workbench"] = "1" }
            let page = RuntimeCachedPage(
                url: origin.url,
                headers: cachedHeaders,
                body: Data(cached.utf8),
                capturedAt: Date()
            )
            var gate = DirectLoadGate.open
            var connected = 0
            var events: [RuntimeNavigationEvent] = []
            let holdAfterCache = row.holdAfterCache
            let controller = WebViewController(
                instanceOrigin: origin,
                websiteDataStore: .nonPersistent(),
                directLoadGate: { gate },
                runtimeNavigationChanged: { event in
                    events.append(event)
                    if holdAfterCache, event.stage == .finished, event.fromCache { gate = .held }
                },
                pageCache: row.cache ? RuntimePageCacheAccess(load: { page }, store: { _ in }) : nil,
                cachedPageConnected: { connected += 1 },
                didStartLoading: {},
                didFinishLoading: {},
                didFailLoading: {}
            )
            let window = host(controller)
            defer { window.isHidden = true }
            try await waitUntil { events.contains { $0.stage == .finished } }
            if row.back {
                let webView = try primaryWebView(of: controller)
                try await waitUntil { controller.hasLivePrimaryDocument }
                // A mark only the cached page's own document carries.
                _ = try await webView.evaluateJavaScript("window.shownFromCache = true; true")
                var before = events.count
                _ = try await webView.evaluateJavaScript("location.href = '/other'; true")
                try await waitUntil { events.dropFirst(before).contains { $0.stage == .finished } }
                try await waitUntil { controller.hasLivePrimaryDocument }
                XCTAssertTrue(controller.hasLivePrimaryDocument, row.name)
                XCTAssertTrue(webView.canGoBack, row.name)
                before = events.count
                webView.goBack()
                try await waitUntil { events.dropFirst(before).contains { $0.stage == .finished } }
                // Restored as it was (the mark is there): no live document.
                // Loaded again from the instance: live.
                let restored = try await webView.evaluateJavaScript("window.shownFromCache === true") as? Bool
                if restored == true {
                    XCTAssertFalse(controller.hasLivePrimaryDocument, row.name)
                } else {
                    try await waitUntil { controller.hasLivePrimaryDocument }
                    XCTAssertTrue(controller.hasLivePrimaryDocument, row.name)
                }
            } else if row.live {
                try await waitUntil { controller.hasLivePrimaryDocument }
            } else {
                // Whatever the instance answered has been answered.
                try await waitUntil { connected == 1 || events.contains { $0.stage == .started && !$0.fromCache } }
                let clock = ContinuousClock()
                let settled = clock.now.advanced(by: .seconds(2))
                while clock.now < settled {
                    XCTAssertFalse(controller.hasLivePrimaryDocument, row.name)
                    try await Task.sleep(for: .milliseconds(50))
                }
                let webView = try primaryWebView(of: controller)
                let title = try await webView.evaluateJavaScript("document.title") as? String
                XCTAssertEqual(title, "cached", row.name)
            }
        }
    }

    /// A cached page of another build than the instance's is replaced by the
    /// live page through the load gate: held while the gate is held, with the
    /// cached page on screen and nothing failed, then made once when it
    /// opens. The same build is replaced once a launch: a second runtime of
    /// that instance showing the same stale page keeps it.
    @MainActor
    func testAStaleCachedPageIsReplacedOnceThroughTheLoadGate() async throws {
        let cached = "<!doctype html><title>cached</title>"
        let documents = LockedCounter()
        let server = try LocalHTTPServer { request in
            switch request.path {
            case "/api/session":
                return .json(#"{"authenticated":true}"#)
            case "/":
                _ = documents.next()
                return .html("<!doctype html><title>new build</title>")
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        let page = RuntimeCachedPage(
            url: origin.url,
            headers: ["Content-Type": "text/html; charset=utf-8"],
            body: Data(cached.utf8),
            capturedAt: Date()
        )
        var gate = DirectLoadGate.open
        var removed = 0
        var connected = 0
        var events: [RuntimeNavigationEvent] = []
        let controller = WebViewController(
            instanceOrigin: origin,
            websiteDataStore: .nonPersistent(),
            directLoadGate: { gate },
            runtimeNavigationChanged: { event in
                events.append(event)
                // The cached page is up: from here the gate is held (the
                // listener being bound again, say).
                if event.stage == .finished, event.fromCache { gate = .held }
            },
            pageCache: RuntimePageCacheAccess(load: { page }, store: { _ in }, remove: { removed += 1 }),
            cachedPageConnected: { connected += 1 },
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        let window = host(controller)
        defer { window.isHidden = true }
        try await waitUntil { connected == 1 }
        try await waitUntil { removed == 1 }
        // Held: the comparison's own fetch only, and the cached page stays.
        let clock = ContinuousClock()
        let quiet = clock.now.advanced(by: .seconds(1))
        while clock.now < quiet {
            try await Task.sleep(for: .milliseconds(50))
        }
        XCTAssertEqual(documents.count, 1)
        XCTAssertFalse(events.contains { !$0.fromCache && $0.stage != .finished })
        let webView = try primaryWebView(of: controller)
        var title = try await webView.evaluateJavaScript("document.title") as? String
        XCTAssertEqual(title, "cached")

        gate = .open
        controller.directAvailabilityDidChange()
        try await waitUntil { events.contains { $0.stage == .finished && !$0.fromCache } }
        title = try await webView.evaluateJavaScript("document.title") as? String
        XCTAssertEqual(title, "new build")
        // The comparison's fetch, the live load, and the capture of the live
        // page that follows it (`capturePage`).
        try await waitUntil { documents.count == 3 }
        XCTAssertFalse(events.contains { $0.stage == .failed })
        // Asked again, nothing more is loaded.
        controller.directAvailabilityDidChange()
        let after = clock.now.advanced(by: .seconds(1))
        while clock.now < after {
            try await Task.sleep(for: .milliseconds(50))
        }
        XCTAssertEqual(documents.count, 3)
        XCTAssertEqual(events.filter { $0.stage == .started && !$0.fromCache }.count, 1)

        // The same stale build again in this launch: kept.
        var secondConnected = 0
        var secondEvents: [RuntimeNavigationEvent] = []
        var secondRemoved = 0
        let second = WebViewController(
            instanceOrigin: origin,
            websiteDataStore: .nonPersistent(),
            runtimeNavigationChanged: { secondEvents.append($0) },
            pageCache: RuntimePageCacheAccess(load: { page }, store: { _ in }, remove: { secondRemoved += 1 }),
            cachedPageConnected: { secondConnected += 1 },
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        let secondWindow = host(second)
        defer { secondWindow.isHidden = true }
        try await waitUntil { secondConnected == 1 }
        try await waitUntil { secondRemoved == 1 }
        let settled = clock.now.advanced(by: .seconds(2))
        while clock.now < settled {
            try await Task.sleep(for: .milliseconds(50))
        }
        XCTAssertFalse(secondEvents.contains { $0.stage == .started && !$0.fromCache })
        title = try await primaryWebView(of: second).evaluateJavaScript("document.title") as? String
        XCTAssertEqual(title, "cached")
    }

    /// A replacement held by the gate past its window (15 s from the
    /// instance's answer) is given up: when the gate opens, the
    /// cached page stays and nothing more is loaded. Only the window differs
    /// from `testAStaleCachedPageIsReplacedOnceThroughTheLoadGate`, where the
    /// same opening replaces the page.
    @MainActor
    func testAReplacementHeldPastItsWindowIsGivenUp() async throws {
        let cached = "<!doctype html><title>cached</title>"
        let documents = LockedCounter()
        let server = try LocalHTTPServer { request in
            switch request.path {
            case "/api/session":
                return .json(#"{"authenticated":true}"#)
            case "/":
                _ = documents.next()
                return .html("<!doctype html><title>held build</title>")
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        let page = RuntimeCachedPage(
            url: origin.url,
            headers: ["Content-Type": "text/html; charset=utf-8"],
            body: Data(cached.utf8),
            capturedAt: Date()
        )
        var gate = DirectLoadGate.open
        var removed = 0
        var events: [RuntimeNavigationEvent] = []
        let controller = WebViewController(
            instanceOrigin: origin,
            websiteDataStore: .nonPersistent(),
            directLoadGate: { gate },
            runtimeNavigationChanged: { event in
                events.append(event)
                if event.stage == .finished, event.fromCache { gate = .held }
            },
            pageCache: RuntimePageCacheAccess(load: { page }, store: { _ in }, remove: { removed += 1 }),
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        let window = host(controller)
        defer { window.isHidden = true }
        try await waitUntil { removed == 1 }
        // Past the window, the gate opens: nothing is replaced.
        let clock = ContinuousClock()
        let past = clock.now.advanced(by: WebViewController.staleReplacementWindow + .milliseconds(500))
        while clock.now < past {
            try await Task.sleep(for: .milliseconds(50))
        }
        gate = .open
        controller.directAvailabilityDidChange()
        let settled = clock.now.advanced(by: .seconds(1))
        while clock.now < settled {
            try await Task.sleep(for: .milliseconds(50))
        }
        XCTAssertEqual(documents.count, 1, "only the comparison's own fetch")
        XCTAssertFalse(events.contains { $0.stage == .started && !$0.fromCache })
        let title = try await primaryWebView(of: controller).evaluateJavaScript("document.title") as? String
        XCTAssertEqual(title, "cached")
    }

    /// The Web UI's own declaration that it keeps its shell (a replayable
    /// outcome; ui/src/lib/bootSession.ts), as an inline script.
    private static let replayedShell =
        #"<script>document.documentElement.dataset.avibeReplayedShell = '1'</script>"#

    private static func markedCachedBody(head: String) -> String {
        #"<!doctype html><head><meta name="avibe-cached-shell" content="1" /><title>cached</title>"#
            + head + "</head>"
    }

    private static func markedCachedPage(_ origin: WebOrigin, head: String) -> RuntimeCachedPage {
        RuntimeCachedPage(
            url: origin.url,
            headers: ["Content-Type": "text/html; charset=utf-8"],
            body: Data(markedCachedBody(head: head).utf8),
            capturedAt: Date(),
            keepsShellUnreachable: true
        )
    }

    /// A cached page whose bytes keep their shell while the instance cannot
    /// be reached, and whose Web UI says it keeps it now, is uncovered; an
    /// unreachable instance does not replace it with a live load: it is
    /// asked again until it answers, which ends the open. A live navigation
    /// from it that never replaces it (a 204) leaves it uncovered and still
    /// asking. (An unmarked page's unreachable case is the covered probe's
    /// "no answer (unreachable)" row: it loads live.)
    @MainActor
    func testAMarkedCachedPageWaitsOutAnUnreachableInstance() async throws {
        let reachable = LockedFlag()
        let documents = LockedCounter()
        let server = try LocalHTTPServer { request in
            switch request.path {
            case "/api/session":
                return reachable.value ? .json(#"{"authenticated":true}"#) : .status(530)
            case "/":
                // The same build as the cached page: once connected, the
                // currency check finds it current and nothing replaces it.
                _ = documents.next()
                return .html(Self.markedCachedBody(head: Self.replayedShell))
            case "/no-content":
                return LocalHTTPResponse(
                    status: 204,
                    headers: [("Content-Type", "text/html; charset=utf-8")],
                    body: Data()
                )
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        let page = Self.markedCachedPage(origin, head: Self.replayedShell)
        var connected = 0
        var uncovered = 0
        var events: [RuntimeNavigationEvent] = []
        let controller = WebViewController(
            instanceOrigin: origin,
            websiteDataStore: .nonPersistent(),
            runtimeNavigationChanged: { events.append($0) },
            pageCache: RuntimePageCacheAccess(load: { page }, store: { _ in }),
            cachedPageConnected: { connected += 1 },
            cachedPageKeepsShell: { uncovered += 1 },
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        let window = host(controller)
        defer { window.isHidden = true }

        try await waitUntil { uncovered == 1 }
        XCTAssertTrue(events.contains { $0.stage == .finished && $0.fromCache })
        // A live navigation that never replaces the page.
        let webView = try primaryWebView(of: controller)
        _ = try await webView.evaluateJavaScript("location.href = '/no-content'; 0")
        try await waitUntil { events.contains { $0.stage == .started && !$0.fromCache } }
        // Unreachable for a while: no live load, nothing connected.
        let clock = ContinuousClock()
        let quiet = clock.now.advanced(by: .seconds(5))
        while clock.now < quiet {
            try await Task.sleep(for: .milliseconds(100))
        }
        XCTAssertEqual(documents.count, 0)
        XCTAssertEqual(connected, 0)
        let title = try await webView.evaluateJavaScript("document.title") as? String
        XCTAssertEqual(title, "cached")

        reachable.set(true)
        try await waitUntil { connected == 1 }
        // Connected without a live document (the currency check that follows
        // fetches the page's own URL, which is not a navigation).
        XCTAssertFalse(events.contains { $0.stage == .committed && !$0.fromCache })
        XCTAssertEqual(events.filter { $0.stage == .started && !$0.fromCache }.count, 1)
        XCTAssertEqual(uncovered, 1)
    }

    /// A marked page is uncovered only when its Web UI says it keeps its
    /// shell: without a replayable outcome (no declaration), or at its setup
    /// fallback (the outcome it had was refused), it stays covered and the
    /// instance loads live. An uncovered page that later falls to the setup
    /// fallback, which it would never leave, loads live as well.
    @MainActor
    func testAMarkedCachedPageWithoutAReplayedShellLoadsLive() async throws {
        let rows: [(name: String, head: String, uncovers: Bool)] = [
            ("no replayable outcome", "", false),
            ("at the setup fallback", Self.replayedShell + "<script>history.replaceState(null, '', '/setup')</script>", false),
            ("falls to the setup fallback later", Self.replayedShell, true),
        ]
        for row in rows {
            let documents = LockedCounter()
            let server = try LocalHTTPServer { request in
                switch request.path {
                case "/api/session":
                    return .status(530)
                case "/":
                    _ = documents.next()
                    return .html("<!doctype html><title>live</title>")
                default:
                    return .status(404)
                }
            }
            let baseURL = try await server.start()
            defer { server.stop() }
            let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
            let page = Self.markedCachedPage(origin, head: row.head)
            var connected = 0
            var uncovered = 0
            var events: [RuntimeNavigationEvent] = []
            let controller = WebViewController(
                instanceOrigin: origin,
                websiteDataStore: .nonPersistent(),
                runtimeNavigationChanged: { events.append($0) },
                pageCache: RuntimePageCacheAccess(load: { page }, store: { _ in }),
                cachedPageConnected: { connected += 1 },
                cachedPageKeepsShell: { uncovered += 1 },
                didStartLoading: {},
                didFinishLoading: {},
                didFailLoading: {}
            )
            let window = host(controller)
            defer { window.isHidden = true }
            // A row that does not reach a step says where it stood, and the
            // next row still runs.
            func reach(_ step: String, _ condition: @MainActor () -> Bool) async -> Bool {
                do {
                    try await waitUntil(condition)
                    return true
                } catch {
                    let path = try? await primaryWebView(of: controller)
                        .evaluateJavaScript("location.pathname + ' ' + document.title") as? String
                    XCTFail("""
                        \(row.name): did not reach "\(step)"; page \(path ?? "?"), \
                        documents \(documents.count), uncovered \(uncovered), connected \(connected), \
                        events \(events.map { "\($0.stage)\($0.fromCache ? "(cache)" : "")" })
                        """)
                    return false
                }
            }

            guard await reach("cached page loaded", { events.contains { $0.stage == .finished && $0.fromCache } }) else {
                continue
            }
            if row.uncovers {
                guard await reach("uncovered", { uncovered == 1 }) else { continue }
                XCTAssertEqual(documents.count, 0, row.name)
                // The Web UI's own move to its setup fallback (a replace, as
                // its router does).
                let moved = try await primaryWebView(of: controller).evaluateJavaScript(
                    "history.replaceState(null, '', '/setup'); location.pathname"
                ) as? String
                XCTAssertEqual(moved, "/setup", row.name)
            }
            // The live document, and then the capture's own fetch of it.
            guard await reach("live load", { documents.count >= 1 }) else { continue }
            XCTAssertTrue(events.contains { $0.stage == .started && !$0.fromCache }, row.name)
            XCTAssertEqual(uncovered, row.uncovers ? 1 : 0, row.name)
            XCTAssertEqual(connected, 0, row.name)
        }
    }

    // MARK: A departed instance address

    /// An address the account opened is forgotten, and what it stored
    /// removed, only after avibe.bot has answered twice without listing it,
    /// at least a day apart. One answer alone removes nothing (a wrong or
    /// empty list cannot delete an instance's local data); an address that
    /// is listed again, or opened again, starts over; a removal that fails
    /// is tried again; a WebKit store that is gone took its data with it.
    @MainActor
    func testADepartedAddressIsRemovedOnlyAfterTwoAnswersADayApart() async throws {
        let suite = "DepartedInstanceData.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        var clock = Date(timeIntervalSince1970: 1_800_000_000)
        var store = UUID()
        var removed: [String] = []
        var removalSucceeds = true
        let data = DepartedInstanceData(
            defaults: defaults,
            now: { clock },
            currentStore: { store },
            clean: { origin, accountID in
                removed.append("\(accountID) \(origin)")
                return removalSucceeds
            }
        )
        let one = "https://one.example"
        let two = "https://two.example"
        let hour: TimeInterval = 60 * 60
        // The record as it is kept, read from the test's own defaults.
        func entries(_ accountID: String) -> [String: DepartedInstanceData.Entry] {
            guard
                let stored = defaults.data(forKey: DepartedInstanceData.key),
                let ledger = try? JSONDecoder().decode(
                    [String: [String: DepartedInstanceData.Entry]].self, from: stored
                )
            else {
                return [:]
            }
            return ledger[accountID] ?? [:]
        }
        data.noteOpened(accountID: "a", origin: one, store: store)
        data.noteOpened(accountID: "a", origin: two, store: store)

        // Listed: nothing is counted.
        await data.reconcile(live: [one, two], accountID: "a")
        XCTAssertNil(entries("a")[one]?.missingSince)

        // Missing once, and again within the day: nothing is removed.
        await data.reconcile(live: [two], accountID: "a")
        XCTAssertEqual(entries("a")[one]?.missingSince, clock)
        clock += 23 * hour
        await data.reconcile(live: [two], accountID: "a")
        XCTAssertEqual(removed, [])

        // Listed again: it starts over.
        await data.reconcile(live: [one, two], accountID: "a")
        XCTAssertNil(entries("a")[one]?.missingSince)
        clock += 2 * hour
        await data.reconcile(live: [two], accountID: "a")
        XCTAssertEqual(removed, [])

        // Opened again: it starts over too.
        clock += 25 * hour
        data.noteOpened(accountID: "a", origin: one, store: store)
        await data.reconcile(live: [two], accountID: "a")
        XCTAssertEqual(removed, [])

        // Another account's answer counts nothing against this one's.
        clock += 25 * hour
        await data.reconcile(live: [], accountID: "b")
        XCTAssertEqual(removed, [])

        // Missing in a second answer a day later: removed. A removal that
        // fails keeps the address for the next answer.
        removalSucceeds = false
        await data.reconcile(live: [two], accountID: "a")
        XCTAssertEqual(removed, ["a \(one)"])
        XCTAssertNotNil(entries("a")[one])
        removalSucceeds = true
        await data.reconcile(live: [two], accountID: "a")
        XCTAssertEqual(removed, ["a \(one)", "a \(one)"])
        XCTAssertNil(entries("a")[one])
        XCTAssertNotNil(entries("a")[two])

        // An empty list is one answer like any other.
        await data.reconcile(live: [], accountID: "a")
        XCTAssertEqual(removed.count, 2)
        clock += 24 * hour
        await data.reconcile(live: [], accountID: "a")
        XCTAssertEqual(removed, ["a \(one)", "a \(one)", "a \(two)"])
        XCTAssertEqual(entries("a"), [:])

        // The store changed (a sign-out, another account): its data went
        // with it, so the record goes with no removal.
        data.noteOpened(accountID: "a", origin: one, store: store)
        store = UUID()
        await data.reconcile(live: [], accountID: "a")
        XCTAssertEqual(entries("a"), [:])
        XCTAssertEqual(removed.count, 3)

        // An answer that arrives while a removal runs decides about what is
        // left: an address it lists again is not removed, and starts over.
        data.noteOpened(accountID: "a", origin: one, store: store)
        data.noteOpened(accountID: "a", origin: two, store: store)
        await data.reconcile(live: [], accountID: "a")
        clock += 24 * hour
        var arrives: (() async -> Void)?
        let during = DepartedInstanceData(
            defaults: defaults,
            now: { clock },
            currentStore: { store },
            clean: { origin, _ in
                removed.append("during \(origin)")
                if let answer = arrives {
                    arrives = nil
                    await answer()
                }
                return true
            }
        )
        arrives = { await during.reconcile(live: [two], accountID: "a") }
        await during.reconcile(live: [], accountID: "a")
        XCTAssertEqual(removed.filter { $0.hasPrefix("during") }, ["during \(one)"])
        XCTAssertNil(entries("a")[one])
        XCTAssertEqual(
            entries("a")[two],
            DepartedInstanceData.Entry(store: store, missingSince: nil)
        )
    }

    /// The removal itself, in a WebKit store with two sibling addresses of
    /// one registrable domain (as two instances of an account are): the
    /// departed address loses its localStorage, IndexedDB, Cache Storage and
    /// cookies; the sibling keeps all of its own, and a cookie of the parent
    /// domain stays. No request reaches the address while it is cleaned.
    @MainActor
    func testOnlyTheDepartedAddressesStorageIsRemoved() async throws {
        // A persistent store, as the account's is. It is left after the
        // test: WebKit removes a store only on the main thread and once its
        // processes have let go of it (`DirectPathAppTests` has that
        // sequence for the App's stores); hosted runners are discarded.
        let store = WKWebsiteDataStore(forIdentifier: UUID())
        let departed = try XCTUnwrap(WebOrigin.parseConfigured("https://old-name.avibe-test.example"))
        let sibling = try XCTUnwrap(WebOrigin.parseConfigured("https://other-name.avibe-test.example"))

        func run(_ script: String, at url: URL) async throws -> String {
            let configuration = WKWebViewConfiguration()
            configuration.websiteDataStore = store
            let webView = WKWebView(frame: .zero, configuration: configuration)
            let loader = SimulatedPageLoader()
            webView.navigationDelegate = loader
            let response = try XCTUnwrap(HTTPURLResponse(
                url: url,
                statusCode: 200,
                httpVersion: "HTTP/1.1",
                headerFields: ["Content-Type": "text/html; charset=utf-8"]
            ))
            webView.loadSimulatedRequest(
                URLRequest(url: url),
                response: response,
                responseData: Data("<!doctype html><title>stored</title>".utf8)
            )
            try await loader.finished()
            let result = try await webView.callAsyncJavaScript(
                script, arguments: [:], in: nil, contentWorld: .page
            )
            return try XCTUnwrap(result as? String)
        }
        let seed = """
            localStorage.setItem("kept", "yes");
            await new Promise((resolve, reject) => {
              const open = indexedDB.open("conversations", 1);
              open.onupgradeneeded = () => open.result.createObjectStore("s");
              open.onerror = () => reject(open.error);
              open.onsuccess = () => {
                const tx = open.result.transaction("s", "readwrite");
                tx.objectStore("s").put("v", "k");
                tx.oncomplete = () => { open.result.close(); resolve(); };
                tx.onerror = () => reject(tx.error);
              };
            });
            const cache = await caches.open("pages");
            await cache.put("/page", new Response("x"));
            // A cookie the page sets, awaited until it is stored: one set
            // through `document.cookie` reaches the store only after the
            // script returns, and this page closes at once, so on a loaded
            // runner it could be lost before it was stored.
            if (!window.cookieStore) throw new Error("no Cookie Store API");
            await cookieStore.set({ name: "page_set", value: "1", path: "/", expires: Date.now() + 86400000 });
            return "seeded";
            """
        let read = """
            const databases = (await indexedDB.databases()).map((database) => database.name);
            const cacheNames = await caches.keys();
            return JSON.stringify([localStorage.getItem("kept"), databases, cacheNames, document.cookie]);
            """
        func httpOnlyCookie(_ name: String, domain: String) throws -> HTTPCookie {
            try XCTUnwrap(HTTPCookie(properties: [
                .name: name, .value: "1", .domain: domain, .path: "/",
                .secure: "TRUE", .expires: Date().addingTimeInterval(86_400),
                HTTPCookiePropertyKey("HttpOnly"): "TRUE",
            ]))
        }
        let cookies = store.httpCookieStore
        for origin in [departed, sibling] {
            let seeded = try await run(seed, at: origin.url)
            XCTAssertEqual(seeded, "seeded")
            try await cookies.setCookie(httpOnlyCookie("session", domain: origin.host))
        }
        try await cookies.setCookie(httpOnlyCookie("parent", domain: ".avibe-test.example"))
        let stored = #"["yes",["conversations"],["pages"],"page_set=1"]"#
        let before = try await run(read, at: departed.url)
        XCTAssertEqual(before, stored)

        // Asked right before anything is deleted: an address listed again
        // meanwhile keeps everything.
        var asked = 0
        let refused = await InstanceSiteDataCleaner.clean(
            origin: departed,
            in: store,
            stillWanted: {
                asked += 1
                return false
            }
        )
        XCTAssertFalse(refused)
        XCTAssertEqual(asked, 1)
        let untouched = try await run(read, at: departed.url)
        XCTAssertEqual(untouched, stored)
        let untouchedCookies = await cookies.allCookies().count
        XCTAssertEqual(untouchedCookies, 5)

        let cleaned = await InstanceSiteDataCleaner.clean(origin: departed, in: store)
        XCTAssertTrue(cleaned)

        let afterDeparted = try await run(read, at: departed.url)
        XCTAssertEqual(afterDeparted, #"[null,[],[],""]"#)
        let afterSibling = try await run(read, at: sibling.url)
        XCTAssertEqual(afterSibling, stored)
        let left = await cookies.allCookies().map { "\($0.name)@\($0.domain)" }.sorted()
        XCTAssertEqual(left, [
            "page_set@other-name.avibe-test.example",
            "parent@.avibe-test.example",
            "session@other-name.avibe-test.example",
        ])

        // A real local address: nothing is requested from it, neither by
        // the seeding pages (simulated) nor by the removal.
        let requests = LockedCounter()
        let server = try LocalHTTPServer { _ in
            _ = requests.next()
            return .status(404)
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let local = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        let seededLocal = try await run(seed, at: local.url)
        XCTAssertEqual(seededLocal, "seeded")
        let cleanedLocal = await InstanceSiteDataCleaner.clean(origin: local, in: store)
        XCTAssertTrue(cleanedLocal)
        let afterLocal = try await run(read, at: local.url)
        XCTAssertTrue(afterLocal.hasPrefix(#"[null,[],[],"#), afterLocal)
        try await Task.sleep(for: .seconds(1))
        XCTAssertEqual(requests.count, 0)
    }

    func testNavigationResponseDispositionTable() {
        struct Case {
            let status: Int?
            let isAttachment: Bool
            let canShowMIMEType: Bool
            let expected: NavigationResponseDisposition
        }

        let cases: [Case] = [
            // 200 OK
            Case(status: 200, isAttachment: false, canShowMIMEType: true, expected: .allow),
            Case(status: 200, isAttachment: false, canShowMIMEType: false, expected: .download),
            Case(status: 200, isAttachment: true, canShowMIMEType: true, expected: .download),
            Case(status: 200, isAttachment: true, canShowMIMEType: false, expected: .download),
            // 204 No Content
            Case(status: 204, isAttachment: false, canShowMIMEType: true, expected: .allow),
            Case(status: 204, isAttachment: false, canShowMIMEType: false, expected: .download),
            Case(status: 204, isAttachment: true, canShowMIMEType: true, expected: .download),
            Case(status: 204, isAttachment: true, canShowMIMEType: false, expected: .download),
            // 399 / 400 boundary
            Case(status: 399, isAttachment: false, canShowMIMEType: false, expected: .download),
            Case(status: 400, isAttachment: false, canShowMIMEType: false, expected: .fail),
            Case(status: 400, isAttachment: false, canShowMIMEType: true, expected: .allow),
            Case(status: 400, isAttachment: true, canShowMIMEType: false, expected: .download),
            // 404 Not Found
            Case(status: 404, isAttachment: false, canShowMIMEType: true, expected: .allow),
            Case(status: 404, isAttachment: false, canShowMIMEType: false, expected: .fail),
            Case(status: 404, isAttachment: true, canShowMIMEType: true, expected: .download),
            Case(status: 404, isAttachment: true, canShowMIMEType: false, expected: .download),
            // 500 Internal Server Error
            Case(status: 500, isAttachment: false, canShowMIMEType: true, expected: .allow),
            Case(status: 500, isAttachment: false, canShowMIMEType: false, expected: .fail),
            Case(status: 500, isAttachment: true, canShowMIMEType: true, expected: .download),
            Case(status: 500, isAttachment: true, canShowMIMEType: false, expected: .download),
            // No HTTP response (blob:, data:, etc.)
            Case(status: nil, isAttachment: false, canShowMIMEType: true, expected: .allow),
            Case(status: nil, isAttachment: false, canShowMIMEType: false, expected: .download),
            Case(status: nil, isAttachment: true, canShowMIMEType: true, expected: .download),
            Case(status: nil, isAttachment: true, canShowMIMEType: false, expected: .download),
        ]

        for row in cases {
            XCTAssertEqual(
                NavigationPolicy.responseDisposition(
                    httpStatusCode: row.status,
                    isAttachment: row.isAttachment,
                    canShowMIMEType: row.canShowMIMEType
                ),
                row.expected,
                "status=\(String(describing: row.status)) attachment=\(row.isAttachment) canShow=\(row.canShowMIMEType)"
            )
        }
    }

    @MainActor
    func testErrorResponseInPopupShowsFailureViewRetriesAndDoesNotDownload() async throws {
        let attempts = LockedCounter()
        let server = try LocalHTTPServer { request in
            if request.path == "/show/123/point" {
                let n = attempts.next()
                if n == 1 {
                    // First 404; Try Again should reach the server again.
                    return LocalHTTPResponse(
                        status: 404,
                        headers: [
                            ("X-Content-Type-Options", "nosniff"),
                            ("Cache-Control", "max-age=60"),
                        ],
                        body: Data()
                    )
                }
                if n == 2 {
                    return LocalHTTPResponse(
                        status: 404,
                        headers: [
                            ("X-Content-Type-Options", "nosniff"),
                            ("Cache-Control", "no-store"),
                        ],
                        body: Data()
                    )
                }
                return .html(
                    "<!doctype html><html><head><title>Recovered</title></head><body><h1>Recovered</h1></body></html>",
                    headers: [("Cache-Control", "no-store")]
                )
            }
            return .html("""
                <!doctype html>
                <html>
                <head><title>Workbench</title></head>
                <body>
                  <a id="open-missing" href="/show/123/point?form=b" target="_blank" rel="noopener noreferrer nofollow">Open</a>
                </body>
                </html>
                """)
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        let controller = makeRuntimeController(
            instanceOrigin: origin,
            navigationPolicy: NavigationPolicy(instanceOrigins: [origin])
        )
        let window = try await makeHomeIndicatorWindow(rootViewController: controller)
        defer {
            window.rootViewController?.dismiss(animated: false)
            _ = controller.invalidateForAccountTransition()
            window.rootViewController = nil
            window.isHidden = true
        }
        let primaryWebView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Workbench", in: primaryWebView)

        _ = try await primaryWebView.evaluateJavaScript(
            "document.querySelector('#open-missing').click()"
        )

        var popupNavigation: UINavigationController?
        try await waitUntil("Popup navigation controller appears") {
            popupNavigation = controller.presentedViewController as? UINavigationController
            return popupNavigation != nil
        }
        let nav = try XCTUnwrap(popupNavigation)
        let popupController = try XCTUnwrap(nav.topViewController)

        // Confirm the presented failure view never stalls the main actor (< 1 s).
        try await waitUntil("Failure hosting controller attached") {
            popupController.children.contains { $0 is UIHostingController<PopupLoadFailureView> }
        }
        let clock = ContinuousClock()
        let heartbeatEnd = clock.now.advanced(by: .seconds(1))
        var lastTick = clock.now
        var maxHeartbeatGapMs: Double = 0
        while clock.now < heartbeatEnd {
            try await Task.sleep(for: .milliseconds(20))
            let now = clock.now
            let elapsed = lastTick.duration(to: now)
            let gapMs = Double(elapsed.components.seconds) * 1000.0
                + Double(elapsed.components.attoseconds) / 1e15
            if gapMs > maxHeartbeatGapMs { maxHeartbeatGapMs = gapMs }
            lastTick = now
        }
        XCTAssertLessThan(
            maxHeartbeatGapMs,
            3000.0,
            "Popup failure view must not stall the main actor (max gap \(maxHeartbeatGapMs) ms)."
        )

        let expectedHost = try XCTUnwrap(baseURL.host)
        var failureHosting: UIHostingController<PopupLoadFailureView>?
        try await waitUntil("Popup shows failure view for failed host") {
            guard let hosting = popupController.children
                .compactMap({ $0 as? UIHostingController<PopupLoadFailureView> })
                .first,
                !hosting.view.isHidden
            else {
                return false
            }
            failureHosting = hosting
            return hosting.rootView.targetName == expectedHost && hosting.rootView.canRetry
        }
        let hosting = try XCTUnwrap(failureHosting)

        // Wait briefly to confirm no share sheet or external browser opens.
        try await Task.sleep(for: .milliseconds(400))
        XCTAssertNil(
            nav.presentedViewController,
            "An error response must not present a share sheet or external browser."
        )
        let childWebView = try XCTUnwrap(
            popupController.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        XCTAssertTrue(
            childWebView.accessibilityElementsHidden,
            "VoiceOver should not traverse the blank WebView under the failure view."
        )
        XCTAssertEqual(popupController.navigationItem.title, expectedHost)
        XCTAssertEqual(
            popupController.navigationItem.leftBarButtonItem?.title,
            String(localized: "common.done")
        )
        XCTAssertEqual(
            popupController.navigationItem.rightBarButtonItem?.title,
            String(localized: "browser.open_in_safari")
        )
        XCTAssertEqual(popupController.navigationItem.rightBarButtonItem?.isEnabled, true)

        // Capture light and dark appearances of the presented popup sheet.
        for (style, name) in [
            (UIUserInterfaceStyle.light, "popup-load-failure-light"),
            (UIUserInterfaceStyle.dark, "popup-load-failure-dark"),
        ] {
            window.overrideUserInterfaceStyle = style
            nav.view.layoutIfNeeded()
            try await Task.sleep(for: .milliseconds(200))
            let attachment = XCTAttachment(image: snapshot(of: window))
            attachment.name = name
            attachment.lifetime = .keepAlways
            add(attachment)
        }
        window.overrideUserInterfaceStyle = .unspecified

        // First "Try Again" hits another 404: the failure view returns.
        hosting.rootView.retry()

        try await waitUntil("Failed retry hits server again and keeps failure view visible") {
            attempts.count >= 2
                && !hosting.view.isHidden
                && hosting.rootView.targetName == expectedHost
                && hosting.rootView.canRetry
                && childWebView.accessibilityElementsHidden
        }

        // Second "Try Again" succeeds and clears the failure overlay.
        hosting.rootView.retry()

        try await waitForTitle("Recovered", in: childWebView)
        XCTAssertEqual(attempts.count, 3)
        XCTAssertFalse(childWebView.accessibilityElementsHidden)
        XCTAssertTrue(
            hosting.view.isHidden,
            "Failure overlay should clear after retry commits."
        )
    }

    @MainActor
    func testPopupLoadFailureViewAccessibilitySpacingAndLargeText() async throws {
        // Pure SwiftUI view check with no WKWebView alive while accessibility
        // automation is toggled on and off.
        let restoreAutomation = try enableAccessibilityAutomation()
        defer { restoreAutomation() }

        let forbiddenBody = String(localized: "browser.error.body")
        let defaultHost = UIHostingController(
            rootView: PopupLoadFailureView(
                targetName: "alice-app.avibe.bot",
                canRetry: true,
                retry: {}
            )
            .environment(\.locale, Locale(identifier: "en"))
        )
        let defaultWindow = try await makeHomeIndicatorWindow(rootViewController: defaultHost)
        defer {
            defaultWindow.rootViewController = nil
            defaultWindow.isHidden = true
        }
        var titleElement: NSObject?
        var retryElement: NSObject?
        try await waitUntil("PopupLoadFailureView renders default title and Retry") {
            defaultHost.view.layoutIfNeeded()
            let items = self.accessibilityItems(in: defaultHost.view)
            titleElement = items.first { $0.label == "Couldn't open alice-app.avibe.bot" }?.object
            retryElement = items.first { $0.label == "Try Again" }?.object
            return titleElement != nil && retryElement != nil
        }
        let shownLabels = accessibilityItems(in: defaultHost.view).map(\.label)
        XCTAssertFalse(
            shownLabels.contains(forbiddenBody),
            "Popup failure view must not show connection error copy: \(shownLabels)"
        )
        let titleControl = try XCTUnwrap(titleElement)
        let retryButtonForSpacing = try XCTUnwrap(retryElement)
        XCTAssertTrue(
            retryButtonForSpacing.accessibilityTraits.contains(.button),
            "Retry control must expose the .button VoiceOver trait."
        )
        let titleToRetryGap = retryButtonForSpacing.accessibilityFrame.minY
            - titleControl.accessibilityFrame.maxY
        print(String(format: "[SPACING] popup_title_to_retry_pt=%.1f", titleToRetryGap))
        XCTAssertGreaterThanOrEqual(
            titleToRetryGap,
            15.0,
            "Expected ~16 pt between title and Try Again (got \(titleToRetryGap) pt)."
        )
        XCTAssertLessThanOrEqual(
            titleToRetryGap,
            26.0,
            "Unexpectedly large gap between title and Try Again (got \(titleToRetryGap) pt)."
        )
        defaultWindow.rootViewController = nil
        defaultWindow.isHidden = true

        // Verify both languages and Large Text (Dynamic Type) layout & reachability.
        for (language, wantTitle, wantRetry) in [
            ("en", "Couldn't open alice-app.avibe.bot", "Try Again"),
            ("zh-Hans", "无法打开 alice-app.avibe.bot", "重试"),
        ] {
            var largeTextRetried = 0
            let hosting = UIHostingController(
                rootView: PopupLoadFailureView(
                    targetName: "alice-app.avibe.bot",
                    canRetry: true,
                    retry: { largeTextRetried += 1 }
                )
                .environment(\.locale, Locale(identifier: language))
                .environment(\.dynamicTypeSize, .accessibility3)
            )
            let previewWindow = try await makeHomeIndicatorWindow(rootViewController: hosting)
            defer {
                previewWindow.rootViewController = nil
                previewWindow.isHidden = true
            }
            var largeRetryElement: NSObject?
            try await waitUntil("[\(language)] PopupLoadFailureView renders localized labels") {
                hosting.view.layoutIfNeeded()
                let items = self.accessibilityItems(in: hosting.view)
                let hasTitle = items.contains { $0.label == wantTitle }
                largeRetryElement = items.first { $0.label == wantRetry }?.object
                return hasTitle && largeRetryElement != nil
            }
            let retryControl = try XCTUnwrap(largeRetryElement)
            XCTAssertTrue(retryControl.accessibilityTraits.contains(.button))
            let scrollView = try XCTUnwrap(
                findScrollView(in: hosting.view),
                "[\(language)] PopupLoadFailureView must host content in a scroll view for Large Text"
            )
            scrollView.layoutIfNeeded()
            let screenFrame = retryControl.accessibilityFrame
            XCTAssertGreaterThan(screenFrame.width, 0)
            XCTAssertGreaterThan(screenFrame.height, 0)
            let frameInWindow = previewWindow.convert(screenFrame, from: nil)
            let frameInScroll = scrollView.convert(frameInWindow, from: previewWindow)
            XCTAssertGreaterThan(frameInScroll.width, 0)
            XCTAssertGreaterThan(frameInScroll.height, 0)
            XCTAssertGreaterThanOrEqual(
                frameInScroll.minY,
                -1,
                "[\(language)] Retry frame minY \(frameInScroll) must lie inside scroll content \(scrollView.contentSize)"
            )
            XCTAssertLessThanOrEqual(
                frameInScroll.maxY,
                max(scrollView.contentSize.height, scrollView.bounds.height) + 1,
                "[\(language)] Retry frame maxY \(frameInScroll) must lie inside scroll content \(scrollView.contentSize)"
            )
            XCTAssertGreaterThanOrEqual(frameInScroll.minX, -1)
            XCTAssertLessThanOrEqual(
                frameInScroll.maxX,
                max(scrollView.contentSize.width, scrollView.bounds.width) + 1
            )
            XCTAssertTrue(retryControl.accessibilityActivate())
            XCTAssertEqual(largeTextRetried, 1, "[\(language)] Retry must be reachable at Large Text")
            XCTAssertGreaterThan(hosting.view.bounds.height, 0)
        }
    }

    @MainActor
    func testErrorResponseInPopupWithCommittedPageShowsAlertKeepsPageAndRepeatTapWorks() async throws {
        let brokenAttempts = LockedCounter()
        let server = try LocalHTTPServer { request in
            switch request.path {
            case "/page":
                return .html("""
                    <!doctype html>
                    <html>
                    <head><title>Committed Page</title></head>
                    <body>
                      <input id="note" type="text" value="" />
                      <a id="broken" href="/show/broken/point">Broken</a>
                    </body>
                    </html>
                    """, headers: [("Cache-Control", "no-store")])
            case "/show/broken/point":
                let n = brokenAttempts.next()
                if n == 1 {
                    return LocalHTTPResponse(
                        status: 404,
                        headers: [
                            ("X-Content-Type-Options", "nosniff"),
                            ("Cache-Control", "no-store"),
                        ],
                        body: Data()
                    )
                }
                return .html(
                    "<!doctype html><html><head><title>Loaded After Repeat Tap</title></head><body>OK</body></html>",
                    headers: [("Cache-Control", "no-store")]
                )
            default:
                return .html("""
                    <!doctype html><html><head><title>Workbench</title></head><body>
                      <a id="open-page" href="/page" target="_blank" rel="noopener noreferrer nofollow">Open</a>
                    </body></html>
                    """)
            }
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        let controller = makeRuntimeController(
            instanceOrigin: origin,
            navigationPolicy: NavigationPolicy(instanceOrigins: [origin])
        )
        let window = try await makeHomeIndicatorWindow(rootViewController: controller)
        defer {
            window.rootViewController?.dismiss(animated: false)
            _ = controller.invalidateForAccountTransition()
            window.rootViewController = nil
            window.isHidden = true
        }
        let primaryWebView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Workbench", in: primaryWebView)

        // Open popup and let it commit a real page.
        _ = try await primaryWebView.evaluateJavaScript(
            "document.querySelector('#open-page').click()"
        )
        var popupNavigation: UINavigationController?
        try await waitUntil("Popup presented") {
            popupNavigation = controller.presentedViewController as? UINavigationController
            return popupNavigation != nil
        }
        let nav = try XCTUnwrap(popupNavigation)
        let popupController = try XCTUnwrap(nav.topViewController)
        let childWebView = try XCTUnwrap(
            popupController.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Committed Page", in: childWebView)
        try await waitUntil("Popup presentation settled") { !nav.isBeingPresented }

        // Type into a field on the committed page.
        _ = try await childWebView.evaluateJavaScript(
            "document.querySelector('#note').value = 'keep me'"
        )

        let expectedHost = try XCTUnwrap(baseURL.host)
        let expectedTitle = String(
            format: String(
                localized: LocalizedStringResource("runtime.open.phase.failed.named")
            ),
            expectedHost
        )
        let expectedDismiss = String(
            localized: LocalizedStringResource("runtime.open.timeout.dismiss")
        )

        // Tap broken link (attempt 1 -> 404): single-button Dismiss alert appears, page stays, no full overlay.
        _ = try await childWebView.evaluateJavaScript(
            "document.querySelector('#broken').click()"
        )
        var alert: UIAlertController?
        try await waitUntil("Alert appears on committed popup") {
            alert = popupController.presentedViewController as? UIAlertController
            return alert != nil
        }
        let firstAlert = try XCTUnwrap(alert)
        XCTAssertEqual(firstAlert.title, expectedTitle)
        XCTAssertNil(firstAlert.message)
        XCTAssertEqual(firstAlert.actions.map(\.title), [expectedDismiss])
        XCTAssertTrue(
            popupController.children.isEmpty,
            "Popup with a committed page must not add a full-screen failure overlay."
        )
        // Wait for WebKit's provisional navigation cancellation to roll the URL back to /page.
        try await waitUntil("Child WebView URL returns to /page after cancelled 404") {
            childWebView.url?.path == "/page"
        }
        XCTAssertEqual(popupController.navigationItem.rightBarButtonItem?.isEnabled, true)

        // Dismiss the alert once its presentation animation has settled: committed page and typed field stay untouched.
        try await waitUntil("First alert presentation settled") { !firstAlert.isBeingPresented }
        let dismissAction = try XCTUnwrap(firstAlert.actions.first { $0.title == expectedDismiss })
        try await invokeAlertAction(dismissAction, on: firstAlert, presenter: popupController)
        let noteAfterDismiss = try await childWebView.evaluateJavaScript(
            "document.querySelector('#note').value"
        ) as? String
        XCTAssertEqual(noteAfterDismiss, "keep me")
        let titleAfterDismiss = try await childWebView.evaluateJavaScript("document.title") as? String
        XCTAssertEqual(titleAfterDismiss, "Committed Page")

        // Capture long-host single-button alert in English light, Chinese light, and English dark,
        // verifying Dismiss / 关闭 stays on one line and whole.
        let longHostURL = try XCTUnwrap(
            URL(string: "https://a-rather-long-instance-name-for-a-test-app.avibe.bot/show/1/point?form=b")
        )
        for (language, style, name, expectedButton) in [
            ("en", UIUserInterfaceStyle.light, "popup-committed-page-alert-en-light", "Dismiss"),
            ("zh-Hans", UIUserInterfaceStyle.light, "popup-committed-page-alert-zh-light", "关闭"),
            ("en", UIUserInterfaceStyle.dark, "popup-committed-page-alert-en-dark", "Dismiss"),
        ] {
            window.overrideUserInterfaceStyle = style
            let longAlert = PopupLoadFailureAlert.make(
                for: longHostURL,
                locale: Locale(identifier: language),
                onDismiss: {}
            )
            popupController.present(longAlert, animated: false)
            try await waitUntil("[\(name)] long-host alert presented") {
                popupController.presentedViewController === longAlert && !longAlert.isBeingPresented
            }
            longAlert.view.layoutIfNeeded()
            try await Task.sleep(for: .milliseconds(200))

            let labels = allLabels(in: longAlert.view)
            let buttonLabel = try XCTUnwrap(
                labels.first { $0.text == expectedButton },
                "[\(name)] missing alert button label \(expectedButton) in \(labels.compactMap(\.text))"
            )
            XCTAssertGreaterThanOrEqual(
                buttonLabel.bounds.width,
                buttonLabel.intrinsicContentSize.width - 1.0,
                "[\(name)] button \(expectedButton) was truncated: width=\(buttonLabel.bounds.width) intrinsic=\(buttonLabel.intrinsicContentSize.width)"
            )
            XCTAssertLessThanOrEqual(
                buttonLabel.bounds.height,
                buttonLabel.font.lineHeight * 1.5,
                "[\(name)] button \(expectedButton) wrapped onto multiple lines: height=\(buttonLabel.bounds.height) lineHeight=\(buttonLabel.font.lineHeight)"
            )

            let attachment = XCTAttachment(image: snapshot(of: window))
            attachment.name = name
            attachment.lifetime = .keepAlways
            add(attachment)

            longAlert.dismiss(animated: false)
            try await waitUntil("[\(name)] long-host alert dismissed") {
                popupController.presentedViewController == nil
            }
        }
        window.overrideUserInterfaceStyle = .unspecified

        // Tapping the link again after Dismiss works and loads the recovered page.
        _ = try await childWebView.evaluateJavaScript(
            "document.querySelector('#broken').click()"
        )
        try await waitForTitle("Loaded After Repeat Tap", in: childWebView)
        XCTAssertEqual(brokenAttempts.count, 2)
    }

    @MainActor
    func testPrimaryProcessTerminationDiscardsPopupWithPresentedAlert() async throws {
        let server = try LocalHTTPServer { request in
            switch request.path {
            case "/page":
                return .html("""
                    <!doctype html>
                    <html>
                    <head><title>Committed Page</title></head>
                    <body>
                      <a id="broken" href="/show/broken/point">Broken</a>
                    </body>
                    </html>
                    """, headers: [("Cache-Control", "no-store")])
            case "/show/broken/point":
                return LocalHTTPResponse(
                    status: 404,
                    headers: [
                        ("X-Content-Type-Options", "nosniff"),
                        ("Cache-Control", "no-store"),
                    ],
                    body: Data()
                )
            default:
                return .html("""
                    <!doctype html><html><head><title>Workbench</title></head><body>
                      <a id="open-page" href="/page" target="_blank" rel="noopener noreferrer nofollow">Open</a>
                    </body></html>
                    """)
            }
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        let controller = makeRuntimeController(
            instanceOrigin: origin,
            navigationPolicy: NavigationPolicy(instanceOrigins: [origin])
        )
        let window = try await makeHomeIndicatorWindow(rootViewController: controller)
        defer {
            window.rootViewController?.dismiss(animated: false)
            _ = controller.invalidateForAccountTransition()
            window.rootViewController = nil
            window.isHidden = true
        }
        let primaryWebView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Workbench", in: primaryWebView)

        // 1. Committed popup with HTTP error alert up -> primary process terminates -> nothing left presented.
        _ = try await primaryWebView.evaluateJavaScript(
            "document.querySelector('#open-page').click()"
        )
        var popupNavigation: UINavigationController?
        try await waitUntil("Popup 1 presented") {
            popupNavigation = controller.presentedViewController as? UINavigationController
            return popupNavigation != nil
        }
        var nav = try XCTUnwrap(popupNavigation)
        var popupController = try XCTUnwrap(nav.topViewController)
        var childWebView = try XCTUnwrap(
            popupController.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Committed Page", in: childWebView)
        try await waitUntil("Popup 1 presentation settled") { !nav.isBeingPresented }
        _ = try await childWebView.evaluateJavaScript(
            "document.querySelector('#broken').click()"
        )
        try await waitUntil("HTTP error alert presented on popup 1") {
            popupController.presentedViewController is UIAlertController
        }
        try await waitUntil("HTTP error alert presentation settled") {
            popupController.presentedViewController?.isBeingPresented == false
        }
        controller.webViewWebContentProcessDidTerminate(primaryWebView)
        try await waitUntil("Nothing presented after primary termination with HTTP error alert") {
            controller.presentedViewController == nil
        }
        try await waitForTitle("Workbench", in: primaryWebView)

        // 2. Committed popup with page's own JavaScript alert up -> primary process terminates -> nothing left presented.
        _ = try await primaryWebView.evaluateJavaScript(
            "document.querySelector('#open-page').click()"
        )
        popupNavigation = nil
        try await waitUntil("Popup 2 presented") {
            popupNavigation = controller.presentedViewController as? UINavigationController
            return popupNavigation != nil
        }
        nav = try XCTUnwrap(popupNavigation)
        popupController = try XCTUnwrap(nav.topViewController)
        childWebView = try XCTUnwrap(
            popupController.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Committed Page", in: childWebView)
        try await waitUntil("Popup 2 presentation settled") { !nav.isBeingPresented }
        _ = try await childWebView.evaluateJavaScript(
            "setTimeout(() => alert('from page'), 0)"
        )
        try await waitUntil("JS alert presented on popup 2") {
            popupController.presentedViewController is UIAlertController
        }
        try await waitUntil("JS alert presentation settled") {
            popupController.presentedViewController?.isBeingPresented == false
        }
        controller.webViewWebContentProcessDidTerminate(primaryWebView)
        try await waitUntil("Nothing presented after primary termination with JS alert") {
            controller.presentedViewController == nil
        }
        try await waitForTitle("Workbench", in: primaryWebView)

        // 3. Two dialogs stacked (HTTP error alert + page confirm() on top of it) ->
        //    primary process terminates -> presenter dismisses popup and both dialogs together.
        _ = try await primaryWebView.evaluateJavaScript(
            "document.querySelector('#open-page').click()"
        )
        popupNavigation = nil
        try await waitUntil("Popup 3 presented") {
            popupNavigation = controller.presentedViewController as? UINavigationController
            return popupNavigation != nil
        }
        nav = try XCTUnwrap(popupNavigation)
        popupController = try XCTUnwrap(nav.topViewController)
        childWebView = try XCTUnwrap(
            popupController.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Committed Page", in: childWebView)
        try await waitUntil("Popup 3 presentation settled") { !nav.isBeingPresented }
        _ = try await childWebView.evaluateJavaScript(
            "document.querySelector('#broken').click()"
        )
        try await waitUntil("HTTP error alert presented on popup 3") {
            popupController.presentedViewController is UIAlertController
        }
        let lowerAlert = try XCTUnwrap(popupController.presentedViewController as? UIAlertController)
        try await waitUntil("Lower alert presentation settled") {
            !lowerAlert.isBeingPresented
        }
        _ = try await childWebView.evaluateJavaScript(
            "setTimeout(() => confirm('stacked'), 0)"
        )
        try await waitUntil("Stacked confirm() alert presented above HTTP error alert") {
            lowerAlert.presentedViewController is UIAlertController
        }
        try await waitUntil("Upper confirm() alert presentation settled") {
            lowerAlert.presentedViewController?.isBeingPresented == false
        }
        controller.webViewWebContentProcessDidTerminate(primaryWebView)
        try await waitUntil("Nothing presented after primary termination with stacked alerts") {
            controller.presentedViewController == nil
        }
    }

    @MainActor
    func testClosingUpperNestedPopupLeavesLowerPopupUsableAndClosable() async throws {
        let server = try LocalHTTPServer { request in
            switch request.path {
            case "/lower":
                return .html("""
                    <!doctype html>
                    <html>
                    <head><title>Lower Popup</title></head>
                    <body>
                      <input id="lower-input" type="text" value="" />
                      <a id="open-upper" href="/upper" target="_blank" rel="noopener noreferrer nofollow">Upper</a>
                    </body>
                    </html>
                    """, headers: [("Cache-Control", "no-store")])
            case "/upper":
                return .html(
                    "<!doctype html><html><head><title>Upper Popup</title></head><body>Upper</body></html>",
                    headers: [("Cache-Control", "no-store")]
                )
            default:
                return .html("""
                    <!doctype html><html><head><title>Workbench</title></head><body>
                      <a id="open-lower" href="/lower" target="_blank" rel="noopener noreferrer nofollow">Lower</a>
                    </body></html>
                    """)
            }
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        let controller = makeRuntimeController(
            instanceOrigin: origin,
            navigationPolicy: NavigationPolicy(instanceOrigins: [origin])
        )
        let window = try await makeHomeIndicatorWindow(rootViewController: controller)
        defer {
            window.rootViewController?.dismiss(animated: false)
            _ = controller.invalidateForAccountTransition()
            window.rootViewController = nil
            window.isHidden = true
        }
        let primaryWebView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Workbench", in: primaryWebView)

        // Open lower popup from Workbench.
        _ = try await primaryWebView.evaluateJavaScript(
            "document.querySelector('#open-lower').click()"
        )
        var lowerNav: UINavigationController?
        try await waitUntil("Lower popup presented") {
            lowerNav = controller.presentedViewController as? UINavigationController
            return lowerNav != nil
        }
        let nav1 = try XCTUnwrap(lowerNav)
        let lowerController = try XCTUnwrap(nav1.topViewController)
        var lowerWebView: WKWebView?
        try await waitUntil("Lower popup WebView attached") {
            guard let view = lowerController.viewIfLoaded, view.window != nil,
                  let webView = view.subviews.compactMap({ $0 as? WKWebView }).first
            else {
                return false
            }
            lowerWebView = webView
            return true
        }
        let lowerWV = try XCTUnwrap(lowerWebView)
        try await waitForTitle("Lower Popup", in: lowerWV)
        try await waitUntil("Lower popup presentation settled") { !nav1.isBeingPresented }
        _ = try await lowerWV.evaluateJavaScript(
            "document.querySelector('#lower-input').value = 'still alive'"
        )

        // Open upper popup from lower popup.
        _ = try await lowerWV.evaluateJavaScript(
            "document.querySelector('#open-upper').click()"
        )
        var upperNav: UINavigationController?
        try await waitUntil("Upper nested popup presented") {
            upperNav = nav1.presentedViewController as? UINavigationController
            return upperNav != nil
        }
        let nav2 = try XCTUnwrap(upperNav)
        let upperController = try XCTUnwrap(nav2.topViewController)
        var upperWebView: WKWebView?
        try await waitUntil("Upper popup WebView attached") {
            guard let view = upperController.viewIfLoaded, view.window != nil,
                  let webView = view.subviews.compactMap({ $0 as? WKWebView }).first
            else {
                return false
            }
            upperWebView = webView
            return true
        }
        try await waitForTitle("Upper Popup", in: try XCTUnwrap(upperWebView))
        try await waitUntil("Upper popup presentation settled") { !nav2.isBeingPresented }

        // Tap Done on the upper popup: upper goes away, lower stays standing and usable.
        let upperDone = try XCTUnwrap(upperController.navigationItem.leftBarButtonItem)
        let upperAction = try XCTUnwrap(upperDone.action)
        _ = (upperDone.target as AnyObject?)?.perform(upperAction, with: upperDone)
        try await waitUntil("Upper popup closed while lower remains") {
            nav1.presentedViewController == nil && controller.presentedViewController === nav1
        }
        let survived = try await lowerWV.evaluateJavaScript(
            "document.querySelector('#lower-input').value"
        ) as? String
        XCTAssertEqual(survived, "still alive")

        // Tap Done on the lower popup: closes cleanly.
        let lowerDone = try XCTUnwrap(lowerController.navigationItem.leftBarButtonItem)
        let lowerAction = try XCTUnwrap(lowerDone.action)
        _ = (lowerDone.target as AnyObject?)?.perform(lowerAction, with: lowerDone)
        try await waitUntil("Lower popup closed cleanly") {
            controller.presentedViewController == nil
        }
    }

    @MainActor
    func testClosingPopupDuringRetryIgnoresLateResponse() async throws {
        let attempts = LockedCounter()
        let retryRequestArrived = FixtureEvent(description: "retry request reached server before headers")
        let releaseRetry = DispatchSemaphore(value: 0)
        let server = try LocalHTTPServer { request in
            if request.path == "/show/slow/point" {
                let n = attempts.next()
                if n == 1 {
                    return LocalHTTPResponse(
                        status: 404,
                        headers: [
                            ("X-Content-Type-Options", "nosniff"),
                            ("Cache-Control", "no-store"),
                        ],
                        body: Data()
                    )
                }
                // Hold BEFORE returning headers so the 404 genuinely arrives after the popup closes.
                retryRequestArrived.signal()
                releaseRetry.wait()
                return LocalHTTPResponse(
                    status: 404,
                    headers: [
                        ("X-Content-Type-Options", "nosniff"),
                        ("Cache-Control", "no-store"),
                    ],
                    body: Data()
                )
            }
            return .html("""
                <!doctype html><html><head><title>Workbench</title></head><body>
                  <a id="open-slow" href="/show/slow/point" target="_blank" rel="noopener noreferrer nofollow">Open</a>
                </body></html>
                """)
        }
        let baseURL = try await server.start()
        defer { releaseRetry.signal(); server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        let controller = makeRuntimeController(
            instanceOrigin: origin,
            navigationPolicy: NavigationPolicy(instanceOrigins: [origin])
        )
        let window = try await makeHomeIndicatorWindow(rootViewController: controller)
        defer {
            window.rootViewController?.dismiss(animated: false)
            _ = controller.invalidateForAccountTransition()
            window.rootViewController = nil
            window.isHidden = true
        }
        let primaryWebView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        try await waitForTitle("Workbench", in: primaryWebView)

        _ = try await primaryWebView.evaluateJavaScript(
            "document.querySelector('#open-slow').click()"
        )
        var popupNavigation: UINavigationController?
        try await waitUntil("Popup appears") {
            popupNavigation = controller.presentedViewController as? UINavigationController
            return popupNavigation != nil
        }
        let nav = try XCTUnwrap(popupNavigation)
        let popupController = try XCTUnwrap(nav.topViewController)
        var failureHosting: UIHostingController<PopupLoadFailureView>?
        try await waitUntil("Popup shows failure view with Retry") {
            guard let hosting = popupController.children
                .compactMap({ $0 as? UIHostingController<PopupLoadFailureView> })
                .first,
                !hosting.view.isHidden,
                hosting.rootView.canRetry
            else {
                return false
            }
            failureHosting = hosting
            return true
        }

        // Start retry; server holds before headers while we close the popup.
        try XCTUnwrap(failureHosting).rootView.retry()
        await fulfillment(of: [retryRequestArrived.expectation], timeout: 15)

        try await waitUntil("Popup presentation settled before dismiss") { !nav.isBeingPresented }
        let done = try XCTUnwrap(popupController.navigationItem.leftBarButtonItem)
        let doneAction = try XCTUnwrap(done.action)
        _ = (done.target as AnyObject?)?.perform(doneAction, with: done)
        try await waitUntil("Popup dismissed") {
            controller.presentedViewController == nil && !nav.isBeingDismissed
        }
        releaseRetry.signal()
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertNil(
            controller.presentedViewController,
            "Closing popup during retry must ignore the late response."
        )
    }

    @MainActor
    func testUserNavigationErrorDuringStaleReplacementStillEndsAsFailed() async throws {
        let cached = "<!doctype html><title>cached</title>"
        let rootLoads = LockedCounter()
        let releaseReplacement = DispatchSemaphore(value: 0)
        // LocalHTTPServer sends up to 65,536 body bytes with the headers, so A
        // is not held before commit; user navigation B starts in the turn after
        // A starts and normally wins the race, verified by cacheRemoved == 1
        // and no non-cache .committed before B fails.
        let replacementBody = Data("<!doctype html><title>replaced</title>".utf8)
        let server = try LocalHTTPServer { request in
            switch request.path {
            case "/api/session":
                return .json(#"{"authenticated":true}"#)
            case "/":
                let n = rootLoads.next()
                if n == 1 {
                    return .html("<!doctype html><title>new build</title>")
                }
                return LocalHTTPResponse(
                    status: 200,
                    headers: [
                        ("Content-Type", "text/html; charset=utf-8"),
                        ("Cache-Control", "no-store"),
                    ],
                    body: replacementBody,
                    bodyRelease: releaseReplacement
                )
            case "/user-missing":
                return LocalHTTPResponse(
                    status: 404,
                    headers: [
                        ("X-Content-Type-Options", "nosniff"),
                        ("Cache-Control", "no-store"),
                    ],
                    body: Data()
                )
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        defer { releaseReplacement.signal(); server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        let page = RuntimeCachedPage(
            url: origin.url,
            headers: ["Content-Type": "text/html; charset=utf-8"],
            body: Data(cached.utf8),
            capturedAt: Date()
        )
        var events: [RuntimeNavigationEvent] = []
        var failCallbacks = 0
        var cacheRemoved = 0
        var startedUserNavigation = false
        var controllerRef: WebViewController?
        let controller = WebViewController(
            instanceOrigin: origin,
            websiteDataStore: .nonPersistent(),
            runtimeNavigationChanged: { event in
                events.append(event)
                // As soon as stale replacement A starts, supersede it with
                // the user's own navigation B so A cancels (leaving
                // `staleReplacementNavigation` pointing at A) while B gets 404.
                if !startedUserNavigation, event.stage == .started, !event.fromCache,
                   let controller = controllerRef,
                   let webView = controller.view.subviews.compactMap({ $0 as? WKWebView }).first {
                    startedUserNavigation = true
                    DispatchQueue.main.async {
                        webView.load(URLRequest(url: baseURL.appendingPathComponent("user-missing")))
                    }
                }
            },
            pageCache: RuntimePageCacheAccess(load: { page }, store: { _ in }, remove: { cacheRemoved += 1 }),
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: { failCallbacks += 1 }
        )
        controllerRef = controller
        let window = host(controller)
        defer { window.isHidden = true }

        try await waitUntil("User navigation B settles as failed instead of being treated as stale replacement A") {
            startedUserNavigation
                && failCallbacks == 1
                && events.contains { $0.stage == .failed && $0.receivedHTTPResponse }
        }
        XCTAssertEqual(cacheRemoved, 1, "Cache remove must have run once for the stale cached page.")
        XCTAssertFalse(
            events.contains { !$0.fromCache && $0.stage == .committed },
            "No non-cache navigation should have committed before user navigation B failed: \(events)"
        )
        XCTAssertEqual(failCallbacks, 1)
    }

    @MainActor
    func testErrorResponseInPrimaryMainFrameSettlesAsFailedAndDoesNotDownload() async throws {
        let server = try LocalHTTPServer { _ in
            LocalHTTPResponse(
                status: 404,
                headers: [
                    ("X-Content-Type-Options", "nosniff"),
                    ("Cache-Control", "no-store"),
                ],
                body: Data()
            )
        }
        let baseURL = try await server.start()
        defer { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))

        var events: [RuntimeNavigationEvent] = []
        var failCallbacks = 0
        let controller = WebViewController(
            instanceOrigin: origin,
            websiteDataStore: .nonPersistent(),
            navigationPolicy: NavigationPolicy(instanceOrigins: [origin]),
            runtimeNavigationChanged: { event in
                events.append(event)
            },
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {
                failCallbacks += 1
            }
        )
        let window = host(controller)
        defer {
            window.rootViewController?.dismiss(animated: false)
            window.rootViewController = nil
            window.isHidden = true
        }

        try await waitUntil("Primary navigation settles as failed") {
            failCallbacks > 0 && events.contains(where: { $0.stage == .failed })
        }
        try await Task.sleep(for: .milliseconds(300))

        XCTAssertEqual(failCallbacks, 1, "didFailLoading must fire exactly once.")
        let failedEvents = events.filter { $0.stage == .failed }
        XCTAssertEqual(failedEvents.count, 1, "Primary navigation must settle once as .failed: \(events)")
        XCTAssertEqual(failedEvents.first?.destination, .instance)
        XCTAssertEqual(failedEvents.first?.receivedHTTPResponse, true)
        XCTAssertNil(
            controller.presentedViewController,
            "Primary 404 response must not present a share sheet or external browser."
        )
    }

    @MainActor
    private func accessibilityItems(
        in root: NSObject
    ) -> [(label: String, object: NSObject)] {
        var found: [(label: String, object: NSObject)] = []
        var visited = Set<ObjectIdentifier>()
        func visit(_ object: NSObject, depth: Int) {
            guard
                depth < 64,
                !(object is WKWebView),
                visited.insert(ObjectIdentifier(object)).inserted
            else {
                return
            }
            if let view = object as? UIView, view.isHidden || view.alpha < 0.01 {
                return
            }
            if object.isAccessibilityElement {
                found.append((object.accessibilityLabel ?? "", object))
            }
            if let children = object.accessibilityElements as? [NSObject], !children.isEmpty {
                for child in children {
                    visit(child, depth: depth + 1)
                }
            } else {
                let count = object.accessibilityElementCount()
                if count != NSNotFound, count > 0 {
                    for index in 0..<count {
                        if let child = object.accessibilityElement(at: index) as? NSObject {
                            visit(child, depth: depth + 1)
                        }
                    }
                }
            }
            if let view = object as? UIView {
                for subview in view.subviews {
                    visit(subview, depth: depth + 1)
                }
            }
        }
        visit(root, depth: 0)
        return found
    }

    @MainActor
    private func allLabels(in view: UIView) -> [UILabel] {
        var result: [UILabel] = []
        if let label = view as? UILabel {
            result.append(label)
        }
        for subview in view.subviews {
            result.append(contentsOf: allLabels(in: subview))
        }
        return result
    }

    @MainActor
    private func findScrollView(in view: UIView) -> UIScrollView? {
        if let scrollView = view as? UIScrollView, !(view is WKWebView) {
            return scrollView
        }
        for subview in view.subviews {
            if let found = findScrollView(in: subview) {
                return found
            }
        }
        return nil
    }

    @MainActor
    private func invokeAlertAction(
        _ action: UIAlertAction,
        on alert: UIAlertController,
        presenter: UIViewController
    ) async throws {
        try await waitUntil("Alert presentation settled before dismiss") {
            !alert.isBeingPresented
        }
        alert.dismiss(animated: false)
        try await waitUntil("Alert dismissed before invoking action") {
            presenter.presentedViewController == nil
        }
        typealias HandlerBlock = @convention(block) (UIAlertAction) -> Void
        if let block = action.value(forKey: "handler") {
            let handler = unsafeBitCast(block as AnyObject, to: HandlerBlock.self)
            handler(action)
        }
    }
}

@MainActor
private final class SimulatedPageLoader: NSObject, WKNavigationDelegate {
    private var continuation: CheckedContinuation<Void, Error>?
    private var result: Result<Void, Error>?

    func finished() async throws {
        if let result {
            return try result.get()
        }
        try await withCheckedThrowingContinuation { continuation = $0 }
    }

    private func settle(_ outcome: Result<Void, Error>) {
        guard result == nil else {
            return
        }
        result = outcome
        continuation?.resume(with: outcome)
        continuation = nil
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        settle(.success(()))
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        settle(.failure(error))
    }

    func webView(
        _ webView: WKWebView,
        didFailProvisionalNavigation navigation: WKNavigation!,
        withError error: Error
    ) {
        settle(.failure(error))
    }
}
