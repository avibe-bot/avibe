import AuthenticationServices
import CryptoKit
import UserNotifications
import WebKit
import XCTest
@testable import Avibe

@MainActor
final class MobileOnboardingTests: XCTestCase {
    func testBundledPageLoadsItsReactApplicationThroughTheAppScheme() async throws {
        let resourceDirectoryURL = try XCTUnwrap(
            Bundle.main.resourceURL?.appendingPathComponent(
                "MobileApp",
                isDirectory: true
            )
        )
        let schemeHandler = MobileBundleSchemeHandler(
            rootDirectoryURL: resourceDirectoryURL
        )
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.setURLSchemeHandler(
            schemeHandler,
            forURLScheme: MobileBundleSchemeHandler.scheme
        )
        let webView = WKWebView(frame: .zero, configuration: configuration)
        let navigation = WebViewLoadProbe()
        webView.navigationDelegate = navigation

        webView.load(
            URLRequest(
                url: URL(string: "avibe-app://bundle/mobile.html")!
            )
        )
        try await navigation.waitForLoad()

        let rendered = try await waitForJavaScriptValue(in: webView) {
            """
            document.querySelector("#root button") !== null
            """
        }
        XCTAssertTrue(rendered)
    }

    func testBundledPageFillsItsContainerAndUsesTheKeyboardViewportOwner() throws {
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [FakeMobileAuthTransport()]
            )
        )
        controller.loadViewIfNeeded()

        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        let constraints = controller.view.constraints
        XCTAssertTrue(
            constraints.contains {
                $0.firstItem === webView
                    && $0.firstAttribute == .top
                    && $0.secondItem === controller.view
                    && $0.secondAttribute == .top
            }
        )
        XCTAssertTrue(
            constraints.contains {
                $0.firstItem === webView
                    && $0.firstAttribute == .leading
                    && $0.secondItem === controller.view
                    && $0.secondAttribute == .leading
            }
        )
        XCTAssertTrue(
            constraints.contains {
                $0.firstItem === webView
                    && $0.firstAttribute == .trailing
                    && $0.secondItem === controller.view
                    && $0.secondAttribute == .trailing
            }
        )
        XCTAssertTrue(
            constraints.contains {
                $0.firstItem === webView
                    && $0.firstAttribute == .bottom
                    && $0.secondItem === controller.view
                    && $0.secondAttribute == .bottom
            }
        )
    }

    func testBundledPageReachesTheWindowEdgesAndPadsEachSafeAreaOnce() async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [transport]
            )
        )
        let window = try await makeHomeIndicatorWindow(
            rootViewController: controller
        )
        defer {
            window.rootViewController = nil
            window.isHidden = true
        }
        controller.beginAppearanceTransition(true, animated: false)
        controller.endAppearanceTransition()
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        let loaded = try await waitForJavaScriptValue(in: webView) {
            """
            document.body.textContent.includes("Personal Avibe")
            """
        }
        XCTAssertTrue(loaded)

        window.layoutIfNeeded()
        let frame = webView.convert(webView.bounds, to: window)
        XCTAssertEqual(frame.minY, window.bounds.minY, accuracy: 0.5)
        XCTAssertEqual(frame.maxY, window.bounds.maxY, accuracy: 0.5)

        // The page pads each edge with max(1.5rem, env(safe-area-inset-*)),
        // so a second, native inset would show as a WebKit content inset.
        let safeAreaInsets = window.safeAreaInsets
        let paddedOnce = try await waitForJavaScriptValue(in: webView) {
            """
            (() => {
              const column = document.querySelector("main > div");
              if (!column) return false;
              const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
              const style = getComputedStyle(column);
              return Math.abs(
                  parseFloat(style.paddingTop) - Math.max(1.5 * rem, \(safeAreaInsets.top))
                ) < 0.5
                && Math.abs(
                  parseFloat(style.paddingBottom) - Math.max(1.5 * rem, \(safeAreaInsets.bottom))
                ) < 0.5;
            })()
            """
        }
        XCTAssertTrue(paddedOnce)
        XCTAssertEqual(webView.scrollView.adjustedContentInset.top, 0)
        XCTAssertEqual(webView.scrollView.adjustedContentInset.bottom, 0)

        // The gradient viewport ends at the screen bottom, behind the Home
        // indicator.
        let viewportBottom = try await webView.evaluateJavaScript(
            """
            document.querySelector("main").getBoundingClientRect().bottom
            """
        ) as? Double
        XCTAssertEqual(
            try XCTUnwrap(viewportBottom),
            Double(webView.bounds.height),
            accuracy: 0.5
        )
    }

    func testManyInstancesScrollsTheLastCardFullyIntoViewAndSelectsIt() async throws {
        let instances = (1...8).map { index in
            MobileInstance(
                id: "instance-\(index)",
                name: "Instance \(index)",
                host: "instance-\(index).avibe.bot",
                url: URL(string: "https://instance-\(index).avibe.bot")!,
                relationship: index.isMultiple(of: 2) ? "shared" : "owner",
                ownerEmail: index.isMultiple(of: 2)
                    ? "owner-\(index)@example.com"
                    : nil,
                available: true
            )
        }
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(
            accountID: "account-1",
            instances: instances
        )
        let selected = expectation(description: "last instance selected")
        var selectedInstance: MobileInstance?
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [transport],
                onOpen: {
                    selectedInstance = $0.instance
                    selected.fulfill()
                }
            )
        )
        let (window, webView) = try present(
            controller,
            size: CGSize(width: 390, height: 620)
        )
        defer {
            window.isHidden = true
        }

        let rendered = try await waitForJavaScriptValue(in: webView) {
            """
            Array.from(document.querySelectorAll("button")).some(
              (button) => button.textContent?.includes("Instance 8")
            )
            """
        }
        XCTAssertTrue(rendered)

        let overflows = try await webView.evaluateJavaScript(
            """
            (() => {
              const viewport = document.querySelector("main");
              return Boolean(viewport && viewport.scrollHeight > viewport.clientHeight);
            })()
            """
        ) as? Bool
        XCTAssertEqual(overflows, true)

        _ = try await webView.evaluateJavaScript(
            """
            (() => {
              const target = Array.from(document.querySelectorAll("button")).find(
                (button) => button.textContent?.includes("Instance 8")
              );
              target?.scrollIntoView({block: "end"});
              return Boolean(target);
            })()
            """
        )
        let fullyVisible = try await waitForJavaScriptValue(in: webView) {
            """
            (() => {
              const viewport = document.querySelector("main");
              const target = Array.from(document.querySelectorAll("button")).find(
                (button) => button.textContent?.includes("Instance 8")
              );
              if (!viewport || !target || viewport.scrollTop <= 0) return false;
              const viewportRect = viewport.getBoundingClientRect();
              const targetRect = target.getBoundingClientRect();
              return targetRect.top >= viewportRect.top - 1
                && targetRect.bottom <= viewportRect.bottom + 1;
            })()
            """
        }
        XCTAssertTrue(fullyVisible)

        _ = try await webView.evaluateJavaScript(
            """
            (() => {
              const target = Array.from(document.querySelectorAll("button")).find(
                (button) => button.textContent?.includes("Instance 8")
              );
              target?.click();
              return Boolean(target);
            })()
            """
        )
        await fulfillment(of: [selected], timeout: 30)
        XCTAssertEqual(selectedInstance, instances.last)
    }

    func testOTPActionRemainsReachableInAReducedHeightWebView() async throws {
        let signedOutTransport = FakeMobileAuthTransport()
        let loginTransport = FakeMobileAuthTransport()
        loginTransport.session = snapshot(accountID: "account-1")
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [signedOutTransport, loginTransport]
            )
        )
        let (window, webView) = try present(
            controller,
            size: CGSize(width: 320, height: 360)
        )
        defer {
            window.isHidden = true
        }

        let welcome = try await waitForJavaScriptValue(in: webView) {
            """
            (() => {
              const button = document.querySelector("main button");
              return button instanceof HTMLButtonElement && !button.disabled;
            })()
            """
        }
        XCTAssertTrue(welcome)
        let openedEmail = try await webView.evaluateJavaScript(
            """
            (() => {
              const button = document.querySelector("main button");
              if (!(button instanceof HTMLButtonElement) || button.disabled) {
                return false;
              }
              button.click();
              return true;
            })()
            """
        ) as? Bool
        XCTAssertEqual(openedEmail, true)

        let emailReady = try await waitForJavaScriptValue(in: webView) {
            """
            document.querySelector("#mobile-login-email") !== null
            """
        }
        XCTAssertTrue(emailReady)
        let enteredEmail = try await replaceText(
            "account-1@example.com",
            in: webView,
            selector: "#mobile-login-email"
        )
        XCTAssertTrue(enteredEmail)
        let emailSubmitReady = try await waitForJavaScriptValue(in: webView) {
            """
            (() => {
              const button = document.querySelector(
                "form button[type=submit]"
              );
              return button instanceof HTMLButtonElement && !button.disabled;
            })()
            """
        }
        XCTAssertTrue(emailSubmitReady)
        let submittedEmail = try await webView.evaluateJavaScript(
            """
            (() => {
              const button = document.querySelector(
                "form button[type=submit]"
              );
              if (!(button instanceof HTMLButtonElement) || button.disabled) {
                return false;
              }
              button.click();
              return true;
            })()
            """
        ) as? Bool
        XCTAssertEqual(submittedEmail, true)

        let codeReady = try await waitForJavaScriptValue(in: webView) {
            """
            document.querySelector("#mobile-login-code") !== null
            """
        }
        XCTAssertTrue(codeReady)
        // One digit short: the sixth would send the code before the layout
        // checks below.
        let enteredCode = try await replaceText(
            "12345",
            in: webView,
            selector: "#mobile-login-code"
        )
        XCTAssertTrue(enteredCode)

        window.frame = CGRect(x: 0, y: 0, width: 320, height: 280)
        controller.view.frame = window.bounds
        controller.view.setNeedsLayout()
        controller.view.layoutIfNeeded()

        let focusedWithoutOuterRing = try await waitForJavaScriptValue(in: webView) {
            """
            (() => {
              const input = document.querySelector("#mobile-login-code");
              const wrapper = input?.parentElement;
              return document.activeElement === input
                && !wrapper?.className.includes("focus-within:ring");
            })()
            """
        }
        XCTAssertTrue(focusedWithoutOuterRing)

        let overflows = try await webView.evaluateJavaScript(
            """
            (() => {
              const viewport = document.querySelector("main");
              return Boolean(viewport && viewport.scrollHeight > viewport.clientHeight);
            })()
            """
        ) as? Bool
        XCTAssertEqual(overflows, true)

        let scrolledToActions = try await webView.evaluateJavaScript(
            """
            (() => {
              const target = document.querySelector("[data-mobile-code-actions]");
              target?.scrollIntoView({block: "end"});
              return Boolean(target);
            })()
            """
        ) as? Bool
        XCTAssertEqual(scrolledToActions, true)

        let verifyVisible = try await waitForJavaScriptValue(in: webView) {
            """
            (() => {
              const viewport = document.querySelector("main");
              const target = document.querySelector("[data-mobile-code-actions] button");
              if (!viewport || !target) return false;
              const viewportRect = viewport.getBoundingClientRect();
              const targetRect = target.getBoundingClientRect();
              return viewport.scrollTop > 0
                && targetRect.top >= viewportRect.top - 1
                && targetRect.bottom <= viewportRect.bottom + 1;
            })()
            """
        }
        XCTAssertTrue(verifyVisible)

        let completedCode = try await webView.callAsyncJavaScript(
            """
            const input = document.querySelector("#mobile-login-code");
            if (!(input instanceof HTMLInputElement)) return false;
            input.focus();
            input.setSelectionRange(input.value.length, input.value.length);
            return document.execCommand("insertText", false, "6");
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? Bool
        XCTAssertEqual(completedCode, true)
        let signedIn = try await waitForJavaScriptValue(in: webView) {
            """
            document.body.textContent.includes("Personal Avibe")
            """
        }
        XCTAssertTrue(signedIn)
    }

    func testBundledPageInstallsTheMobileBridgeAtItsTrustedOrigin() async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [transport]
            )
        )
        let window = UIWindow(frame: UIScreen.main.bounds)
        window.rootViewController = controller
        window.makeKeyAndVisible()
        controller.beginAppearanceTransition(true, animated: false)
        controller.endAppearanceTransition()

        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        let loaded = try await waitForJavaScriptValue(in: webView) {
            """
            document.body.textContent.includes("Personal Avibe")
            """
        }
        XCTAssertTrue(loaded)

        let evaluated = try await webView.evaluateJavaScript(
            """
            JSON.stringify({
              href: window.location.href,
              protocol: window.location.protocol,
              hostname: window.location.hostname,
              port: window.location.port,
              bridge: typeof window.avibeMobile
            })
            """
        )
        let details = try XCTUnwrap(evaluated as? String)
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(
                with: Data(details.utf8)
            ) as? [String: String]
        )
        XCTAssertEqual(object["href"], "avibe-app://bundle/mobile.html#instances")
        XCTAssertEqual(object["protocol"], "avibe-app:")
        XCTAssertEqual(object["hostname"], "bundle")
        XCTAssertEqual(object["port"], "")
        XCTAssertEqual(object["bridge"], "object", details)
    }

    func testBundledPageSendsACompletedAuthenticatorCodeThroughTheBridge() async throws {
        let transport = FakeMobileAuthTransport()
        transport.secondFactor = MobileSecondFactorRequirement(
            email: "account-1@example.com",
            gate: .challenge,
            methods: [.totp]
        )
        let proved = snapshot(accountID: "account-1")
        transport.verifySecondFactorHandler = { _ in
            transport.secondFactor = nil
            transport.session = proved
            return .signedIn(proved)
        }
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [transport]
            )
        )
        let (window, webView) = try present(
            controller,
            size: CGSize(width: 390, height: 844)
        )
        defer {
            window.isHidden = true
        }

        let owed = try await waitForJavaScriptValue(in: webView) {
            """
            document.querySelector("#mobile-login-code") !== null
              && document.body.textContent.includes("account-1@example.com")
            """
        }
        XCTAssertTrue(owed)
        let entered = try await replaceText(
            "287082",
            in: webView,
            selector: "#mobile-login-code"
        )
        XCTAssertTrue(entered)

        // The sixth digit sends the code; no button press is needed.
        let signedIn = try await waitForJavaScriptValue(in: webView) {
            """
            document.body.textContent.includes("Personal Avibe")
            """
        }
        XCTAssertTrue(signedIn)
        XCTAssertEqual(transport.proofs.count, 1)
        XCTAssertEqual(transport.proofs.first?.codeProof?.0, .totp)
        XCTAssertEqual(transport.proofs.first?.codeProof?.1, "287082")
    }

    func testMobileBridgeMethodSurfaceIsClosed() {
        XCTAssertEqual(
            Set(MobileBridgeMethod.allCases.map(\.rawValue)),
            [
                "session.bootstrap",
                "auth.requestOtp",
                "auth.verifyOtp",
                "auth.signInWithPassword",
                "auth.verifySecondFactor",
                "auth.resume",
                "auth.verifyPasskey",
                "session.refresh",
                "session.selectInstance",
                "session.logout",
                "app.openExternal",
                "app.dismiss",
                "app.returnToInstance",
                "app.openPage",
                "health.status",
                "health.open",
                "auth.signInWithProvider",
                "auth.signInWithPasskey",
                "auth.providers",
            ]
        )
        XCTAssertThrowsError(
            try MobileBridgeRequest.parse(["method": "auth.fetch"])
        )
    }

    /// An avibe.bot page that shares the account's store only ever holds
    /// its one page on the control plane. It is no other document of an
    /// instance for the instance page's direct hand-over.
    func testAnAvibePageIsNoOtherDocumentOfAnInstance() throws {
        let store = WKWebsiteDataStore.nonPersistent()
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = store
        let page = WKWebView(frame: .zero, configuration: configuration)
        DirectWebViewRegistry.shared.register(page, as: .runtime)
        let sheet = AvibePageViewController(
            page: .accountDeletion,
            controlPlane: MobileControlPlaneConfiguration.productionURL,
            websiteDataStore: store,
            onFinish: { _ in }
        )
        XCTAssertTrue(sheet.webView.configuration.websiteDataStore === store)
        XCTAssertEqual(DirectWebViewRegistry.shared.otherDocument(than: page, host: "instance-one.example"), .sole)
    }

    // The bundled page names a page, never an address: each page has one
    // fixed address on the control plane.
    func testAvibePagesOpenOnlyTheirFixedControlPlaneAddresses() {
        let production = MobileControlPlaneConfiguration.productionURL
        XCTAssertEqual(Set(AvibePage.allCases.map(\.rawValue)), ["accountDeletion", "privacyPolicy"])
        XCTAssertEqual(
            AvibePage.accountDeletion.url(controlPlane: production).absoluteString,
            "https://avibe.bot/account/delete"
        )
        XCTAssertEqual(
            AvibePage.privacyPolicy.url(controlPlane: production).absoluteString,
            "https://avibe.bot/privacy"
        )
        XCTAssertEqual(
            AvibePage.accountDeletion.url(
                controlPlane: URL(string: "http://127.0.0.1:43127")!
            ).absoluteString,
            "http://127.0.0.1:43127/account/delete"
        )
        XCTAssertTrue(AvibePage.accountDeletion.usesAccountSignIn)
        XCTAssertFalse(AvibePage.privacyPolicy.usesAccountSignIn)
    }

    func testAvibePagesStayOnTheControlPlaneAndOnlyDeletionFinishesAtDone() {
        let origin = WebOrigin.parseConfigured("https://avibe.bot")!
        let deletion = AvibePagePolicy(page: .accountDeletion, origin: origin)
        let privacy = AvibePagePolicy(page: .privacyPolicy, origin: origin)
        let cases: [(String, AvibePageNavigation, AvibePageNavigation)] = [
            ("https://avibe.bot/account/delete", .allow, .allow),
            ("https://avibe.bot/login?next=/account/delete", .allow, .allow),
            ("https://avibe.bot/app/organizations/org-1/settings", .allow, .allow),
            ("https://avibe.bot/account/delete/done", .finished, .allow),
            ("https://avibe.bot/account/delete/done?lang=zh#top", .finished, .allow),
            ("https://avibe.bot/account/delete/done/more", .allow, .allow),
            ("https://avibe.bot/account/delete/doneish", .allow, .allow),
            ("http://avibe.bot/account/delete/done", .openOutside, .openOutside),
            ("https://evil.avibe.bot/account/delete/done", .openOutside, .openOutside),
            ("https://github.com/login/oauth/authorize", .openOutside, .openOutside),
            ("mailto:support@avibe.bot", .openOutside, .openOutside),
            ("about:blank", .allow, .allow),
            ("javascript:alert(1)", .cancel, .cancel),
            ("file:///etc/hosts", .cancel, .cancel),
        ]
        for (raw, deletionExpected, privacyExpected) in cases {
            let url = URL(string: raw)!
            XCTAssertEqual(deletion.mainFrameNavigation(to: url), deletionExpected, raw)
            XCTAssertEqual(privacy.mainFrameNavigation(to: url), privacyExpected, raw)
        }
        XCTAssertEqual(deletion.subframeNavigation(to: URL(string: "https://challenges.example.com/")!), .allow)
        XCTAssertEqual(deletion.subframeNavigation(to: URL(string: "mailto:a@example.com")!), .cancel)
        XCTAssertEqual(deletion.newWindow(to: URL(string: "https://avibe.bot/privacy")!), .openOutside)
        XCTAssertEqual(deletion.newWindow(to: URL(string: "javascript:void(0)")!), .cancel)
    }

    // The deletion page is signed in with the account's own store, and the
    // sign-out its completion causes waits for it like for the runtime.
    func testAccountDeletionPageSharesTheSignedInStoreAndHoldsItsCleanup() async throws {
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let store = AccountWebsiteDataStore(defaults: defaults, operations: registry.operations)
        let transport = FakeMobileAuthTransport()
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [transport, FakeMobileAuthTransport(), FakeMobileAuthTransport()]
        )
        coordinator.activateAccountSurface()
        XCTAssertThrowsError(try coordinator.accountWebPageDataStore()) { error in
            XCTAssertEqual((error as? MobileAccountError)?.code, MobileAccountError.signedOut.code)
        }

        transport.session = snapshot(accountID: "account-1")
        _ = try await coordinator.bootstrap()
        XCTAssertTrue(try coordinator.accountWebPageDataStore() === store.dataStore)
        let oldIdentifier = store.identifier
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        var page: WKWebView? = WKWebView(frame: .zero, configuration: configuration)
        coordinator.beginAccountWebPage(try XCTUnwrap(page))

        // The account is gone: the session reads signed out.
        transport.session = nil
        let state = try await coordinator.refresh()
        XCTAssertEqual(state, .signedOut)
        XCTAssertNotEqual(store.identifier, oldIdentifier)
        XCTAssertTrue(registry.removalAttempts.isEmpty, "The page still uses the old store")
        XCTAssertThrowsError(try coordinator.accountWebPageDataStore())

        page = nil
        await store.sweepOrphans()
        XCTAssertEqual(registry.removalAttempts, [oldIdentifier])
    }

    // A notification tap while the deletion page is open must not open an
    // instance of an account the page may be deleting.
    func testNoInstanceOpensWhileTheAccountPageIsOpen() async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        var opened = 0
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [transport],
            onOpen: { _ in opened += 1 }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        let page = WKWebView(frame: .zero, configuration: configuration)

        coordinator.beginAccountWebPage(page)
        XCTAssertThrowsError(try coordinator.selectInstance(id: instance.id)) { error in
            XCTAssertEqual((error as? MobileAccountError)?.code, MobileAccountError.busy.code)
        }
        XCTAssertEqual(opened, 0)

        coordinator.endAccountWebPage(page)
        XCTAssertEqual(try coordinator.selectInstance(id: instance.id).id, instance.id)
        XCTAssertEqual(opened, 1)
    }

    // `app.openPage` answers exactly once however the page closes: the
    // deletion page's done navigation, or Done.
    func testOpenPagePresentsTheDeletionPageAndAnswersOnceForEachClose() async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(defaults: makeDefaults(), transports: [transport]),
            startScreen: .sheet
        )
        let (window, webView) = try present(controller, size: CGSize(width: 390, height: 844))
        defer { window.isHidden = true }
        _ = try await waitForJavaScriptValue(in: webView) {
            "document.body.textContent.includes(\"Personal Avibe\")"
        }

        for closesWithDone in [false, true] {
            let call = Task { @MainActor in
                try await webView.callAsyncJavaScript(
                    "return await window.avibeMobile.call('app.openPage', {page: 'accountDeletion'});",
                    arguments: [:],
                    in: nil,
                    contentWorld: .page
                ) as? [String: Any]
            }
            var page: AvibePageViewController?
            for _ in 0..<100 where page == nil {
                page = (controller.presentedViewController as? UINavigationController)?
                    .topViewController as? AvibePageViewController
                try await Task.sleep(for: .milliseconds(50))
            }
            let shown = try XCTUnwrap(page)
            XCTAssertEqual(
                shown.webView.configuration.applicationNameForUserAgent,
                NativeShellMetadata().userAgentSuffix
            )
            if closesWithDone {
                let done = try XCTUnwrap(shown.navigationItem.leftBarButtonItem)
                _ = done.target?.perform(done.action, with: done)
            } else {
                shown.webView.load(URLRequest(url: URL(string: "http://127.0.0.1:43127/account/delete/done")!))
            }
            let result = try await call.value
            XCTAssertEqual(result?["completed"] as? Bool, !closesWithDone)
            for _ in 0..<100 where controller.presentedViewController != nil {
                try await Task.sleep(for: .milliseconds(50))
            }
            XCTAssertNil(controller.presentedViewController)
        }
    }

    func testNativeSheetUsesOneLargeDetentAndTheDocumentScrollView() async throws {
        let modes: [(MobileOnboardingStartScreen, String)] = [
            (.sheet, "#sheet"), (.sheetInstances, "#sheet-instances"),
            (.sheetAccount, "#sheet-account"),
        ]
        for (mode, hash) in modes {
            try await exerciseNativeSheet(mode, expectedHash: hash)
        }
    }

    private func exerciseNativeSheet(
        _ startScreen: MobileOnboardingStartScreen, expectedHash: String
    ) async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(
            accountID: "account-1",
            instances: (1...8).map { index in
                MobileInstance(
                    id: "fixture-\(index)",
                    name: "Fixture instance \(index)",
                    host: "fixture-\(index).avibe.bot",
                    url: URL(string: "https://fixture-\(index).avibe.bot")!,
                    relationship: "owner",
                    ownerEmail: nil,
                    available: true
                )
            }
        )
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [transport]
        )
        let controller = MobileOnboardingViewController(
            coordinator: coordinator,
            startScreen: startScreen,
            dismissSurface: { true }
        )
        let root = UIViewController()
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 390, height: 844))
        window.rootViewController = root
        window.makeKeyAndVisible()
        root.present(controller, animated: false)
        defer {
            root.dismiss(animated: false)
            window.rootViewController = nil
            window.isHidden = true
        }

        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        _ = try await waitForJavaScriptValue(in: webView) {
            "document.body.textContent.includes(\"Fixture instance 8\")"
        }
        let hash = try await webView.evaluateJavaScript("window.location.hash") as? String
        XCTAssertEqual(hash, expectedHash)
        let sheet = try XCTUnwrap(controller.sheetPresentationController)
        XCTAssertEqual(sheet.detents.count, 1)
        XCTAssertEqual(sheet.detents.first?.identifier, .large)
        XCTAssertFalse(sheet.prefersScrollingExpandsWhenScrolledToEdge)
        XCTAssertTrue(controller.contentScrollView(for: .top) === webView.scrollView)
        XCTAssertTrue(controller.contentScrollView(for: .bottom) === webView.scrollView)
    }

    func testAppDismissIsStrictAndReturnsNullFromTheSheet() async throws {
        for mode in [MobileOnboardingStartScreen.sheet, .sheetInstances, .sheetAccount] {
            try await exerciseSheetDismissal(mode)
        }
    }

    private func exerciseSheetDismissal(_ startScreen: MobileOnboardingStartScreen) async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        var dismissCalls = 0
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [transport]
            ),
            startScreen: startScreen,
            dismissSurface: {
                dismissCalls += 1
                return true
            }
        )
        let (window, webView) = try present(
            controller,
            size: CGSize(width: 390, height: 844)
        )
        defer { window.isHidden = true }

        _ = try await waitForJavaScriptValue(in: webView) {
            "document.body.textContent.includes(\"Personal Avibe\")"
        }
        let result = try await webView.callAsyncJavaScript(
            "return await window.avibeMobile.call('app.dismiss');",
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        XCTAssertTrue(result is NSNull)
        XCTAssertEqual(dismissCalls, 1)

        let invalid = try await webView.callAsyncJavaScript(
            """
            try {
              await window.avibeMobile.call('app.dismiss', {unexpected: true});
              return 'missing-error';
            } catch (error) {
              return error.code;
            }
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? String
        XCTAssertEqual(invalid, MobileAccountError.invalidRequest.code)
        XCTAssertEqual(dismissCalls, 1)
    }

    func testOpenPageAcceptsOnlyANamedPage() async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [transport]
            ),
            startScreen: .sheet
        )
        let (window, webView) = try present(
            controller,
            size: CGSize(width: 390, height: 844)
        )
        defer { window.isHidden = true }

        _ = try await waitForJavaScriptValue(in: webView) {
            "document.body.textContent.includes(\"Personal Avibe\")"
        }
        for params in [
            "{}",
            "{page: 'https://avibe.bot/account/delete'}",
            "{page: 'accountDeletion', url: 'https://example.com/'}",
            "{page: 'settings'}",
        ] {
            let code = try await webView.callAsyncJavaScript(
                """
                try {
                  await window.avibeMobile.call('app.openPage', \(params));
                  return 'missing-error';
                } catch (error) {
                  return error.code;
                }
                """,
                arguments: [:],
                in: nil,
                contentWorld: .page
            ) as? String
            XCTAssertEqual(code, "invalid_argument", params)
        }
        XCTAssertNil(controller.presentedViewController)
    }

    // MARK: Google and GitHub sign-in (contract: _tmp/ios-login/contract-backend.md)

    // AUTH-SETUP-185: passkey sign-in with no email first, apart from the second-factor passkey.
    func testPasskeySignInIsDiscoverableAndKeepsOneStoreThroughVerify() async throws {
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        let request = MobilePasskeyRequest(challenge: Data([7]), allowedCredentialIDs: [])
        transport.primaryPasskeyStartHandler = {
            MobilePrimaryPasskeyStart(flow: "flow-1", request: request)
        }
        let fresh = snapshot(accountID: "account-1", instances: [])
        transport.primaryPasskeyVerifyHandler = { _, _ in }
        transport.session = fresh
        let authenticator = FakePasskeyAuthenticator()
        authenticator.result = .success(
            MobilePasskeyAssertion(
                credentialID: Data("cred-1".utf8),
                clientDataJSON: Data("{}".utf8),
                authenticatorData: Data([1]),
                signature: Data([2]),
                userHandle: Data("account-1".utf8)
            )
        )
        let coordinator = makeCoordinator(
            defaults: defaults,
            // The first store is not fresh: the attempt rotates and runs on the second transport.
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
            passkeyAuthenticator: authenticator
        )
        coordinator.activateAccountSurface()

        let state = try await coordinator.signInWithPasskey(presentationAnchor: UIWindow())

        XCTAssertEqual(state, .signedIn(snapshot: fresh, selectedInstanceID: nil))
        XCTAssertEqual(authenticator.requests, [request])
        XCTAssertTrue(authenticator.requests[0].allowedCredentialIDs.isEmpty)
        let verify = try XCTUnwrap(transport.primaryPasskeyVerifications.first)
        XCTAssertEqual(verify.flow, "flow-1")
        XCTAssertNotNil(verify.response["response"])
        XCTAssertTrue(transport.primaryPasskeyCancellations.isEmpty)
        XCTAssertFalse(coordinator.accountWasJustCreated)
    }

    func testPasskeySignInThatDoesNotSignInCancelsItsFlowAndRotatesTheStore() async throws {
        for ending in [MobileAccountError.passkeyCancelled, .passkeyUnavailable] {
            let defaults = makeDefaults()
            let transport = FakeMobileAuthTransport()
            transport.primaryPasskeyStartHandler = {
                MobilePrimaryPasskeyStart(
                    flow: "flow-1",
                    request: MobilePasskeyRequest(challenge: Data([7]), allowedCredentialIDs: [])
                )
            }
            let authenticator = FakePasskeyAuthenticator()
            authenticator.result = .failure(ending)
            let store = makeAccountStore(defaults: defaults)
            // The store the attempt ran in, taken once options answered (after the start's own rotation).
            var attemptStore: UUID?
            let started = transport.primaryPasskeyStartHandler
            transport.primaryPasskeyStartHandler = {
                attemptStore = store.identifier
                return try await started()
            }
            let coordinator = makeCoordinator(
                defaults: defaults,
                websiteDataStore: store,
                transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
                passkeyAuthenticator: authenticator
            )
            coordinator.activateAccountSurface()
            do {
                _ = try await coordinator.signInWithPasskey(presentationAnchor: UIWindow())
                XCTFail("Expected \(ending.code)")
            } catch let error as MobileAccountError {
                XCTAssertEqual(error, ending)
            }
            XCTAssertEqual(transport.primaryPasskeyCancellations, ["flow-1"])
            XCTAssertTrue(transport.primaryPasskeyVerifications.isEmpty)
            let attempted = try XCTUnwrap(attemptStore)
            XCTAssertNotEqual(store.identifier, attempted, "a failed attempt leaves a fresh signed-out store")
        }
    }

    func testPasskeySignInThatIsOffSaysSoWithoutOpeningTheSheet() async throws {
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        let authenticator = FakePasskeyAuthenticator()
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
            passkeyAuthenticator: authenticator
        )
        coordinator.activateAccountSurface()
        do {
            _ = try await coordinator.signInWithPasskey(presentationAnchor: UIWindow())
            XCTFail("Expected providerUnavailable")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .providerUnavailable)
        }
        XCTAssertTrue(authenticator.requests.isEmpty)
    }

    // avibe.bot's backend §6: never discard a store that holds an accepted passkey sign-in before
    // its session is read. A failed read keeps it; trying again reads it again, in that store,
    // without a second sheet or a second verify (each verify spends the account's grant budget).
    func testAnAcceptedPasskeySignInWhoseSessionReadFailsKeepsItsStoreAndReadsItAgain() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let transport = FakeMobileAuthTransport()
        var attemptStore: UUID?
        transport.primaryPasskeyStartHandler = {
            attemptStore = store.identifier
            return MobilePrimaryPasskeyStart(
                flow: "flow-1",
                request: MobilePasskeyRequest(challenge: Data([7]), allowedCredentialIDs: [])
            )
        }
        acceptPasskeyButFailTheSessionRead(transport)
        let authenticator = FakePasskeyAuthenticator()
        authenticator.result = .success(passkeyAssertion())
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
            passkeyAuthenticator: authenticator
        )
        coordinator.activateAccountSurface()

        do {
            _ = try await coordinator.signInWithPasskey(presentationAnchor: UIWindow())
            XCTFail("Expected network")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .network)
        }
        let attempted = try XCTUnwrap(attemptStore)
        XCTAssertEqual(store.identifier, attempted, "the store holding the accepted session is kept")
        XCTAssertNil(coordinator.currentAccount, "nothing is published before the session is read")

        let fresh = snapshot(accountID: "account-1", instances: [])
        letTheSessionReadSucceed(transport, fresh)
        let state = try await coordinator.signInWithPasskey(presentationAnchor: UIWindow())

        XCTAssertEqual(state, .signedIn(snapshot: fresh, selectedInstanceID: nil))
        XCTAssertEqual(store.identifier, attempted)
        XCTAssertEqual(authenticator.requests.count, 1, "no second passkey sheet")
        XCTAssertEqual(transport.primaryPasskeyVerifications.count, 1, "no second verify")
    }

    // A 401 after an accepted verify means the session did not hold: the store is not kept.
    func testAnAcceptedPasskeySignInWhoseSessionIsGoneRetiresTheStore() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let transport = FakeMobileAuthTransport()
        var attemptStore: UUID?
        transport.primaryPasskeyStartHandler = {
            attemptStore = store.identifier
            return MobilePrimaryPasskeyStart(
                flow: "flow-1",
                request: MobilePasskeyRequest(challenge: Data([7]), allowedCredentialIDs: [])
            )
        }
        transport.primaryPasskeyVerifyHandler = { _, _ in }
        // `nil`: the session read answered 401.
        transport.fetchSessionHandler = { nil }
        let authenticator = FakePasskeyAuthenticator()
        authenticator.result = .success(passkeyAssertion())
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport(), FakeMobileAuthTransport()],
            passkeyAuthenticator: authenticator
        )
        coordinator.activateAccountSurface()
        do {
            _ = try await coordinator.signInWithPasskey(presentationAnchor: UIWindow())
            XCTFail("Expected invalid_or_expired")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .invalidOrExpired)
        }
        XCTAssertNotEqual(store.identifier, try XCTUnwrap(attemptStore))
        XCTAssertNil(coordinator.currentAccount)
    }

    func testTheBundledPageReachesPasskeySignInOnlyWithNoArgumentsAndNeverFromTheSheet() async throws {
        let signedOutTransport = FakeMobileAuthTransport()
        let loginTransport = FakeMobileAuthTransport()
        loginTransport.primaryPasskeyStartHandler = {
            MobilePrimaryPasskeyStart(
                flow: "flow-1",
                request: MobilePasskeyRequest(challenge: Data([7]), allowedCredentialIDs: [])
            )
        }
        loginTransport.primaryPasskeyVerifyHandler = { _, _ in }
        loginTransport.session = snapshot(accountID: "account-1")
        let authenticator = FakePasskeyAuthenticator()
        authenticator.result = .success(passkeyAssertion())
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [signedOutTransport, loginTransport, FakeMobileAuthTransport()],
                passkeyAuthenticator: authenticator
            ),
            startScreen: .instances
        )
        let (window, webView) = try present(controller, size: CGSize(width: 390, height: 844))
        defer { window.isHidden = true }
        // The page's own launch read (`session.bootstrap`) holds the account's one operation
        // until Welcome shows; a sign-in sent before then is answered `busy`.
        let welcome = try await waitForJavaScriptValue(in: webView) {
            Self.enabledButtonScript("Continue with email")
        }
        XCTAssertTrue(welcome, "Welcome shows once the page's launch read has answered")
        let refused = try await webView.callAsyncJavaScript(
            """
            try {
              await window.avibeMobile.call('auth.signInWithPasskey', {email: 'alex@example.com'});
              return 'missing-error';
            } catch (error) {
              return error.code;
            }
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? String
        XCTAssertEqual(refused, "invalid_argument")
        XCTAssertTrue(authenticator.requests.isEmpty)
        let status = try await webView.callAsyncJavaScript(
            """
            try {
              const state = await window.avibeMobile.call('auth.signInWithPasskey');
              return state.status;
            } catch (error) {
              // A refusal names its code in the assertion below.
              return `error:${error.code}`;
            }
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? String
        XCTAssertEqual(status, "signedIn")
        XCTAssertEqual(authenticator.requests.count, 1)
        XCTAssertEqual(loginTransport.primaryPasskeyVerifications.count, 1)
    }

    // AUTH-SETUP-185: avibe.bot accepted the passkey and the session read is still out when the
    // person signs out. The read's late answer publishes nothing, and the store it ran in is not
    // taken back: trying again starts over and never reads that store again.
    func testALateSessionReadAfterAnAcceptedPasskeyAndASignOutIsDropped() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let transport = FakeMobileAuthTransport()
        var attemptStore: UUID?
        transport.primaryPasskeyStartHandler = {
            attemptStore = store.identifier
            return MobilePrimaryPasskeyStart(
                flow: "flow-1",
                request: MobilePasskeyRequest(challenge: Data([7]), allowedCredentialIDs: [])
            )
        }
        transport.primaryPasskeyVerifyHandler = { _, _ in }
        let reading = expectation(description: "session read out")
        var reads = 0
        var answer: CheckedContinuation<MobileSessionDiscovery?, Error>?
        transport.fetchSessionHandler = {
            reads += 1
            return try await withCheckedThrowingContinuation { continuation in
                answer = continuation
                reading.fulfill()
            }
        }
        let authenticator = FakePasskeyAuthenticator()
        authenticator.result = .success(passkeyAssertion())
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [
                FakeMobileAuthTransport(), transport, FakeMobileAuthTransport(),
                FakeMobileAuthTransport(), FakeMobileAuthTransport(),
            ],
            passkeyAuthenticator: authenticator
        )
        coordinator.activateAccountSurface()
        let attempt = Task { try await coordinator.signInWithPasskey(presentationAnchor: UIWindow()) }
        await fulfillment(of: [reading], timeout: 30)
        let attempted = try XCTUnwrap(attemptStore)
        XCTAssertEqual(transport.primaryPasskeyVerifications.count, 1, "verify was accepted")

        let state = try await coordinator.logout()
        XCTAssertEqual(state, .signedOut)
        answer?.resume(returning: .signedIn(snapshot(accountID: "account-1", instances: [])))
        switch await attempt.result {
        case .success:
            XCTFail("A late session read must not sign in")
        case .failure(let error):
            XCTAssertEqual((error as? MobileAccountError)?.code, "stale_session")
        }
        XCTAssertNil(coordinator.currentAccount)
        XCTAssertNotEqual(store.identifier, attempted, "the accepted store is not taken back")

        _ = try? await coordinator.signInWithPasskey(presentationAnchor: UIWindow())
        XCTAssertEqual(reads, 1, "trying again does not read the old store")
        XCTAssertNotEqual(store.identifier, attempted)
        XCTAssertNil(coordinator.currentAccount)
    }

    // AUTH-SETUP-185: the system sheet answered, but avibe.bot did not accept the passkey (or its
    // answer did not arrive). Nothing was accepted, so no session is read and the attempt's store
    // is retired like any sign-in that did not finish.
    func testAPasskeyVerifyThatIsNotAcceptedRetiresTheStore() async throws {
        for ending in [MobileAccountError.passkeyRejected, .network] {
            let defaults = makeDefaults()
            let store = makeAccountStore(defaults: defaults)
            let transport = FakeMobileAuthTransport()
            var attemptStore: UUID?
            transport.primaryPasskeyStartHandler = {
                attemptStore = store.identifier
                return MobilePrimaryPasskeyStart(
                    flow: "flow-1",
                    request: MobilePasskeyRequest(challenge: Data([7]), allowedCredentialIDs: [])
                )
            }
            transport.primaryPasskeyVerifyHandler = { _, _ in throw ending }
            var reads = 0
            transport.fetchSessionHandler = {
                reads += 1
                return nil
            }
            let authenticator = FakePasskeyAuthenticator()
            authenticator.result = .success(passkeyAssertion())
            let coordinator = makeCoordinator(
                defaults: defaults,
                websiteDataStore: store,
                transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport(), FakeMobileAuthTransport()],
                passkeyAuthenticator: authenticator
            )
            coordinator.activateAccountSurface()
            do {
                _ = try await coordinator.signInWithPasskey(presentationAnchor: UIWindow())
                XCTFail("Expected \(ending.code)")
            } catch let error as MobileAccountError {
                XCTAssertEqual(error, ending)
            }
            XCTAssertEqual(authenticator.requests.count, 1, ending.code)
            XCTAssertEqual(transport.primaryPasskeyVerifications.count, 1, ending.code)
            XCTAssertEqual(reads, 0, "no session read follows a verify that was not accepted")
            XCTAssertNotEqual(store.identifier, try XCTUnwrap(attemptStore), ending.code)
            XCTAssertNil(coordinator.currentAccount)
        }
    }

    // A late assertion after an account change is never verified.
    func testALatePasskeyAssertionAfterSigningOutIsDropped() async throws {
        let transport = FakeMobileAuthTransport()
        transport.primaryPasskeyStartHandler = {
            MobilePrimaryPasskeyStart(
                flow: "flow-1",
                request: MobilePasskeyRequest(challenge: Data([7]), allowedCredentialIDs: [])
            )
        }
        let authenticator = FakePasskeyAuthenticator()
        let opened = expectation(description: "sheet open")
        var release: CheckedContinuation<MobilePasskeyAssertion, Error>?
        authenticator.handler = { _ in
            try await withCheckedThrowingContinuation { continuation in
                release = continuation
                opened.fulfill()
            }
        }
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport(), FakeMobileAuthTransport()],
            passkeyAuthenticator: authenticator
        )
        coordinator.activateAccountSurface()
        let attempt = Task { try await coordinator.signInWithPasskey(presentationAnchor: UIWindow()) }
        await fulfillment(of: [opened], timeout: 30)
        // The account changes while the sheet is up; the sheet answers afterwards.
        let state = try await coordinator.logout()
        XCTAssertEqual(state, .signedOut)
        release?.resume(returning: passkeyAssertion())
        switch await attempt.result {
        case .success:
            XCTFail("A late assertion must not sign in")
        case .failure(let error):
            XCTAssertEqual((error as? MobileAccountError)?.code, "stale_session")
        }
        XCTAssertTrue(transport.primaryPasskeyVerifications.isEmpty)
        XCTAssertNil(coordinator.currentAccount)
    }

    func testProviderSecretsAreRandomUnpaddedBase64URLWithAnS256Challenge() throws {
        // RFC 7636, Appendix B.
        XCTAssertEqual(
            MobileProviderSecrets.challenge(for: "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        )
        let first = try MobileProviderSecrets.generate()
        let second = try MobileProviderSecrets.generate()
        for value in [first.verifier, first.state, second.verifier, second.state] {
            XCTAssertEqual(value.count, 43)
            XCTAssertNotNil(value.range(of: #"^[A-Za-z0-9_-]{43}$"#, options: .regularExpression))
        }
        XCTAssertEqual(Set([first.verifier, first.state, second.verifier, second.state]).count, 4)
    }

    func testTheAppOpensOnlyTheControlPlaneLaunchRoute() {
        let controlPlane = MobileControlPlaneConfiguration.productionURL
        let launch = "LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA"
        XCTAssertTrue(MobileProviderRoute.isAllowedBrowserURL(
            URL(string: "https://avibe.bot/api/mobile/auth/browser?launch=\(launch)")!, controlPlane: controlPlane
        ))
        for raw in [
            "http://avibe.bot/api/mobile/auth/browser?launch=\(launch)",
            "https://evil.avibe.bot/api/mobile/auth/browser?launch=\(launch)",
            "https://avibe.bot:8443/api/mobile/auth/browser?launch=\(launch)",
            "https://user@avibe.bot/api/mobile/auth/browser?launch=\(launch)",
            "https://avibe.bot/api/mobile/auth/browser?launch=abc",
            "https://avibe.bot/api/mobile/auth/browser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLB",
            "https://avibe.bot/api/mobile/auth/browser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA=",
            "https://avibe.bot:443/api/mobile/auth/browser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA",
            "https://avibe.bot/api/mobile/auth/%62rowser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA",
            "https://avibe.bot/api/mobile/auth/browser?launch=\(launch)#x",
            "https://avibe.bot/api/mobile/auth/browser?launch=",
            "https://avibe.bot/api/mobile/auth/browser",
            "https://avibe.bot/api/mobile/auth/browser?launch=a&launch=b",
            "https://avibe.bot/api/mobile/auth/browser?launch=a&next=/",
            "https://avibe.bot/api/mobile/auth/browser/?launch=\(launch)",
            "https://accounts.google.com/o/oauth2/v2/auth?launch=\(launch)",
        ] {
            XCTAssertFalse(
                MobileProviderRoute.isAllowedBrowserURL(URL(string: raw)!, controlPlane: controlPlane), raw
            )
        }
    }

    func testTheCallbackIsReadOnlyInItsExactShapeAndState() {
        let controlPlane = MobileControlPlaneConfiguration.productionURL
        let state = "state-123"
        func read(_ raw: String) -> MobileProviderRoute.Callback {
            MobileProviderRoute.callback(URL(string: raw)!, controlPlane: controlPlane, state: state)
        }
        let longCode = String(repeating: "c", count: 4096)
        XCTAssertEqual(read("https://avibe.bot/mobile/auth/complete?code=abc&state=state-123"), .code("abc"))
        // An empty `#` keeps the browser from carrying an earlier hop's fragment along.
        XCTAssertEqual(read("https://avibe.bot/mobile/auth/complete?code=abc&state=state-123#"), .code("abc"))
        XCTAssertEqual(read("https://avibe.bot/mobile/auth/complete?state=state-123&code=\(longCode)"), .code(longCode))
        XCTAssertEqual(read("https://avibe.bot/mobile/auth/complete?error=cancelled&state=state-123"), .cancelled)
        XCTAssertEqual(read("https://avibe.bot/mobile/auth/complete?error=provider_email_unverified&state=state-123"), .emailUnverified)
        XCTAssertEqual(read("https://avibe.bot/mobile/auth/complete?error=provider_unavailable&state=state-123"), .unavailable)
        for raw in [
            "https://avibe.bot/mobile/auth/complete?code=abc&state=state-124",
            "https://avibe.bot/mobile/auth/complete?code=abc&state=state-12",
            "https://avibe.bot/mobile/auth/complete?code=abc",
            "https://avibe.bot/mobile/auth/complete?state=state-123",
            "https://avibe.bot/mobile/auth/complete?code=abc&error=cancelled&state=state-123",
            "https://avibe.bot/mobile/auth/complete?code=abc&code=abd&state=state-123",
            "https://avibe.bot/mobile/auth/complete?code=abc&state=state-123&extra=1",
            "https://avibe.bot/mobile/auth/complete?code=&state=state-123",
            "https://avibe.bot/mobile/auth/complete?code=\(longCode)c&state=state-123",
            "https://avibe.bot/mobile/auth/complete?code=abc&state=state-123#fragment",
            "https://avibe.bot/mobile/auth/complete?code=abc&state=state-123#error=access_denied",
            "https://avibe.bot/mobile/auth/complete?error=invalid_or_expired&state=state-123",
            "https://avibe.bot/mobile/auth/complete?error=something_else&state=state-123",
            "https://avibe.bot:444/mobile/auth/complete?code=abc&state=state-123",
            "https://evil.avibe.bot/mobile/auth/complete?code=abc&state=state-123",
            "http://avibe.bot/mobile/auth/complete?code=abc&state=state-123",
            "https://avibe.bot/mobile/auth/completed?code=abc&state=state-123",
            "https://avibe.bot/auth/callback?code=abc&state=state-123",
        ] {
            XCTAssertEqual(read(raw), .invalid, raw)
        }
    }

    func testProviderSignInExchangesTheCallbackCodeWithThisAttemptsVerifier() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let transport = FakeMobileAuthTransport()
        let web = FakeWebAuthenticator()
        var openedState: String?
        web.handler = { url, host, path in
            XCTAssertEqual(url.absoluteString, "http://127.0.0.1:43127/api/mobile/auth/browser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA")
            XCTAssertEqual(host, "127.0.0.1")
            XCTAssertEqual(path, "/mobile/auth/complete")
            return URL(string: "https://127.0.0.1/mobile/auth/complete?code=one-time&state=\(openedState!)")!
        }
        transport.providerStartHandler = { _, _, state in
            openedState = state
            return .browser(
                transactionID: "transaction-1",
                url: URL(string: "http://127.0.0.1:43127/api/mobile/auth/browser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA")!
            )
        }
        let fresh = snapshot(accountID: "account-1", instances: [])
        transport.providerExchangeHandler = { _, _, _ in
            MobileProviderExchange(discovery: .signedIn(fresh), accountCreated: true)
        }
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            // The first store is not fresh: the attempt rotates and starts on the second transport.
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
            webAuthenticator: web
        )
        coordinator.activateAccountSurface()

        let state = try await coordinator.signInWithProvider(.github, presentationAnchor: UIWindow())

        XCTAssertEqual(state, .signedIn(snapshot: fresh, selectedInstanceID: nil))
        let start = try XCTUnwrap(transport.providerStarts.first)
        let exchange = try XCTUnwrap(transport.providerExchanges.first)
        XCTAssertEqual(start.provider, .github)
        XCTAssertEqual(exchange.transactionID, "transaction-1")
        XCTAssertEqual(exchange.code, "one-time")
        XCTAssertEqual(MobileProviderSecrets.challenge(for: exchange.verifier), start.challenge)
        XCTAssertNotEqual(exchange.verifier, start.state)
        XCTAssertTrue(coordinator.accountWasJustCreated)

        // Any account transition retires the hint.
        _ = try await coordinator.logout()
        XCTAssertFalse(coordinator.accountWasJustCreated)
    }

    func testAProviderSignInThatOwesTheSecondFactorKeepsItsStoreAndShowsNoNewAccountHint() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let transport = FakeMobileAuthTransport()
        let web = FakeWebAuthenticator()
        var sentState = ""
        transport.providerStartHandler = { _, _, state in
            sentState = state
            return .browser(
                transactionID: "transaction-1",
                url: URL(string: "http://127.0.0.1:43127/api/mobile/auth/browser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA")!
            )
        }
        web.handler = { _, _, _ in URL(string: "https://127.0.0.1/mobile/auth/complete?code=one-time&state=\(sentState)")! }
        let requirement = MobileSecondFactorRequirement(email: "alex@example.com", gate: .challenge, methods: [.totp])
        // The store that receives the first-factor cookies is the one in use at the exchange.
        var exchangedIn: UUID?
        transport.providerExchangeHandler = { _, _, _ in
            exchangedIn = store.identifier
            return MobileProviderExchange(discovery: .secondFactorRequired(requirement), accountCreated: true)
        }
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
            webAuthenticator: web
        )
        coordinator.activateAccountSurface()

        let state = try await coordinator.signInWithProvider(.google, presentationAnchor: UIWindow())

        guard case .twoFactorRequired = state else {
            return XCTFail("Expected the second factor, got \(state)")
        }
        XCTAssertNotNil(exchangedIn)
        XCTAssertEqual(store.identifier, exchangedIn)
        XCTAssertEqual(transport.providerExchanges.count, 1)
        XCTAssertFalse(coordinator.accountWasJustCreated)
    }

    func testEmailCodeSignInSetsNewAccountHintOnlyForNewAccountsAndRetiresOnTransitions() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let newAccount = snapshot(accountID: "account-new", instances: [])
        let existingAccount = snapshot(accountID: "account-existing", instances: [])
        let twoFactorAccount = snapshot(accountID: "account-2fa", instances: [])
        let requirement = MobileSecondFactorRequirement(
            email: "twofactor@example.com",
            gate: .challenge,
            methods: [.totp]
        )

        let newOTPTransport = FakeMobileAuthTransport()
        newOTPTransport.verifyOTPAccountCreated = true
        newOTPTransport.verifyOTPHandler = { _, _ in newAccount }

        let existingOTPTransport = FakeMobileAuthTransport()
        existingOTPTransport.verifyOTPAccountCreated = false
        existingOTPTransport.verifyOTPHandler = { _, _ in existingAccount }

        let passwordTransport = FakeMobileAuthTransport()
        passwordTransport.signInWithPasswordHandler = { _, _ in
            MobilePasswordSignInDiscovery(
                discovery: .signedIn(existingAccount),
                weakPasswordReasons: nil
            )
        }

        let twoFactorTransport = FakeMobileAuthTransport()
        twoFactorTransport.verifyOTPAccountCreated = true
        twoFactorTransport.secondFactor = requirement
        twoFactorTransport.verifySecondFactorHandler = { _ in
            .signedIn(twoFactorAccount)
        }

        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [
                newOTPTransport,
                existingOTPTransport,
                passwordTransport,
                twoFactorTransport,
                FakeMobileAuthTransport(),
            ]
        )
        coordinator.activateAccountSurface()

        // 1. Email code that created the account sets the hint.
        let newState = try await coordinator.verifyOTP(email: "new@example.com", code: "123456")
        XCTAssertEqual(newState, .signedIn(snapshot: newAccount, selectedInstanceID: nil))
        XCTAssertTrue(coordinator.accountWasJustCreated)

        // 2. Sign-out retires the hint.
        _ = try await coordinator.logout()
        XCTAssertFalse(coordinator.accountWasJustCreated)

        // 3. Email code for an existing account leaves the hint false.
        let existingState = try await coordinator.verifyOTP(email: "existing@example.com", code: "123456")
        XCTAssertEqual(existingState, .signedIn(snapshot: existingAccount, selectedInstanceID: nil))
        XCTAssertFalse(coordinator.accountWasJustCreated)
        _ = try await coordinator.logout()

        // 4. Password sign-in never sets the hint.
        let passwordResult = try await coordinator.signInWithPassword(
            email: "existing@example.com",
            password: "correct horse battery staple"
        )
        XCTAssertEqual(passwordResult.state, .signedIn(snapshot: existingAccount, selectedInstanceID: nil))
        XCTAssertFalse(coordinator.accountWasJustCreated)
        _ = try await coordinator.logout()

        // 5. Second-factor completion never sets the hint, even if verifyOTP
        // reported accountCreated alongside a second-factor challenge.
        let owedState = try await coordinator.verifyOTP(email: "twofactor@example.com", code: "123456")
        guard case .twoFactorRequired = owedState else {
            return XCTFail("Expected second factor, got \(owedState)")
        }
        XCTAssertFalse(coordinator.accountWasJustCreated)
        let provedState = try await coordinator.verifySecondFactor(method: .totp, code: "287082")
        XCTAssertEqual(provedState, .signedIn(snapshot: twoFactorAccount, selectedInstanceID: nil))
        XCTAssertFalse(coordinator.accountWasJustCreated)
    }

    func testBundledPageReceivesNewAccountHintAfterEmailCodeSignIn() async throws {
        let newAccount = snapshot(accountID: "account-new", instances: [])
        let existingAccount = snapshot(accountID: "account-existing", instances: [])

        let signedOutTransport = FakeMobileAuthTransport()
        let newOTPTransport = FakeMobileAuthTransport()
        newOTPTransport.verifyOTPAccountCreated = true
        newOTPTransport.verifyOTPHandler = { _, _ in newAccount }
        let existingOTPTransport = FakeMobileAuthTransport()
        existingOTPTransport.verifyOTPAccountCreated = false
        existingOTPTransport.verifyOTPHandler = { _, _ in existingAccount }

        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [
                signedOutTransport,
                newOTPTransport,
                existingOTPTransport,
                FakeMobileAuthTransport(),
            ]
        )
        let controller = MobileOnboardingViewController(
            coordinator: coordinator,
            startScreen: .instances
        )
        let (window, webView) = try present(controller, size: CGSize(width: 390, height: 844))
        defer { window.isHidden = true }

        let welcome = try await waitForJavaScriptValue(in: webView) {
            Self.enabledButtonScript("Continue with email")
        }
        XCTAssertTrue(welcome, "Welcome shows once the page's launch read has answered")

        let newAnswer = try await webView.callAsyncJavaScript(
            """
            const state = await window.avibeMobile.call('auth.verifyOtp', {
              email: 'new@example.com',
              code: '123456'
            });
            return {status: state.status, newAccount: state.new_account === true};
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? [String: Any]
        XCTAssertEqual(newAnswer?["status"] as? String, "signedIn")
        XCTAssertEqual(newAnswer?["newAccount"] as? Bool, true)
        XCTAssertTrue(coordinator.accountWasJustCreated)

        let afterLogoutAndExisting = try await webView.callAsyncJavaScript(
            """
            await window.avibeMobile.call('session.logout');
            const state = await window.avibeMobile.call('auth.verifyOtp', {
              email: 'existing@example.com',
              code: '123456'
            });
            return {status: state.status, hasNewAccount: 'new_account' in state};
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? [String: Any]
        XCTAssertEqual(afterLogoutAndExisting?["status"] as? String, "signedIn")
        XCTAssertEqual(afterLogoutAndExisting?["hasNewAccount"] as? Bool, false)
        XCTAssertFalse(coordinator.accountWasJustCreated)
    }

    func testAnExchangeThatFailsRotatesTheStoreAndIsNeverRetried() async throws {
        for failure in [
            MobileAccountError.invalidOrExpired,
            .providerEmailUnverified,
            MobileAccountError(code: "rate_limited", message: "slow down", retryAfterSeconds: 30),
            .network,
        ] {
            let defaults = makeDefaults()
            let store = makeAccountStore(defaults: defaults)
            let transport = FakeMobileAuthTransport()
            let web = FakeWebAuthenticator()
            var sentState = ""
            transport.providerStartHandler = { _, _, state in
                sentState = state
                return .browser(
                    transactionID: "transaction-1",
                    url: URL(string: "http://127.0.0.1:43127/api/mobile/auth/browser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA")!
                )
            }
            web.handler = { _, _, _ in URL(string: "https://127.0.0.1/mobile/auth/complete?code=one-time&state=\(sentState)")! }
            transport.providerExchangeHandler = { _, _, _ in throw failure }
            let coordinator = makeCoordinator(
                defaults: defaults,
                websiteDataStore: store,
                transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
                webAuthenticator: web
            )
            coordinator.activateAccountSurface()
            let started = store.identifier

            do {
                _ = try await coordinator.signInWithProvider(.github, presentationAnchor: UIWindow())
                XCTFail("Expected \(failure.code)")
            } catch let error as MobileAccountError {
                XCTAssertEqual(error.code, failure.code)
            }
            XCTAssertEqual(transport.providerExchanges.count, 1, failure.code)
            XCTAssertNotEqual(store.identifier, started, failure.code)
            XCTAssertNil(coordinator.currentAccount)
        }
    }

    func testProviderSignInThatDoesNotSignInRotatesTheStoreAndNeverExchanges() async throws {
        let cases: [(callback: (String) -> String, error: String)] = [
            ({ _ in "cancel" }, MobileAccountError.providerCancelled.code),
            ({ "https://127.0.0.1/mobile/auth/complete?error=cancelled&state=\($0)" }, MobileAccountError.providerCancelled.code),
            ({ "https://127.0.0.1/mobile/auth/complete?error=provider_email_unverified&state=\($0)" }, MobileAccountError.providerEmailUnverified.code),
            ({ "https://127.0.0.1/mobile/auth/complete?error=provider_unavailable&state=\($0)" }, MobileAccountError.providerUnavailable.code),
            ({ _ in "https://127.0.0.1/mobile/auth/complete?code=one-time&state=someone-else" }, MobileAccountError.invalidOrExpired.code),
        ]
        for (callback, expected) in cases {
            let defaults = makeDefaults()
            let store = makeAccountStore(defaults: defaults)
            let transport = FakeMobileAuthTransport()
            let web = FakeWebAuthenticator()
            var sentState = ""
            transport.providerStartHandler = { _, _, state in
                sentState = state
                return .browser(
                    transactionID: "transaction-1",
                    url: URL(string: "http://127.0.0.1:43127/api/mobile/auth/browser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA")!
                )
            }
            web.handler = { _, _, _ in
                let raw = callback(sentState)
                if raw == "cancel" { throw MobileAccountError.providerCancelled }
                return URL(string: raw)!
            }
            let coordinator = makeCoordinator(
                defaults: defaults,
                websiteDataStore: store,
                transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
                webAuthenticator: web
            )
            coordinator.activateAccountSurface()
            let started = store.identifier

            do {
                _ = try await coordinator.signInWithProvider(.google, presentationAnchor: UIWindow())
                XCTFail("Expected \(expected)")
            } catch let error as MobileAccountError {
                XCTAssertEqual(error.code, expected)
            }
            XCTAssertTrue(transport.providerExchanges.isEmpty, expected)
            XCTAssertNotEqual(store.identifier, started, expected)
            XCTAssertNil(coordinator.currentAccount)
            XCTAssertFalse(coordinator.accountWasJustCreated)
        }
    }

    func testProviderSignInRefusesABrowserAddressOffTheControlPlane() async throws {
        let transport = FakeMobileAuthTransport()
        let web = FakeWebAuthenticator()
        transport.providerStartHandler = { _, _, _ in
            .browser(
                transactionID: "transaction-1",
                url: URL(string: "https://accounts.google.com/o/oauth2/v2/auth?launch=x")!
            )
        }
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
            webAuthenticator: web
        )
        coordinator.activateAccountSurface()
        do {
            _ = try await coordinator.signInWithProvider(.google, presentationAnchor: UIWindow())
            XCTFail("Expected network")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error.code, MobileAccountError.network.code)
        }
        XCTAssertTrue(web.opened.isEmpty)
        XCTAssertTrue(transport.providerExchanges.isEmpty)
    }

    func testAppleSignInSendsTheHashedServerNonceAndPostsTheTokenAndCode() async throws {
        let transport = FakeMobileAuthTransport()
        let apple = FakeAppleAuthorizer()
        var sentState = ""
        transport.providerStartHandler = { _, _, state in
            sentState = state
            return .apple(transactionID: "transaction-1", nonce: "server-nonce")
        }
        apple.handler = { nonce, state in
            XCTAssertEqual(nonce, MobileAppleNonce.hashed("server-nonce"))
            XCTAssertEqual(state, sentState)
            return MobileAppleCredential(identityToken: "id-token", authorizationCode: "auth-code", state: state)
        }
        let fresh = snapshot(accountID: "account-1")
        transport.appleExchangeHandler = { _, _, _, _ in
            MobileProviderExchange(discovery: .signedIn(fresh), accountCreated: false)
        }
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
            appleAuthorizer: apple
        )
        coordinator.activateAccountSurface()

        let state = try await coordinator.signInWithProvider(.apple, presentationAnchor: UIWindow())

        XCTAssertEqual(state, .signedIn(snapshot: fresh, selectedInstanceID: nil))
        // Lowercase hex of SHA256 over the raw nonce.
        XCTAssertEqual(
            MobileAppleNonce.hashed("server-nonce"),
            SHA256.hash(data: Data("server-nonce".utf8)).map { String(format: "%02x", $0) }.joined()
        )
        let start = try XCTUnwrap(transport.providerStarts.first)
        let exchange = try XCTUnwrap(transport.appleExchanges.first)
        XCTAssertEqual(start.provider, .apple)
        XCTAssertEqual(exchange.transactionID, "transaction-1")
        XCTAssertEqual(exchange.identityToken, "id-token")
        XCTAssertEqual(exchange.authorizationCode, "auth-code")
        XCTAssertEqual(MobileProviderSecrets.challenge(for: exchange.verifier), start.challenge)
        XCTAssertTrue(transport.providerExchanges.isEmpty)
        XCTAssertFalse(coordinator.accountWasJustCreated)
    }

    func testAppleSignInThatDoesNotSignInRotatesTheStoreAndNeverExchanges() async throws {
        let cases: [(answer: (String) throws -> MobileAppleCredential, start: MobileProviderStart, error: String)] = [
            ({ _ in throw MobileAccountError.providerCancelled }, .apple(transactionID: "t", nonce: "n"), "provider_cancelled"),
            ({ _ in throw MobileAccountError.network }, .apple(transactionID: "t", nonce: "n"), "network"),
            ({ _ in MobileAppleCredential(identityToken: "i", authorizationCode: "c", state: "someone-else") }, .apple(transactionID: "t", nonce: "n"), "invalid_or_expired"),
            ({ _ in MobileAppleCredential(identityToken: "i", authorizationCode: "c", state: nil) }, .apple(transactionID: "t", nonce: "n"), "invalid_or_expired"),
            // The backend answered the browser class for Apple: nothing opens.
            ({ MobileAppleCredential(identityToken: "i", authorizationCode: "c", state: $0) },
             .browser(transactionID: "t", url: URL(string: "http://127.0.0.1:43127/api/mobile/auth/browser?launch=l")!), "network"),
        ]
        for (answer, start, expected) in cases {
            let defaults = makeDefaults()
            let store = makeAccountStore(defaults: defaults)
            let transport = FakeMobileAuthTransport()
            let apple = FakeAppleAuthorizer()
            let web = FakeWebAuthenticator()
            transport.providerStartHandler = { _, _, _ in start }
            apple.handler = { _, state in try answer(state) }
            let coordinator = makeCoordinator(
                defaults: defaults,
                websiteDataStore: store,
                transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport()],
                webAuthenticator: web,
                appleAuthorizer: apple
            )
            coordinator.activateAccountSurface()
            let started = store.identifier
            do {
                _ = try await coordinator.signInWithProvider(.apple, presentationAnchor: UIWindow())
                XCTFail("Expected \(expected)")
            } catch let error as MobileAccountError {
                XCTAssertEqual(error.code, expected)
            }
            XCTAssertTrue(transport.appleExchanges.isEmpty, expected)
            XCTAssertTrue(web.opened.isEmpty, expected)
            XCTAssertNotEqual(store.identifier, started, expected)
        }
    }

    func testSigningOutWhileTheSignInWindowIsOpenClosesItAndDropsTheAttempt() async throws {
        let transport = FakeMobileAuthTransport()
        let web = FakeWebAuthenticator()
        let opened = expectation(description: "window open")
        var close: CheckedContinuation<URL, Error>?
        web.handler = { _, _, _ in
            try await withCheckedThrowingContinuation { continuation in
                close = continuation
                opened.fulfill()
            }
        }
        web.onCancel = {
            close?.resume(throwing: MobileAccountError.providerCancelled)
            close = nil
        }
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport(), FakeMobileAuthTransport()],
            webAuthenticator: web
        )
        coordinator.activateAccountSurface()
        let attempt = Task { try await coordinator.signInWithProvider(.google, presentationAnchor: UIWindow()) }
        await fulfillment(of: [opened], timeout: 30)

        let state = try await coordinator.logout()

        XCTAssertEqual(state, .signedOut)
        // One at the attempt's own start, one from the sign-out.
        XCTAssertGreaterThanOrEqual(web.cancels, 2)
        switch await attempt.result {
        case .success:
            XCTFail("The open attempt must not sign in")
        case .failure(let error):
            XCTAssertEqual((error as? MobileAccountError)?.code, MobileAccountError.providerCancelled.code)
        }
        XCTAssertTrue(transport.providerExchanges.isEmpty)
    }

    // One token-owning operation at a time: while a sign-in window is open, no other sign-in
    // may start, and the late result of an attempt never touches a newer generation's store.
    func testAnOpenProviderAttemptHoldsTheCoordinatorAndItsLateResultLeavesTheNewerStore() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let transport = FakeMobileAuthTransport()
        let web = FakeWebAuthenticator()
        let opened = expectation(description: "window open")
        var release: CheckedContinuation<URL, Error>?
        web.handler = { _, _, _ in
            try await withCheckedThrowingContinuation { continuation in
                release = continuation
                opened.fulfill()
            }
        }
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [FakeMobileAuthTransport(), transport, FakeMobileAuthTransport(), FakeMobileAuthTransport()],
            webAuthenticator: web
        )
        coordinator.activateAccountSurface()
        let attempt = Task { try await coordinator.signInWithProvider(.google, presentationAnchor: UIWindow()) }
        await fulfillment(of: [opened], timeout: 30)

        do {
            _ = try await coordinator.signInWithProvider(.github, presentationAnchor: UIWindow())
            XCTFail("A second attempt must not start")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .busy)
        }
        do {
            _ = try await coordinator.requestOTP(email: "alex@example.com")
            XCTFail("An email code must not start either")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .busy)
        }
        XCTAssertEqual(transport.providerStarts.count, 1)

        // Sign-out wins; the attempt's window is closed, and its own late answer arrives after.
        web.onCancel = {}
        _ = try await coordinator.logout()
        let afterSignOut = store.identifier
        release?.resume(returning: URL(string: "https://127.0.0.1/mobile/auth/complete?code=late&state=x")!)
        _ = await attempt.result
        XCTAssertEqual(store.identifier, afterSignOut)
        XCTAssertTrue(transport.providerExchanges.isEmpty)
    }

    // The advertised list decorates signed-out answers; a slow read never holds them up.
    // P1 (TestFlight 37.1): after signing out, Welcome showed email alone. The
    // signed-in start never read the list, and the fresh store's first read
    // took longer than the sign-out answer waits. Welcome must show the
    // advertised sign-ins at once and keep them current.
    func testWelcomeAfterSignOutShowsTheAdvertisedSignInsBeforeTheFreshStoreAnswers() async throws {
        let signedIn = FakeMobileAuthTransport()
        signedIn.session = snapshot(accountID: "account-1")
        signedIn.advertised = [.google, .github, .apple]
        // The store after sign-out is new: its first read is slow.
        let afterSignOut = FakeMobileAuthTransport()
        afterSignOut.advertised = [.google, .github, .apple]
        afterSignOut.advertisedDelay = 6_000_000_000
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [signedIn, afterSignOut, FakeMobileAuthTransport()]
            ),
            startScreen: .account
        )
        let (window, webView) = try present(controller, size: CGSize(width: 390, height: 844))
        defer { window.isHidden = true }

        let canSignOut = try await waitForJavaScriptValue(in: webView) {
            Self.enabledButtonScript("Sign out on this device")
        }
        XCTAssertTrue(canSignOut)
        _ = try await webView.evaluateJavaScript(Self.clickButtonScript("Sign out on this device"))

        let shown = try await waitUntil(seconds: 4, in: webView) {
            Self.welcomeMarksScript(["Continue with Google", "Continue with GitHub", "Continue with Apple"])
        }
        XCTAssertTrue(shown, "Welcome after sign-out shows the advertised sign-ins")
    }

    func testWelcomeOnAColdStartShowsTheLastAdvertisedSignInsWhenTheReadFails() async throws {
        let defaults = makeDefaults()
        // What an earlier launch read; this launch's read fails.
        defaults.set(["github"], forKey: "avibe.mobile.advertisedProviders")
        // A signed-out start may rotate to a fresh store: every store's read fails.
        let transports = (0..<3).map { _ in FakeMobileAuthTransport() }
        transports.forEach { $0.advertised = nil }
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(defaults: defaults, transports: transports)
        )
        let (window, webView) = try present(controller, size: CGSize(width: 390, height: 844))
        defer { window.isHidden = true }

        let shown = try await waitUntil(seconds: 4, in: webView) {
            Self.welcomeMarksScript(["Continue with GitHub"])
        }
        XCTAssertTrue(shown)
        let others = try await webView.evaluateJavaScript(
            Self.welcomeMarksScript(["Continue with Google"])
        ) as? Bool
        XCTAssertEqual(others, false)
    }

    private static func enabledButtonScript(_ text: String) -> String {
        """
        Array.from(document.querySelectorAll('button')).some(b =>
          b.textContent.trim() === '\(text)' && !b.disabled)
        """
    }

    private static func clickButtonScript(_ text: String) -> String {
        """
        Array.from(document.querySelectorAll('button'))
          .find(b => b.textContent.trim() === '\(text)').click()
        """
    }

    /// Welcome with exactly these provider marks, by their VoiceOver labels.
    private static func welcomeMarksScript(_ labels: [String]) -> String {
        let list = labels.map { "'\($0)'" }.joined(separator: ",")
        return """
        (() => {
          const welcome = Array.from(document.querySelectorAll('button'))
            .some(b => b.textContent.trim() === 'Continue with email');
          const marks = Array.from(document.querySelectorAll('button[aria-label^="Continue with"]'))
            .map(b => b.getAttribute('aria-label'));
          return welcome && JSON.stringify(marks) === JSON.stringify([\(list)]);
        })()
        """
    }

    /// Polls `script` until it is true or `seconds` pass.
    private func waitUntil(
        seconds: Double,
        in webView: WKWebView,
        script: () -> String
    ) async throws -> Bool {
        try await WebKitReadiness.waitForDocument(in: webView)
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .milliseconds(Int(seconds * 1000)))
        while clock.now < deadline {
            if try await webView.evaluateJavaScript(script()) as? Bool == true {
                return true
            }
            try await Task.sleep(for: .milliseconds(100))
        }
        return false
    }

    func testTheAdvertisedListIsReadWithinItsBoundOrTheLastOneServes() async throws {
        let defaults = makeDefaults()
        // Never read, and this read fails: none, so Welcome shows email alone.
        let failing = FakeMobileAuthTransport()
        failing.advertised = nil
        let first = makeCoordinator(defaults: defaults, transports: [failing])
        first.activateAccountSurface()
        let none = await first.advertisedProviders(within: 5)
        XCTAssertNil(none)

        let transport = FakeMobileAuthTransport()
        transport.advertised = [.github, .apple]
        transport.passkeyAdvertised = true
        let coordinator = makeCoordinator(defaults: defaults, transports: [transport])
        coordinator.activateAccountSurface()
        let quick = await coordinator.advertisedProviders(within: 5)
        XCTAssertEqual(quick, [.github, .apple])
        XCTAssertTrue(coordinator.lastAdvertisedPasskey, "passkey sign-in rides on the same read")

        // A slow read never holds the answer up; the last list serves meanwhile.
        transport.advertised = [.google]
        transport.advertisedDelay = 5_000_000_000
        let clock = ContinuousClock()
        let started = clock.now
        let slow = await coordinator.advertisedProviders(within: 0.05)
        XCTAssertEqual(slow, [.github, .apple])
        XCTAssertLessThan(clock.now - started, .seconds(2))

        // The list outlives the process: a later launch whose read fails shows it.
        let relaunched = makeCoordinator(defaults: defaults, transports: [failing])
        relaunched.activateAccountSurface()
        let remembered = await relaunched.advertisedProviders(within: 5)
        XCTAssertEqual(remembered, [.github, .apple])
        let rememberedMethods = await relaunched.signInMethods(within: 5)
        XCTAssertEqual(rememberedMethods, MobileSignInMethods(providers: [.github, .apple], passkey: true))
    }

    func testSignInWithProviderAcceptsOnlyGoogleGitHubOrApple() async throws {
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [FakeMobileAuthTransport(), FakeMobileAuthTransport(), FakeMobileAuthTransport()]
            ),
            startScreen: .instances
        )
        let (window, webView) = try present(controller, size: CGSize(width: 390, height: 844))
        defer { window.isHidden = true }
        try await WebKitReadiness.waitForDocument(in: webView)
        for params in [
            "{}",
            "{provider: 'microsoft'}",
            "{provider: 'GOOGLE'}",
            "{provider: 'google', url: 'https://example.com/'}",
            "{provider: 1}",
        ] {
            let code = try await webView.callAsyncJavaScript(
                """
                try {
                  await window.avibeMobile.call('auth.signInWithProvider', \(params));
                  return 'missing-error';
                } catch (error) {
                  return error.code;
                }
                """,
                arguments: [:],
                in: nil,
                contentWorld: .page
            ) as? String
            XCTAssertEqual(code, "invalid_argument", params)
        }
    }

    func testSheetRejectsAuthMethodsWithoutMutatingTheRuntime() async throws {
        for mode in [MobileOnboardingStartScreen.sheet, .sheetInstances, .sheetAccount] {
            try await exerciseSheetAuthRestriction(mode)
        }
    }

    private func exerciseSheetAuthRestriction(_ startScreen: MobileOnboardingStartScreen) async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        var requestCount = 0
        transport.requestOTPHandler = { _ in
            requestCount += 1
            return 60
        }
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [transport]
        )
        let controller = MobileOnboardingViewController(
            coordinator: coordinator,
            startScreen: startScreen
        )
        let (window, webView) = try present(
            controller,
            size: CGSize(width: 390, height: 844)
        )
        defer { window.isHidden = true }

        _ = try await waitForJavaScriptValue(in: webView) {
            "document.body.textContent.includes(\"Personal Avibe\")"
        }
        let result = try await webView.callAsyncJavaScript(
            """
            try {
              await window.avibeMobile.call('auth.requestOtp', {email: 'alex@example.com'});
              return 'missing-error';
            } catch (error) {
              return error.code;
            }
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? String
        XCTAssertEqual(result, MobileAccountError.forbidden.code)
        XCTAssertEqual(requestCount, 0)
        let provider = try await webView.callAsyncJavaScript(
            """
            try {
              await window.avibeMobile.call('auth.signInWithProvider', {provider: 'google'});
              return 'missing-error';
            } catch (error) {
              return error.code;
            }
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? String
        XCTAssertEqual(provider, MobileAccountError.forbidden.code)
        XCTAssertTrue(transport.providerStarts.isEmpty)
        let passkey = try await webView.callAsyncJavaScript(
            """
            try {
              await window.avibeMobile.call('auth.signInWithPasskey');
              return 'missing-error';
            } catch (error) {
              return error.code;
            }
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? String
        XCTAssertEqual(passkey, MobileAccountError.forbidden.code)
        XCTAssertTrue(transport.primaryPasskeyVerifications.isEmpty)
        let providers = try await webView.callAsyncJavaScript(
            """
            try {
              await window.avibeMobile.call('auth.providers');
              return 'missing-error';
            } catch (error) {
              return error.code;
            }
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        ) as? String
        XCTAssertEqual(providers, MobileAccountError.forbidden.code)
        XCTAssertEqual(coordinator.currentAccount?.id, "account-1")
    }

    func testBundledPageSignsInWithThePasswordThroughTheBridge() async throws {
        let signedOutTransport = FakeMobileAuthTransport()
        let loginTransport = FakeMobileAuthTransport()
        let signedIn = snapshot(accountID: "account-1")
        loginTransport.signInWithPasswordHandler = { _, _ in
            MobilePasswordSignInDiscovery(
                discovery: .signedIn(signedIn),
                weakPasswordReasons: nil
            )
        }
        let controller = MobileOnboardingViewController(
            coordinator: makeCoordinator(
                defaults: makeDefaults(),
                transports: [signedOutTransport, loginTransport]
            )
        )
        let (window, webView) = try present(
            controller,
            size: CGSize(width: 390, height: 844)
        )
        defer {
            window.isHidden = true
        }

        let welcome = try await waitForJavaScriptValue(in: webView) {
            """
            (() => {
              const button = document.querySelector("main button");
              return button instanceof HTMLButtonElement && !button.disabled;
            })()
            """
        }
        XCTAssertTrue(welcome)
        let openedEmail = try await webView.evaluateJavaScript(
            """
            (() => {
              const button = document.querySelector("main button");
              if (!(button instanceof HTMLButtonElement) || button.disabled) {
                return false;
              }
              button.click();
              return true;
            })()
            """
        ) as? Bool
        XCTAssertEqual(openedEmail, true)
        let emailReady = try await waitForJavaScriptValue(in: webView) {
            """
            document.querySelector("#mobile-login-email") !== null
            """
        }
        XCTAssertTrue(emailReady)

        // "Sign in with password" is the email form's one secondary button. It
        // switches at once, before any email is typed.
        let openedPassword = try await webView.evaluateJavaScript(
            """
            (() => {
              const buttons = document.querySelectorAll("form button[type=button]");
              const button = buttons[0];
              if (buttons.length !== 1 || !(button instanceof HTMLButtonElement) || button.disabled) {
                return false;
              }
              button.click();
              return true;
            })()
            """
        ) as? Bool
        XCTAssertEqual(openedPassword, true)
        // One form: the visible email field is the saved login's username.
        let passwordReady = try await waitForJavaScriptValue(in: webView) {
            """
            (() => {
              const email = document.querySelector("#mobile-login-email");
              const password = document.querySelector("#mobile-login-password");
              return email instanceof HTMLInputElement
                && password instanceof HTMLInputElement
                && email.type === "email"
                && email.autocomplete === "username"
                && !email.readOnly
                && email.value === ""
                && document.activeElement === email
                && password.type === "password"
                && password.autocomplete === "current-password"
                && email.form === password.form
                && document.querySelectorAll("input[autocomplete=username]").length === 1;
            })()
            """
        }
        XCTAssertTrue(passwordReady)
        let enteredEmail = try await replaceText(
            "account-1@example.com",
            in: webView,
            selector: "#mobile-login-email"
        )
        XCTAssertTrue(enteredEmail)
        let enteredPassword = try await replaceText(
            "correct horse battery",
            in: webView,
            selector: "#mobile-login-password"
        )
        XCTAssertTrue(enteredPassword)
        let submitted = try await webView.evaluateJavaScript(
            """
            (() => {
              const button = document.querySelector("form button[type=submit]");
              if (!(button instanceof HTMLButtonElement) || button.disabled) {
                return false;
              }
              button.click();
              return true;
            })()
            """
        ) as? Bool
        XCTAssertEqual(submitted, true)

        let reachedInstances = try await waitForJavaScriptValue(in: webView) {
            """
            document.body.textContent.includes("Personal Avibe")
            """
        }
        XCTAssertTrue(reachedInstances)
        XCTAssertEqual(loginTransport.passwordAttempts.map(\.email), ["account-1@example.com"])
        XCTAssertEqual(
            loginTransport.passwordAttempts.map(\.password),
            ["correct horse battery"]
        )
    }

    func testBridgeRequestDescriptionsNameParametersWithoutValues() throws {
        let request = try MobileBridgeRequest.parse([
            "method": "auth.signInWithPassword",
            "params": [
                "email": "alex@example.com",
                "password": "correct horse battery",
            ],
        ])
        XCTAssertEqual(request.method, .authSignInWithPassword)
        var dumped = ""
        dump(request, to: &dumped)
        for rendered in [
            String(describing: request),
            String(reflecting: request),
            "\(request)",
            dumped,
        ] {
            XCTAssertFalse(rendered.contains("correct horse battery"), rendered)
            XCTAssertFalse(rendered.contains("alex@example.com"), rendered)
            XCTAssertTrue(rendered.contains("password"), rendered)
        }
    }

    func testBundledOriginAndResourcePathStayClosed() throws {
        XCTAssertTrue(
            MobileBundleSchemeHandler.isTrustedBundleURL(
                URL(string: "avibe-app://bundle/mobile.html#account")
            )
        )
        for url in [
            "avibe-app://bundle:443/mobile.html",
            "avibe-app://user@bundle/mobile.html",
            "avibe-app://other/mobile.html",
            "https://bundle/mobile.html",
        ] {
            XCTAssertFalse(
                MobileBundleSchemeHandler.isTrustedBundleURL(URL(string: url)),
                url
            )
        }

        let handler = MobileBundleSchemeHandler(
            rootDirectoryURL: URL(fileURLWithPath: "/tmp/MobileApp")
        )
        XCTAssertThrowsError(
            try handler.resolveResourceURL(
                URL(string: "avibe-app://bundle/%2E%2E/Info.plist")!
            )
        )
    }

    func testRuntimeBridgeKeepsCapabilityMethodsAndInternalHistorySignalClosed() throws {
        let showAccountRequest = try XCTUnwrap(
            NativeBridgeRequest.parse(["method": "app.showAccount"]).success
        )
        XCTAssertEqual(showAccountRequest.method, .appShowAccount)
        let registrationRequest = try XCTUnwrap(
            NativeBridgeRequest.parse(
                ["method": "app.setAccountActionAvailable"]
            ).success
        )
        XCTAssertEqual(
            registrationRequest.method,
            .appSetAccountActionAvailable
        )
        let historyRequest = try XCTUnwrap(
            NativeBridgeRequest.parse(
                ["method": "navigation.historyChanged"]
            ).success
        )
        XCTAssertEqual(historyRequest.method, .navigationHistoryChanged)
        XCTAssertNil(NativeShellMetadata.capabilities["navigation"])
        XCTAssertNil(NativeShellMetadata.capabilities["appearance"])
        XCTAssertEqual(NativeShellMetadata.capabilities["systemSchedule"], 1)
        XCTAssertEqual(NativeShellMetadata.capabilities["device"], 1)
        // The shipped build announces the device channel (#4510); one built
        // with the switch off announces nothing (DeviceLinkTests).
        let announced = NativeShellMetadata(shellVersion: "1", userAgentVersion: "1").capabilities
        XCTAssertEqual(announced["deviceLink"], 1)
        XCTAssertEqual(announced["deviceHealthApproval"], 1)
        // Lock Screen progress ships v2 (partner conversation card + temporary Agent card).
        XCTAssertEqual(NativeShellMetadata.capabilities["lockScreenProgress"], 2)
        XCTAssertNil(NativeShellMetadata.capabilities["liveActivities"])

        // Single registration source: NativeBridgeRequest.parse resolves only
        // NativeBridgeMethod(rawValue:), and NativeBridgeHandler.handle switches
        // exhaustively on NativeBridgeMethod with no default branch, so the
        // compiler enforces that every registered case is dispatched and no
        // unregistered string can reach dispatch.
        let registeredMethods = Set(NativeBridgeMethod.allCases.map(\.rawValue))
        XCTAssertEqual(registeredMethods.count, NativeBridgeMethod.allCases.count)
        for method in NativeBridgeMethod.allCases {
            let parsed = try XCTUnwrap(
                NativeBridgeRequest.parse(["method": method.rawValue]).success,
                "Registered bridge method failed to parse: \(method.rawValue)"
            )
            XCTAssertEqual(parsed.method, method)
        }
        for unknown in ["navigation.back", "auth.getToken", "unknown.method"] {
            switch NativeBridgeRequest.parse(["method": unknown]) {
            case .failure(let error):
                XCTAssertEqual(
                    error,
                    .unsupported,
                    "Unexpected error for unregistered bridge method: \(unknown)"
                )
            case .success(let request):
                XCTFail(
                    "Unregistered bridge method should be rejected: \(unknown) (parsed as \(request.method.rawValue))"
                )
            }
        }

        // Internal shell-injected signals stay closed to their single hook and
        // are never advertised in NativeShellMetadata.capabilities.
        XCTAssertEqual(
            NativeBridgeMethod.allCases
                .map(\.rawValue)
                .filter { $0.hasPrefix("navigation.") },
            ["navigation.historyChanged"]
        )
        XCTAssertEqual(
            NativeBridgeMethod.allCases
                .map(\.rawValue)
                .filter { $0.hasPrefix("appearance.") },
            ["appearance.colorSchemeChanged"]
        )

        // Withdrawn Lock Screen / Live Activity methods stay recognized (so
        // older pages receive a clean refusal) and closed while capabilities
        // remain nil; live refusal is verified in
        // TurnActivityTests.testBridgeRefusesV1AndDispatchesOnlyV2.
        let withdrawnMethods: Set<String> = [
            "liveActivity.setting",
            "liveActivity.setSetting",
            "liveActivity.observe",
            "liveActivity.status",
            "liveActivity.start",
            "liveActivity.stop",
            "liveActivity.openSettings",
        ]
        XCTAssertEqual(
            Set(
                NativeBridgeMethod.allCases
                    .map(\.rawValue)
                    .filter { $0.hasPrefix("liveActivity.") }
            ),
            withdrawnMethods
        )

        // Capability contract method names depended on by the Web UI and
        // injected bridge script. Checked for presence (not closed equality)
        // so renaming or dropping a contract method fails immediately while
        // adding a new bridge method requires no edit here unless it matches
        // the sensitive-name guard.
        let requiredPageMethods = [
            "app.info",
            "app.openExternal",
            "app.openShowInSafari",
            "app.setAccountActionAvailable",
            "app.showAccount",
            "app.showInstances",
            "appLock.setPolicy",
            "appLock.status",
            "badge.set",
            "device.describe",
            "device.linkChallenge",
            "device.linkRedeem",
            "direct.handover",
            "direct.measure",
            "direct.preference",
            "direct.setPreference",
            "direct.status",
            "haptics.impact",
            "haptics.notify",
            "haptics.selection",
            "health.connect",
            "notifications.reconcile",
            "page.reloadReason",
            "page.streamReconnect",
            "push.openedAck",
            "push.status",
            "push.subscribe",
            "push.unsubscribe",
            "share.capabilities",
            "share.present",
            "systemSchedule.cancel",
            "systemSchedule.capabilities",
            "systemSchedule.request",
            "viewport.setOuterScrollLocked",
            "voice.captureKeepAwake",
            "voice.capturePrepare",
            "voice.captureStart",
            "voice.captureStop",
            "voice.holdAdopt",
            "voice.holdReject",
            "voice.holdSurfaces",
            "voice.permission",
            "voice.requestPermission",
        ]
        for method in requiredPageMethods {
            XCTAssertNotNil(
                NativeBridgeMethod(rawValue: method),
                "Missing required page-facing bridge method: \(method)"
            )
        }

        // Guard against unexpected credential-, secret-, or session-bearing
        // bridge methods entering the page-callable surface without review.
        // Any intentional method whose name matches a pattern below must be
        // added to `allowedSensitiveMethods` with its security rationale.
        // (Current credential-adjacent flows such as `push.subscribe` and
        // `device.linkRedeem` stay narrow by design and do not expose raw
        // token/session/keychain names.)
        let sensitiveNamePatterns = [
            "credential",
            "token",
            "secret",
            "password",
            "bearer",
            "cookie",
            "keychain",
            "session",
            "oauth",
            "vault",
        ]
        let allowedSensitiveMethods: [String: String] = [:]
        let matchesSensitivePattern: (String) -> Bool = { rawValue in
            let lowered = rawValue.lowercased()
            return sensitiveNamePatterns.contains { lowered.contains($0) }
        }
        XCTAssertTrue(matchesSensitivePattern("auth.readToken"))
        XCTAssertTrue(matchesSensitivePattern("vault.keychainGet"))
        XCTAssertFalse(matchesSensitivePattern("page.reloadReason"))

        let unexpectedSensitiveMethods = NativeBridgeMethod.allCases
            .map(\.rawValue)
            .filter { matchesSensitivePattern($0) && allowedSensitiveMethods[$0] == nil }
            .sorted()
        XCTAssertEqual(
            unexpectedSensitiveMethods,
            [],
            "Unexpected credential/session-bearing bridge method(s) require explicit review and allow-listing: \(unexpectedSensitiveMethods)"
        )
        let staleAllowListEntries = allowedSensitiveMethods.keys
            .filter { registeredMethods.contains($0) && !matchesSensitivePattern($0) }
            .sorted()
        XCTAssertEqual(
            staleAllowListEntries,
            [],
            "Remove allow-listed bridge methods that no longer match a sensitive pattern: \(staleAllowListEntries)"
        )
    }

    func testRuntimeConfigurationUsesTheAccountWebsiteDataStore() {
        let store = WKWebsiteDataStore.nonPersistent()
        let configuration = NativeBridgeConfiguration.make(
            instanceOrigin: WebOrigin(url: instance.url)!,
            websiteDataStore: store,
            setOuterScrollLocked: { _, _ in true }
        )

        XCTAssertTrue(configuration.websiteDataStore === store)
    }

    func testCatalogVersionDecodesAndProjectsWithoutAffectingAvailability() throws {
        for available in [true, false] {
            let original = MobileInstance(id: instance.id, name: instance.name, host: instance.host,
                url: instance.url, relationship: instance.relationship, ownerEmail: nil, available: available)
            for (input, expected): (Any?, String?) in [
                (nil, nil), (NSNull(), nil), (" \u{FEFF}3.2.15rc45 ", "3.2.15rc45"),
                ("3.2.15-rc.45", "3.2.15-rc.45"), (" ", nil), (42, nil),
                ("3.2.\u{001B}15", nil), ("3.2.\u{200B}15", nil), ("3.2.15\u{0085}", nil),
                (String(repeating: "3", count: 81), nil),
            ] {
                var wire = original.jsonObject
                wire["version"] = input
                let data = try JSONSerialization.data(withJSONObject: [
                    "account": ["id": "account-1", "email": "max@example.com"],
                    "instances": [wire],
                ])
                let snapshot = try JSONDecoder().decode(MobileSessionSnapshot.self, from: data)
                let decoded = try XCTUnwrap(snapshot.instances.first)
                XCTAssertEqual(decoded.available, available)
                XCTAssertEqual(decoded.version, expected)
                XCTAssertEqual(decoded, original, "Version changes must not change native selection equality")
                let projection = MobileSessionState.signedIn(snapshot: snapshot, selectedInstanceID: nil).jsonObject
                let rows = try XCTUnwrap(projection["instances"] as? [[String: Any]])
                if let expected {
                    XCTAssertEqual(rows.first?["version"] as? String, expected)
                    XCTAssertEqual(decoded.jsonObject["version"] as? String, expected)
                } else {
                    XCTAssertTrue(rows.first?["version"] is NSNull)
                    XCTAssertTrue(decoded.jsonObject["version"] is NSNull)
                }
            }
        }
    }

    func testSessionJSONUsesExplicitNulls() throws {
        let state = MobileSessionState.signedIn(
            snapshot: snapshot(accountID: "account-1"),
            selectedInstanceID: nil
        )

        XCTAssertTrue(JSONSerialization.isValidJSONObject(state.jsonObject))
        let data = try JSONSerialization.data(withJSONObject: state.jsonObject)
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: data) as? [String: Any]
        )
        XCTAssertTrue(object["selected_instance_id"] is NSNull)
        let instances = try XCTUnwrap(object["instances"] as? [[String: Any]])
        XCTAssertTrue(instances[0]["owner_email"] is NSNull)

        let owed = MobileSessionState.twoFactorRequired(
            MobileSecondFactorRequirement(email: nil, gate: .enroll, methods: [])
        ).jsonObject
        XCTAssertTrue(JSONSerialization.isValidJSONObject(owed))
        XCTAssertEqual(owed["status"] as? String, "twoFactorRequired")
        XCTAssertTrue(owed["email"] is NSNull)
        XCTAssertEqual(owed["gate"] as? String, "enroll")
        XCTAssertEqual(owed["methods"] as? [String], [])
    }

    func testExternalURLAllowlistAddsOnlyTheAccountSecurityAndDownloadPages() {
        XCTAssertTrue(
            MobileExternalURLPolicy.allows(
                URL(string: "https://avibe.bot/app/account/security")!
            )
        )
        XCTAssertTrue(
            MobileExternalURLPolicy.allows(
                URL(string: "https://avibe.bot/#install")!
            )
        )
        for url in [
            "http://avibe.bot/#install",
            "https://avibe.bot/",
            "https://avibe.bot/#install?next=/",
            "https://avibe.bot/#install/other",
            "https://avibe.bot.example.com/#install",
            "http://avibe.bot/app/account/security",
            "https://avibe.bot/app/account/security?next=/",
            "https://avibe.bot/app/account",
            "https://avibe.bot.example.com/app/account/security",
        ] {
            XCTAssertFalse(MobileExternalURLPolicy.allows(URL(string: url)!), url)
        }
    }

    func testExternalURLAllowlistAddsOnlyTheBundledLicenseSources() throws {
        let archive = "https://static.crates.io/crates/uniffi/uniffi-0.31.2.crate"
        let upstream = "https://github.com/mozilla/uniffi-rs/tree/05b45b110f652d58d94c653992aeb3adc3a094f4"
        let data = try JSONSerialization.data(withJSONObject: [
            "sources": [
                ["version": "0.31.2", "upstream": upstream, "crates": [["name": "uniffi", "registry": archive]]],
                ["version": "1", "upstream": "http://github.com/x/y", "crates": [["name": "x", "registry": "https://example.com/x.crate"]]],
            ],
            "groups": [["title": "MIT", "text": "https://github.com/linked/in-a-text", "components": []]],
        ])
        let sources = MobileExternalURLPolicy.licenseSourceURLs(from: data)
        XCTAssertEqual(sources, [archive, upstream])
        XCTAssertTrue(MobileExternalURLPolicy.allows(URL(string: archive)!, licenseSources: sources))
        XCTAssertTrue(MobileExternalURLPolicy.allows(URL(string: upstream)!, licenseSources: sources))
        for url in [
            "https://github.com/mozilla/uniffi-rs",
            "https://github.com/linked/in-a-text",
            "http://github.com/x/y",
            "https://example.com/x.crate",
            "\(archive)?download=1",
        ] {
            XCTAssertFalse(MobileExternalURLPolicy.allows(URL(string: url)!, licenseSources: sources), url)
        }
        XCTAssertEqual(MobileExternalURLPolicy.licenseSourceURLs(from: Data("not json".utf8)), [])
    }

    func testDebugControlPlaneOverrideIsBuildBounded() {
        let override = URL(string: "http://127.0.0.1:43127")!
        let configuration = MobileControlPlaneConfiguration(
            arguments: [
                "Avibe",
                "-AvibeControlPlaneURL",
                override.absoluteString,
            ]
        )

        #if DEBUG
        XCTAssertEqual(configuration.baseURL, override)
        #else
        XCTAssertEqual(
            configuration.baseURL,
            MobileControlPlaneConfiguration.productionURL
        )
        #endif
        XCTAssertFalse(
            MobileControlPlaneConfiguration.isAllowedDebugURL(
                URL(string: "http://example.com")!
            )
        )
    }

    func testSelectionRestoresOnlyForTheSameAuthorizedAccount() async throws {
        let defaults = makeDefaults()
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        var opened: MobileInstance?
        let first = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport],
            onOpen: { opened = $0.instance }
        )
        first.activateAccountSurface()

        _ = try await first.bootstrap()
        let selected = try first.selectInstance(id: instance.id)

        XCTAssertEqual(opened, selected)
        XCTAssertTrue(firstTransport.invalidated)

        let restoredTransport = FakeMobileAuthTransport()
        restoredTransport.session = snapshot(accountID: "account-1")
        let restored = makeCoordinator(
            defaults: defaults,
            transports: [restoredTransport]
        )
        restored.activateAccountSurface()
        let restoredState = try await restored.bootstrap()
        XCTAssertEqual(
            restored.restorableRuntime(from: restoredState)?.instance,
            instance
        )

        let otherAccountTransport = FakeMobileAuthTransport()
        otherAccountTransport.session = snapshot(accountID: "account-2")
        let replacementTransport = FakeMobileAuthTransport()
        let mismatchedStore = makeAccountStore(defaults: defaults)
        let mismatchedStoreIdentifier = mismatchedStore.identifier
        let otherAccount = makeCoordinator(
            defaults: defaults,
            websiteDataStore: mismatchedStore,
            transports: [otherAccountTransport, replacementTransport]
        )
        otherAccount.activateAccountSurface()
        let otherState = try await otherAccount.bootstrap()
        XCTAssertEqual(otherState, .signedOut)
        XCTAssertNotEqual(
            mismatchedStore.identifier,
            mismatchedStoreIdentifier
        )
        XCTAssertNil(otherAccount.restorableRuntime(from: otherState))
    }

    /// `device.describe` answers only for a settled account: a session read
    /// that answers signed-out keeps the selection while it revokes push.
    func testNoAccountIsSettledWhileASignedOutReadRevokesPush() async throws {
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        var duringRevoke: [(account: String?, selected: String?)] = []
        var coordinator: MobileSessionCoordinator!
        coordinator = makeCoordinator(
            defaults: defaults,
            transports: [transport] + (0..<3).map { _ in FakeMobileAuthTransport() },
            onPreparePushLogout: { _ in
                duringRevoke.append((coordinator.settledAccountID, coordinator.selectedInstance?.id))
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        XCTAssertEqual(coordinator.settledAccountID, "account-1")

        transport.session = nil
        _ = try? await coordinator.refresh()

        XCTAssertEqual(duringRevoke.count, 1)
        XCTAssertNil(duringRevoke.first?.account)
        XCTAssertEqual(duringRevoke.first?.selected, instance.id)
        XCTAssertNil(coordinator.settledAccountID)
    }

    func testSignedOutBootstrapPreparesPushLogoutBeforeStoreReplacement()
        async throws
    {
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        var events: [String] = []
        var coordinator: MobileSessionCoordinator!
        transport.pushManagementHandler = { _ in
            events.append("push.management")
            return PushManagementResponse(statusCode: 200, body: [:])
        }
        coordinator = makeCoordinator(
            defaults: defaults,
            transports: [transport, FakeMobileAuthTransport()],
            onPrepareAccountTransition: {
                events.append("account.transition")
                return []
            },
            onPreparePushLogout: { _ in
                events.append("push.logout")
                _ = try? await coordinator.pushManagementRequest(
                    PushManagementRequest(
                        method: "POST",
                        path: "/api/push/apns/installations/revoke",
                        headers: [:],
                        body: nil
                    )
                )
            }
        )
        coordinator.activateAccountSurface()

        let state = try await coordinator.bootstrap()
        XCTAssertEqual(state, .signedOut)
        XCTAssertEqual(
            events,
            ["push.logout", "push.management", "account.transition"]
        )
    }

    /// The owner's morning, end to end below the view: notifications on with
    /// a device token held, sign out, sign in again in the same process,
    /// open the instance, and turn notifications on. The account
    /// coordinator and the push coordinator are the real ones, wired as
    /// `AppModel` wires them; the account transport, the push keychain, the
    /// notification center, the system permission and APNs are stand-ins.
    /// APNs answers the subscription's registration with a main-queue block
    /// queued ahead of its provider reconciliation (#3837's race). The
    /// subscription must still register.
    func testEnableNotificationsAfterSignOutAndSignInInSameSessionSucceeds()
        async throws
    {
        let defaults = makeDefaults()
        let token = Data(repeating: 41, count: 32)
        let installationID = UUID()
        let keychain = InMemoryPushKeychainStore()
        keychain.installation = PushInstallationState(
            installationID: installationID,
            installationSecret: Data(repeating: 12, count: 32),
            accountID: "account-1",
            bindGeneration: 1,
            providerGeneration: 5,
            provider: PushProviderState(
                deviceToken: token,
                environment: "sandbox",
                topic: "bot.avibe.ios",
                generation: 5
            ),
            pendingBulkRevokeThroughGeneration: nil
        )
        let generationStore = InMemoryPushGenerationStore()
        generationStore.generation = 1
        try keychain.saveRecord(PushKeyRecord(
            kid: "morning-key",
            instanceOrigin: instance.url.absoluteString,
            accountID: "account-1",
            accountGeneration: 1,
            bindGeneration: 1,
            privateKey: P256.KeyAgreement.PrivateKey().rawRepresentation,
            authSecret: Data(repeating: 3, count: 16),
            vapidKeyHash: "morning",
            state: .active,
            pendingRevoke: false,
            replacementRegistrationIDs: []
        ))
        let marker = InMemoryPushInstallationMarkerStore()
        marker.installationID = installationID

        // Every account transport the coordinator makes reaches the same
        // account and the same push service, which answers 200.
        var requests: [String] = []
        let transports = (0..<24).map { _ in
            let transport = FakeMobileAuthTransport()
            transport.session = snapshot(accountID: "account-1")
            transport.pushManagementHandler = { request in
                let kind = request.path.split(separator: "/").last.map(String.init) ?? ""
                requests.append("\(request.method) \(request.path.contains("/registrations/") ? "registration" : kind)")
                return PushManagementResponse(statusCode: 200, body: [:])
            }
            return transport
        }
        var push: NativePushCoordinator!
        var registrations = 0
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: transports,
            // `AppModel.openRuntime` resumes push registration on every open.
            onOpen: { _ in push.resumeAfterAccountActivation() },
            onPreparePushLogout: { reason in await push.prepareForLogout(reason: reason) }
        )
        push = NativePushCoordinator(
            keychain: keychain,
            generationStore: generationStore,
            managementRequest: { request in
                try await coordinator.pushManagementRequest(request)
            },
            accountProvider: { coordinator.currentAccount },
            registerForRemoteNotifications: {
                registrations += 1
                // UIKit hands the token back as a main-queue block.
                DispatchQueue.main.async {
                    push.didRegister(deviceToken: token, environment: "sandbox")
                }
            },
            requestNotificationAuthorization: { true },
            notificationAuthorizationStatus: { .authorized },
            installationMarker: marker,
            notificationCenter: QuietPushNotificationCenter()
        )

        // Signed in, the instance open, notifications on.
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        try await settlePush()

        // Sign out: the push installation is revoked for this account.
        coordinator.activateAccountSurface()
        let signedOut = try await coordinator.logout()
        XCTAssertEqual(signedOut, .signedOut)
        XCTAssertTrue(requests.contains { $0.hasPrefix("POST revoke") }, "\(requests)")

        // Sign in again in the same process, and open the instance.
        let signedIn = try await coordinator.verifyOTP(
            email: "account-1@example.com",
            code: "123456"
        )
        guard case .signedIn = signedIn else {
            return XCTFail("Signing in again ended at \(signedIn).")
        }
        _ = try coordinator.selectInstance(id: instance.id)
        try await settlePush()

        // Turn notifications on.
        let beforeEnable = requests.count
        let registrationsBeforeEnable = registrations
        let vapidPublicKey = PushBase64URL.encode(
            P256.KeyAgreement.PrivateKey().publicKey.x963Representation
        )
        let subscription = try await push.subscribe(
            vapidPublicKey: vapidPublicKey,
            instanceOrigin: instance.url.absoluteString
        )
        try await settlePush()

        XCTAssertGreaterThan(registrations, registrationsBeforeEnable)
        let enable = Array(requests[beforeEnable...])
        XCTAssertEqual(enable.filter { $0 == "PUT binding" }.count, 1, "\(enable)")
        XCTAssertEqual(enable.filter { $0 == "PUT registration" }.count, 1, "\(enable)")
        XCTAssertTrue(enable.contains("PATCH provider"), "\(enable)")
        XCTAssertNotNil(subscription["endpoint"] as? String)
        let active = try keychain.listRecords().filter {
            $0.state == .active && $0.accountID == "account-1"
        }
        XCTAssertEqual(active.count, 1)
        XCTAssertFalse(keychain.installation?.providerPatchPending ?? true)
    }

    /// The owner's update morning (TestFlight 27.1 to 31.1): notifications on
    /// for the instance, then the App is updated. Its first launch finds the
    /// 24-hour account cookie gone, so avibe.bot asks the same account for
    /// its second factor again (403 `two_factor_required`); the account page
    /// reads the session once more while it still owes it, then the factor
    /// passes and the instance opens. Nothing ended the account session and
    /// the account did not change, so the instance's notification
    /// registration must survive: no bulk revoke, the record still active
    /// and the installation still bound. (Before, the page's refresh ran the
    /// sign-out push cleanup on the owed factor, and every update cost the
    /// owner his notifications.)
    func testAnUpdateLaunchThatOwesTheSecondFactorKeepsNotifications()
        async throws
    {
        let defaults = makeDefaults()
        let token = Data(repeating: 43, count: 32)
        let installationID = UUID()
        let keychain = InMemoryPushKeychainStore()
        keychain.installation = PushInstallationState(
            installationID: installationID,
            installationSecret: Data(repeating: 13, count: 32),
            accountID: "account-1",
            bindGeneration: 5,
            providerGeneration: 1229,
            provider: PushProviderState(
                deviceToken: token,
                environment: "production",
                topic: "bot.avibe.ios",
                generation: 1229
            ),
            providerPatchPending: false,
            pendingBulkRevokeThroughGeneration: nil
        )
        let generationStore = InMemoryPushGenerationStore()
        generationStore.generation = 7
        let vapidPublicKey = PushBase64URL.encode(
            P256.KeyAgreement.PrivateKey().publicKey.x963Representation
        )
        let vapidKeyHash = SHA256.hash(
            data: try XCTUnwrap(PushBase64URL.decode(vapidPublicKey))
        ).map { String(format: "%02x", $0) }.joined()
        try keychain.saveRecord(PushKeyRecord(
            kid: "studio-key",
            instanceOrigin: instance.url.absoluteString,
            accountID: "account-1",
            accountGeneration: 7,
            bindGeneration: 5,
            privateKey: P256.KeyAgreement.PrivateKey().rawRepresentation,
            authSecret: Data(repeating: 4, count: 16),
            vapidKeyHash: vapidKeyHash,
            state: .active,
            pendingRevoke: false,
            replacementRegistrationIDs: []
        ))
        let marker = InMemoryPushInstallationMarkerStore()
        marker.installationID = installationID

        // Before the update: signed in with the instance selected.
        let before = FakeMobileAuthTransport()
        before.session = snapshot(accountID: "account-1")
        let previous = makeCoordinator(defaults: defaults, transports: [before])
        previous.activateAccountSurface()
        _ = try await previous.bootstrap()
        _ = try previous.selectInstance(id: instance.id)

        // The updated App's first launch: a new process over the same
        // defaults, keychain and account store. avibe.bot owes the second
        // factor until it passes.
        let requirement = MobileSecondFactorRequirement(
            email: "account-1@example.com",
            gate: .challenge,
            methods: [.passkey]
        )
        var requests: [String] = []
        let transports = (0..<8).map { _ in
            let transport = FakeMobileAuthTransport()
            transport.secondFactor = requirement
            transport.pushManagementHandler = { request in
                let kind = request.path.split(separator: "/").last.map(String.init) ?? ""
                requests.append("\(request.method) \(request.path.contains("/registrations/") ? "registration" : kind)")
                return PushManagementResponse(statusCode: 200, body: [:])
            }
            return transport
        }
        var push: NativePushCoordinator!
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: transports,
            onOpen: { _ in push.resumeAfterAccountActivation() },
            onPreparePushLogout: { reason in await push.prepareForLogout(reason: reason) },
            onReconcileInstancePush: { live, accountID in
                await push.revokeRegistrations(outside: live, accountID: accountID)
            }
        )
        push = NativePushCoordinator(
            keychain: keychain,
            generationStore: generationStore,
            managementRequest: { request in
                try await coordinator.pushManagementRequest(request)
            },
            accountProvider: { coordinator.currentAccount },
            registerForRemoteNotifications: {
                DispatchQueue.main.async {
                    push.didRegister(deviceToken: token, environment: "production")
                }
            },
            requestNotificationAuthorization: { true },
            notificationAuthorizationStatus: { .authorized },
            installationMarker: marker,
            notificationCenter: QuietPushNotificationCenter()
        )

        coordinator.activateAccountSurface()
        let launch = try await coordinator.bootstrap()
        XCTAssertEqual(launch, .twoFactorRequired(requirement))
        // The account page reads the session while it still owes the factor.
        let owed = try await coordinator.refresh()
        XCTAssertEqual(owed, .twoFactorRequired(requirement))
        try await settlePush()

        // The factor passes; the page reads the session and the instance opens.
        for transport in transports {
            transport.secondFactor = nil
            transport.session = snapshot(accountID: "account-1")
        }
        let passed = try await coordinator.refresh()
        XCTAssertEqual(
            passed,
            .signedIn(
                snapshot: snapshot(accountID: "account-1"),
                selectedInstanceID: instance.id
            )
        )
        _ = try coordinator.selectInstance(id: instance.id)
        try await settlePush()

        XCTAssertFalse(requests.contains { $0.hasPrefix("POST revoke") }, "\(requests)")
        XCTAssertFalse(requests.contains("DELETE registration"), "\(requests)")
        XCTAssertEqual(keychain.installation?.accountID, "account-1")
        XCTAssertEqual(keychain.installation?.bindGeneration, 5)
        XCTAssertNil(keychain.installation?.pendingBulkRevokeThroughGeneration)
        let record = try XCTUnwrap(keychain.loadRecord(kid: "studio-key"))
        XCTAssertEqual(record.state, .active)
        XCTAssertFalse(record.pendingRevoke)
        let status = try await push.status(
            vapidPublicKey: vapidPublicKey,
            instanceOrigin: instance.url.absoluteString
        )
        XCTAssertEqual(status["state"] as? String, "on", "\(status)")
    }

    /// Owing the second factor keeps push only for the account that owes it.
    /// If a different account comes out of it, that account first gets the
    /// sign-out push cleanup; the same account keeps its push, also across
    /// a relaunch while the factor is still owed. With no account to name,
    /// the cleanup runs as before.
    func testAnOwedSecondFactorKeepsPushOnlyForTheSameAccount() async throws {
        let requirement = MobileSecondFactorRequirement(
            email: "account-1@example.com", gate: .challenge, methods: [.totp]
        )
        for (name, passedAccount, expected) in [
            ("same account", "account-1", 0),
            ("other account", "account-2", 1),
        ] {
            let defaults = makeDefaults()
            let first = FakeMobileAuthTransport()
            first.session = snapshot(accountID: "account-1")
            let owing = FakeMobileAuthTransport()
            owing.secondFactor = requirement
            owing.verifySecondFactorHandler = { _ in
                .signedIn(self.snapshot(accountID: passedAccount))
            }
            var pushLogouts = 0
            let coordinator = makeCoordinator(
                defaults: defaults,
                transports: [first, owing] + (0..<3).map { _ in FakeMobileAuthTransport() },
                onPreparePushLogout: { _ in pushLogouts += 1 }
            )
            coordinator.activateAccountSurface()
            _ = try await coordinator.bootstrap()
            _ = try coordinator.selectInstance(id: instance.id)
            coordinator.activateAccountSurface()

            let answer1 = try await coordinator.refresh()
            XCTAssertEqual(answer1, .twoFactorRequired(requirement), name)
            XCTAssertEqual(pushLogouts, 0, name)

            // A relaunch while the factor is still owed keeps the same answer.
            let relaunchTransport = FakeMobileAuthTransport()
            relaunchTransport.secondFactor = requirement
            relaunchTransport.verifySecondFactorHandler = { _ in
                .signedIn(self.snapshot(accountID: passedAccount))
            }
            var relaunchLogouts = 0
            var relaunchReasons: [PushRevokeReason] = []
            let relaunched = makeCoordinator(
                defaults: defaults,
                transports: [relaunchTransport] + (0..<3).map { _ in FakeMobileAuthTransport() },
                onPreparePushLogout: { reason in
                    relaunchLogouts += 1
                    relaunchReasons.append(reason)
                }
            )
            relaunched.activateAccountSurface()
            let answer2 = try await relaunched.bootstrap()
            XCTAssertEqual(answer2, .twoFactorRequired(requirement), name)
            let answer3 = try await relaunched.refresh()
            XCTAssertEqual(answer3, .twoFactorRequired(requirement), name)
            XCTAssertEqual(relaunchLogouts, 0, name)

            let passed = try await relaunched.verifySecondFactor(method: .totp, code: "123456")
            guard case .signedIn(let signedIn, _) = passed else {
                return XCTFail("Expected a signed-in account: \(name)")
            }
            XCTAssertEqual(signedIn.account.id, passedAccount, name)
            XCTAssertEqual(relaunchLogouts, expected, name)
            // The factor passed for another account: that account changed.
            XCTAssertEqual(relaunchReasons, expected == 1 ? [.accountChanged] : [], name)
            XCTAssertEqual(pushLogouts, 0, name)
        }

        // Nobody to name (a cold launch that owes the factor with no saved
        // selection) is still no definite answer: nothing is revoked.
        let unknown = FakeMobileAuthTransport()
        unknown.secondFactor = requirement
        var pushLogouts = 0
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [unknown] + (0..<3).map { _ in FakeMobileAuthTransport() },
            onPreparePushLogout: { _ in pushLogouts += 1 }
        )
        coordinator.activateAccountSurface()
        let answer4 = try await coordinator.bootstrap()
        XCTAssertEqual(answer4, .twoFactorRequired(requirement))
        let answer5 = try await coordinator.refresh()
        XCTAssertEqual(answer5, .twoFactorRequired(requirement))
        XCTAssertEqual(pushLogouts, 0)
    }

    /// Each account-level push revoke names why (docs/plans/ios-push-relay-contract.md,
    /// revoke reasons): the person signed out, avibe.bot answered 401, or a different
    /// account signed in. The relay records it for diagnosis only.
    func testEachAccountPushRevokeNamesItsReason() async throws {
        // Signed out in the App.
        do {
            let transport = FakeMobileAuthTransport()
            transport.session = snapshot(accountID: "account-1")
            var reasons: [PushRevokeReason] = []
            let coordinator = makeCoordinator(
                defaults: makeDefaults(),
                transports: [transport] + (0..<3).map { _ in FakeMobileAuthTransport() },
                onPreparePushLogout: { reasons.append($0) }
            )
            coordinator.activateAccountSurface()
            _ = try await coordinator.bootstrap()
            _ = try await coordinator.logout()
            XCTAssertEqual(reasons, [.signedOut])
        }
        // avibe.bot answered the session read 401.
        do {
            let transport = FakeMobileAuthTransport()
            transport.session = snapshot(accountID: "account-1")
            var reasons: [PushRevokeReason] = []
            let coordinator = makeCoordinator(
                defaults: makeDefaults(),
                transports: [transport] + (0..<3).map { _ in FakeMobileAuthTransport() },
                onPreparePushLogout: { reasons.append($0) }
            )
            coordinator.activateAccountSurface()
            _ = try await coordinator.bootstrap()
            transport.session = nil
            _ = try await coordinator.refresh()
            XCTAssertEqual(reasons, [.sessionExpired])
        }
        // A relaunch whose session read answers 401.
        do {
            let defaults = makeDefaults()
            let first = FakeMobileAuthTransport()
            first.session = snapshot(accountID: "account-1")
            let previous = makeCoordinator(defaults: defaults, transports: [first])
            previous.activateAccountSurface()
            _ = try await previous.bootstrap()
            _ = try previous.selectInstance(id: instance.id)
            var reasons: [PushRevokeReason] = []
            let relaunched = makeCoordinator(
                defaults: defaults,
                transports: [FakeMobileAuthTransport()] + (0..<3).map { _ in FakeMobileAuthTransport() },
                onPreparePushLogout: { reasons.append($0) }
            )
            relaunched.activateAccountSurface()
            _ = try await relaunched.bootstrap()
            XCTAssertEqual(reasons, [.sessionExpired])
        }
        // The session read names another account than the one signed in.
        do {
            let transport = FakeMobileAuthTransport()
            transport.session = snapshot(accountID: "account-1")
            var reasons: [PushRevokeReason] = []
            let coordinator = makeCoordinator(
                defaults: makeDefaults(),
                transports: [transport] + (0..<3).map { _ in FakeMobileAuthTransport() },
                onPreparePushLogout: { reasons.append($0) }
            )
            coordinator.activateAccountSurface()
            _ = try await coordinator.bootstrap()
            transport.session = snapshot(accountID: "account-2")
            _ = try await coordinator.refresh()
            XCTAssertEqual(reasons, [.accountChanged])
        }
        // A different account signed in.
        do {
            let defaults = makeDefaults()
            let first = FakeMobileAuthTransport()
            first.session = snapshot(accountID: "account-1")
            let previous = makeCoordinator(defaults: defaults, transports: [first])
            previous.activateAccountSurface()
            _ = try await previous.bootstrap()
            _ = try previous.selectInstance(id: instance.id)
            let other = FakeMobileAuthTransport()
            other.session = snapshot(accountID: "account-2")
            var reasons: [PushRevokeReason] = []
            let relaunched = makeCoordinator(
                defaults: defaults,
                transports: [other] + (0..<3).map { _ in FakeMobileAuthTransport() },
                onPreparePushLogout: { reasons.append($0) }
            )
            relaunched.activateAccountSurface()
            _ = try await relaunched.bootstrap()
            XCTAssertEqual(reasons, [.accountChanged])
        }
    }

    /// A launch whose session check fails (no network, a timeout, a 503 or
    /// any 5xx: the transport's `network`), and the sheet's refresh failing
    /// the same way over a live runtime, are no answer at all. The App stays
    /// signed in: the account store is not replaced, the saved selection and
    /// the open runtime stay, no account transition runs, and push stays.
    /// Only a 401, another account or an explicit sign-out end the account.
    func testAFailedSessionCheckKeepsTheAccountItsDataAndPush() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let storeIdentifier = store.identifier
        let first = FakeMobileAuthTransport()
        first.session = snapshot(accountID: "account-1")
        let previous = makeCoordinator(defaults: defaults, transports: [first])
        previous.activateAccountSurface()
        _ = try await previous.bootstrap()
        _ = try previous.selectInstance(id: instance.id)

        // Every transport the relaunched App makes reaches the same avibe.bot,
        // which fails the check until `answer` is set.
        var answer: MobileSessionDiscovery?
        let transports = (0..<6).map { _ in
            let transport = FakeMobileAuthTransport()
            transport.fetchSessionHandler = {
                guard let answer else { throw MobileAccountError.network }
                return answer
            }
            return transport
        }
        var pushLogouts = 0
        var transitions = 0
        var runtime: MobileRuntimeContext?
        let relaunched = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: transports,
            onOpen: { runtime = $0 },
            onPrepareAccountTransition: {
                transitions += 1
                return []
            },
            onPreparePushLogout: { _ in pushLogouts += 1 }
        )
        relaunched.activateAccountSurface()
        do {
            _ = try await relaunched.bootstrap()
            XCTFail("A failed session check must be reported")
        } catch {
            XCTAssertEqual((error as? MobileAccountError)?.code, MobileAccountError.network.code)
        }
        do {
            _ = try await relaunched.refresh()
            XCTFail("A failed session check must be reported")
        } catch {
            XCTAssertEqual((error as? MobileAccountError)?.code, MobileAccountError.network.code)
        }
        XCTAssertEqual(pushLogouts, 0)
        XCTAssertEqual(transitions, 0)
        XCTAssertEqual(store.identifier, storeIdentifier)

        // The check answers again for the same account: the saved selection
        // is still there, nothing was revoked.
        answer = .signedIn(snapshot(accountID: "account-1"))
        let recovered = try await relaunched.refresh()
        XCTAssertEqual(
            recovered,
            .signedIn(snapshot: snapshot(accountID: "account-1"), selectedInstanceID: instance.id)
        )
        XCTAssertEqual(pushLogouts, 0)

        // Over a live runtime, the sheet's refresh fails the same way.
        _ = try relaunched.selectInstance(id: instance.id)
        let opened = try XCTUnwrap(runtime)
        relaunched.activateAccountSurface()
        answer = nil
        do {
            _ = try await relaunched.refresh()
            XCTFail("A failed session check must be reported")
        } catch {
            XCTAssertEqual((error as? MobileAccountError)?.code, MobileAccountError.network.code)
        }
        XCTAssertTrue(relaunched.isCurrentRuntime(opened))
        XCTAssertEqual(relaunched.currentAccount?.id, "account-1")
        XCTAssertEqual(store.identifier, storeIdentifier)
        XCTAssertEqual(transitions, 0)
        XCTAssertEqual(pushLogouts, 0)
    }

    /// Every signed-in answer hands the push side the account's listed
    /// origins once the operation has ended (it revokes the account's
    /// registrations outside them, from its own records: see
    /// NativePushCoordinatorTests). The account's push logout runs in no
    /// case; the runtime goes only when its own instance left the list at
    /// its address, and otherwise stays selected while the reconcile runs,
    /// whose own request is accepted rather than refused as busy.
    func testARefreshedListReconcilesPushAgainstTheListedOrigins() async throws {
        func instance(_ id: String, _ host: String) -> MobileInstance {
            MobileInstance(
                id: id, name: id, host: host,
                url: URL(string: "https://\(host)")!,
                relationship: "owner", ownerEmail: nil, available: true
            )
        }
        let selected = self.instance
        let team = instance("instance-2", "team-app.avibe.bot")
        let lab = instance("instance-3", "lab-app.avibe.bot")
        let moved = instance(selected.id, "alex-new.avibe.bot")
        let rows: [(name: String, before: [MobileInstance], after: [MobileInstance], live: Set<String>, keepsRuntime: Bool)] = [
            ("selected removed", [selected], [], [], false),
            ("selected moved", [selected], [moved], ["https://alex-new.avibe.bot"], false),
            ("others removed", [selected, team, lab], [selected], ["https://alex-app.avibe.bot"], true),
        ]
        for row in rows {
            let first = FakeMobileAuthTransport()
            first.session = snapshot(accountID: "account-1", instances: row.before)
            // How many transports the push requests borrow depends on when
            // each pass runs against the account surface; every one after
            // the first reaches avibe.bot listing the refreshed instances.
            let later = (0..<8).map { _ in
                let transport = FakeMobileAuthTransport()
                transport.session = self.snapshot(accountID: "account-1", instances: row.after)
                return transport
            }
            var pushLogouts = 0
            var reconciles: [(Set<String>, String)] = []
            var runtime: MobileRuntimeContext?
            var selectedDuringReconcile: [Bool] = []
            weak var weakCoordinator: MobileSessionCoordinator?
            let coordinator = makeCoordinator(
                defaults: makeDefaults(),
                transports: [first] + later,
                onOpen: { runtime = $0 },
                onPreparePushLogout: { _ in pushLogouts += 1 },
                onReconcileInstancePush: { live, accountID in
                    reconciles.append((live, accountID))
                    guard let weakCoordinator, let runtime else { return }
                    selectedDuringReconcile.append(weakCoordinator.keepsSelectedRuntime(runtime))
                    do {
                        let response = try await weakCoordinator.pushManagementRequest(
                            PushManagementRequest(
                                method: "DELETE",
                                path: "/api/push/apns/registrations/instance-key",
                                headers: [:],
                                body: nil
                            )
                        )
                        XCTAssertEqual(response.statusCode, 200, row.name)
                    } catch {
                        XCTFail("The reconcile request was refused: \(error), \(row.name)")
                    }
                }
            )
            weakCoordinator = coordinator
            coordinator.activateAccountSurface()
            _ = try await coordinator.bootstrap()
            _ = try coordinator.selectInstance(id: selected.id)
            let opened = try XCTUnwrap(runtime)
            try await settlePush()
            reconciles.removeAll()
            selectedDuringReconcile.removeAll()
            coordinator.activateAccountSurface()

            let state = try await coordinator.refresh()
            try await settlePush()

            guard case .signedIn(_, let selectedID) = state else {
                return XCTFail("Expected the account to stay: \(row.name)")
            }
            XCTAssertEqual(selectedID, row.keepsRuntime ? selected.id : nil, row.name)
            XCTAssertEqual(coordinator.isSelectedRuntime(opened), row.keepsRuntime, row.name)
            XCTAssertEqual(coordinator.currentAccount?.id, "account-1", row.name)
            XCTAssertEqual(reconciles.map(\.0), [row.live], row.name)
            XCTAssertEqual(reconciles.map(\.1), ["account-1"], row.name)
            XCTAssertEqual(pushLogouts, 0, row.name)
            if row.keepsRuntime {
                XCTAssertEqual(selectedDuringReconcile, [true], row.name)
            }
        }
    }

    /// With no snapshot here (after a second factor, or a relaunch), the
    /// account's next signed-in answer still reconciles push against what
    /// it lists now, so an instance that left meanwhile loses its own
    /// registration.
    func testInstancesRemovedWhileUnseenAreReconciledOnceTheAccountIsKnown() async throws {
        let team = MobileInstance(
            id: "instance-2", name: "Team", host: "team-app.avibe.bot",
            url: URL(string: "https://team-app.avibe.bot")!,
            relationship: "owner", ownerEmail: nil, available: true
        )
        let requirement = MobileSecondFactorRequirement(
            email: "account-1@example.com", gate: .challenge, methods: [.totp]
        )
        for path in ["second factor", "relaunch"] {
            let defaults = makeDefaults()
            let first = FakeMobileAuthTransport()
            first.session = snapshot(accountID: "account-1", instances: [instance, team])
            // Whichever transport a push request borrows, avibe.bot owes the
            // factor and then lets the same account in with one instance.
            let owing = (0..<8).map { _ in
                let transport = FakeMobileAuthTransport()
                transport.secondFactor = requirement
                transport.verifySecondFactorHandler = { _ in
                    .signedIn(self.snapshot(accountID: "account-1", instances: [self.instance]))
                }
                return transport
            }
            var reconciles: [Set<String>] = []
            var pushLogouts = 0
            let coordinator = makeCoordinator(
                defaults: defaults,
                transports: [first] + owing,
                onPreparePushLogout: { _ in pushLogouts += 1 },
                onReconcileInstancePush: { live, _ in reconciles.append(live) }
            )
            coordinator.activateAccountSurface()
            _ = try await coordinator.bootstrap()
            _ = try coordinator.selectInstance(id: instance.id)
            try await settlePush()
            reconciles.removeAll()

            if path == "second factor" {
                coordinator.activateAccountSurface()
                let owed = try await coordinator.refresh()
                XCTAssertEqual(owed, .twoFactorRequired(requirement))
                _ = try await coordinator.verifySecondFactor(method: .totp, code: "123456")
            } else {
                let relaunch = (0..<8).map { _ in
                    let transport = FakeMobileAuthTransport()
                    transport.session = self.snapshot(accountID: "account-1", instances: [self.instance])
                    return transport
                }
                let relaunched = makeCoordinator(
                    defaults: defaults,
                    transports: relaunch,
                    onPreparePushLogout: { _ in pushLogouts += 1 },
                    onReconcileInstancePush: { live, _ in reconciles.append(live) }
                )
                relaunched.activateAccountSurface()
                _ = try await relaunched.bootstrap()
                // Its reconcile runs once the bootstrap has ended, while the
                // coordinator is alive (the App holds it for its lifetime).
                try await settlePush()
                withExtendedLifetime(relaunched) {}
            }
            try await settlePush()

            XCTAssertEqual(reconciles, [["https://alex-app.avibe.bot"]], path)
            XCTAssertEqual(pushLogouts, 0, path)
        }
    }

    /// The first launch of this build after one that never recorded
    /// `pushAccountID`: the saved selection names the account its push may
    /// be bound to, and that survives a sign-in clearing the selection.
    /// Owing the factor, then signing in as someone else with an email code,
    /// still cleans the previous account's push before publishing the new
    /// one; the same account again does not.
    func testTheFirstLaunchOfThisBuildRemembersThePushAccount() async throws {
        let requirement = MobileSecondFactorRequirement(
            email: "account-1@example.com", gate: .challenge, methods: [.totp]
        )
        for (name, next, expected) in [("other account", "account-2", 1), ("same account", "account-1", 0)] {
            let defaults = makeDefaults()
            let before = FakeMobileAuthTransport()
            before.session = snapshot(accountID: "account-1")
            let previous = makeCoordinator(defaults: defaults, transports: [before])
            previous.activateAccountSurface()
            _ = try await previous.bootstrap()
            _ = try previous.selectInstance(id: instance.id)
            // As the previous build left it: a selection, no record.
            defaults.removeObject(forKey: "avibe.mobile.pushAccount")

            let owing = FakeMobileAuthTransport()
            owing.secondFactor = requirement
            let signingIn = FakeMobileAuthTransport()
            signingIn.verifyOTPHandler = { _, _ in self.snapshot(accountID: next) }
            var pushLogouts = 0
            let updated = makeCoordinator(
                defaults: defaults,
                transports: [owing, signingIn] + (0..<3).map { _ in FakeMobileAuthTransport() },
                onPreparePushLogout: { _ in pushLogouts += 1 }
            )
            updated.activateAccountSurface()
            let answer7 = try await updated.bootstrap()
            XCTAssertEqual(answer7, .twoFactorRequired(requirement), name)
            _ = try await updated.requestOTP(email: "\(next)@example.com")
            let state = try await updated.verifyOTP(email: "\(next)@example.com", code: "123456")
            guard case .signedIn(let signedIn, _) = state else {
                return XCTFail("Expected a signed-in account: \(name)")
            }
            XCTAssertEqual(signedIn.account.id, next, name)
            XCTAssertEqual(pushLogouts, expected, name)
        }
    }

    /// A sign-out that borrows an account cleanup still in flight, then a new
    /// sign-in: when the old cleanup finally returns, it must not erase the
    /// new account's record. That account later owes its factor, and the
    /// next sign-in as someone else still gets the cleanup.
    func testALateCleanupKeepsTheNewerAccountsPushRecord() async throws {
        let requirement = MobileSecondFactorRequirement(
            email: "account-2@example.com", gate: .challenge, methods: [.totp]
        )
        var discovery: MobileSessionDiscovery? = .signedIn(snapshot(accountID: "account-1"))
        var otpAccount = "account-2"
        let transports = (0..<12).map { _ in
            let transport = FakeMobileAuthTransport()
            transport.fetchSessionHandler = { discovery }
            transport.verifyOTPHandler = { _, _ in self.snapshot(accountID: otpAccount) }
            return transport
        }
        let oldCleanup = expectation(description: "account-1 cleanup")
        let releaseOld = expectation(description: "release account-1 cleanup")
        var cleanups = 0
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: transports,
            onPreparePushLogout: { _ in
                cleanups += 1
                if cleanups == 1 {
                    oldCleanup.fulfill()
                    await self.fulfillment(of: [releaseOld], timeout: 30)
                }
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        coordinator.activateAccountSurface()

        // account-1's session ends: its cleanup starts and is held.
        discovery = nil
        let ended = Task { try await coordinator.refresh() }
        await fulfillment(of: [oldCleanup], timeout: 30)
        // Sign out (borrowing it), then sign in as account-2.
        let answer8 = try await coordinator.logout()
        XCTAssertEqual(answer8, .signedOut)
        discovery = .signedIn(snapshot(accountID: "account-2"))
        _ = try await coordinator.verifyOTP(email: "account-2@example.com", code: "123456")
        XCTAssertEqual(coordinator.currentAccount?.id, "account-2")
        releaseOld.fulfill()
        _ = await ended.result
        XCTAssertEqual(cleanups, 1)

        // account-2 owes its factor; someone else signs in with a code.
        coordinator.activateAccountSurface()
        discovery = .secondFactorRequired(requirement)
        let answer9 = try await coordinator.refresh()
        XCTAssertEqual(answer9, .twoFactorRequired(requirement))
        XCTAssertEqual(cleanups, 1)
        otpAccount = "account-3"
        _ = try await coordinator.requestOTP(email: "account-3@example.com")
        discovery = .signedIn(snapshot(accountID: "account-3"))
        _ = try await coordinator.verifyOTP(email: "account-3@example.com", code: "123456")
        XCTAssertEqual(coordinator.currentAccount?.id, "account-3")
        XCTAssertEqual(cleanups, 2)
    }

    /// Gives the push coordinator's queued main-actor work (resume,
    /// recovery, a token callback and its reconciliation, all against
    /// fakes) time to finish.
    private func settlePush() async throws {
        for _ in 0..<5 {
            for _ in 0..<50 {
                await Task.yield()
            }
            try await Task.sleep(nanoseconds: 50_000_000)
        }
    }

    /// What the App icon badge checks before a runtime page sets it: an
    /// ordinary push-management request keeps the runtime selected; once
    /// signing out has begun (push revocation first), it is not.
    func testARuntimeStaysSelectedThroughPushManagementButNotOnceSignOutBegins()
        async throws
    {
        let defaults = makeDefaults()
        let first = FakeMobileAuthTransport()
        first.session = snapshot(accountID: "account-1")
        let management = FakeMobileAuthTransport()
        var runtime: MobileRuntimeContext?
        var coordinator: MobileSessionCoordinator!
        var duringManagement: [Bool] = []
        var duringPushLogout: [Bool] = []
        management.pushManagementHandler = { _ in
            duringManagement.append(coordinator.isSelectedRuntime(runtime!))
            duringManagement.append(coordinator.isCurrentRuntime(runtime!))
            return PushManagementResponse(statusCode: 200, body: [:])
        }
        coordinator = makeCoordinator(
            defaults: defaults,
            transports: [
                first,
                management,
                FakeMobileAuthTransport(),
                FakeMobileAuthTransport(),
                FakeMobileAuthTransport(),
            ],
            onOpen: { runtime = $0 },
            onPreparePushLogout: { _ in
                duringPushLogout.append(coordinator.isSelectedRuntime(runtime!))
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        let opened = try XCTUnwrap(runtime)
        XCTAssertTrue(coordinator.isSelectedRuntime(opened))

        _ = try await coordinator.pushManagementRequest(
            PushManagementRequest(
                method: "POST",
                path: "/api/push/apns/installations",
                headers: [:],
                body: nil
            )
        )
        // Selected, though not idle, while the request runs.
        XCTAssertEqual(duringManagement, [true, false])
        XCTAssertTrue(coordinator.isSelectedRuntime(opened))

        _ = try await coordinator.logout()
        XCTAssertEqual(duringPushLogout, [false])
        XCTAssertFalse(coordinator.isSelectedRuntime(opened))
    }

    /// The account page over a runtime reads the session while a push
    /// request the App made on its own is still running, instead of failing
    /// as busy (shown as "can't reach avibe.bot"). Nothing that changes the
    /// account, the store or the selection runs meanwhile.
    func testTheAccountPageReadsTheSessionWhileAPushRequestRuns() async throws {
        let first = FakeMobileAuthTransport()
        first.session = snapshot(accountID: "account-1")
        let management = FakeMobileAuthTransport()
        var coordinator: MobileSessionCoordinator!
        var read: MobileSessionState?
        var refused: [String] = []
        management.pushManagementHandler = { _ in
            read = try await coordinator.bootstrap()
            do {
                _ = try await coordinator.refresh()
            } catch let error as MobileAccountError {
                refused.append("refresh: \(error.code)")
            }
            do {
                _ = try coordinator.selectInstance(id: self.instance.id)
            } catch let error as MobileAccountError {
                refused.append("select: \(error.code)")
            }
            return PushManagementResponse(statusCode: 200, body: [:])
        }
        coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [first, management, FakeMobileAuthTransport()]
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)

        _ = try await coordinator.pushManagementRequest(
            PushManagementRequest(
                method: "POST",
                path: "/api/push/apns/installations",
                headers: [:],
                body: nil
            )
        )

        guard case .signedIn(let session, let selected) = try XCTUnwrap(read) else {
            return XCTFail("The account page did not read the session: \(String(describing: read))")
        }
        XCTAssertEqual(session.account.id, "account-1")
        XCTAssertEqual(selected, instance.id)
        XCTAssertEqual(
            refused,
            ["refresh: \(MobileAccountError.busy.code)", "select: \(MobileAccountError.busy.code)"]
        )
    }

    /// Signed out, a revoke a sign-out left owed holds no account operation:
    /// an email code asked for meanwhile is not refused as busy. The
    /// sign-in's new store ends the request, whose revoke stays owed.
    func testASignedOutPushRequestDoesNotHoldUpASignIn() async throws {
        let hold = HeldCall()
        var pushCalls = 0
        let transports = (0..<4).map { _ in
            let transport = FakeMobileAuthTransport()
            transport.pushManagementHandler = { _ in
                pushCalls += 1
                await hold.wait()
                return PushManagementResponse(statusCode: 200, body: [:])
            }
            return transport
        }
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: transports
        )
        coordinator.activateAccountSurface()
        XCTAssertNil(coordinator.currentAccount)

        let request = Task { @MainActor in
            try await coordinator.pushManagementRequest(
                PushManagementRequest(
                    method: "POST",
                    path: "/api/push/apns/installations/current/revoke",
                    headers: [:],
                    body: nil
                )
            )
        }
        try await hold.waitUntilHeld()
        XCTAssertFalse(coordinator.isHeldBySelectionKeepingOperation)

        let cooldown = try await coordinator.requestOTP(email: "alex@example.com")
        XCTAssertEqual(cooldown, 60)

        hold.release()
        do {
            _ = try await request.value
            XCTFail("The request outlived the sign-in's new store.")
        } catch {}
        XCTAssertEqual(pushCalls, 1)
    }

    /// The list's open (the current block after an open timed out, or any
    /// row) made while a push request the App made on its own is running
    /// waits for that request and then opens, instead of failing as busy.
    func testTheListsOpenWaitsForAPushRequestAndOpensOnceItEnds() async throws {
        let first = FakeMobileAuthTransport()
        first.session = snapshot(accountID: "account-1")
        let management = FakeMobileAuthTransport()
        let hold = HeldCall()
        management.pushManagementHandler = { _ in
            await hold.wait()
            return PushManagementResponse(statusCode: 200, body: [:])
        }
        var opened: [MobileRuntimeContext] = []
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [first, management, FakeMobileAuthTransport()],
            onOpen: { opened.append($0) }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        XCTAssertEqual(opened.count, 1)

        let request = Task { @MainActor in
            _ = try await coordinator.pushManagementRequest(
                PushManagementRequest(
                    method: "PATCH",
                    path: "/api/push/apns/installations/current",
                    headers: [:],
                    body: nil
                )
            )
        }
        try await hold.waitUntilHeld()
        let reopen = Task { @MainActor in
            try await coordinator.selectInstanceAfterSelectionKeepingOperation(
                id: self.instance.id
            )
        }
        for _ in 0..<50 {
            await Task.yield()
        }
        try await Task.sleep(nanoseconds: 100_000_000)
        XCTAssertEqual(opened.count, 1, "It opened while the request still ran.")

        hold.release()
        let reopened = try await reopen.value
        try await request.value
        XCTAssertEqual(reopened.id, instance.id)
        XCTAssertEqual(opened.count, 2)
        XCTAssertEqual(opened.last?.instance.id, instance.id)
    }

    /// Recovery can run push requests back to back, the next one starting
    /// before the waiting open resumes: the open keeps waiting, within its
    /// one bound, and opens once the last of them ends.
    func testTheListsOpenWaitsThroughPushRequestsRunBackToBack() async throws {
        let first = FakeMobileAuthTransport()
        first.session = snapshot(accountID: "account-1")
        let holds = [HeldCall(), HeldCall()]
        let managements = holds.map { hold in
            let management = FakeMobileAuthTransport()
            management.pushManagementHandler = { _ in
                await hold.wait()
                return PushManagementResponse(statusCode: 200, body: [:])
            }
            return management
        }
        var opened = 0
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [first] + managements + [FakeMobileAuthTransport()],
            onOpen: { _ in opened += 1 }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        let patch = PushManagementRequest(
            method: "PATCH",
            path: "/api/push/apns/installations/current",
            headers: [:],
            body: nil
        )
        let requests = Task { @MainActor in
            _ = try await coordinator.pushManagementRequest(patch)
            _ = try await coordinator.pushManagementRequest(patch)
        }
        try await holds[0].waitUntilHeld()
        let reopen = Task { @MainActor in
            try await coordinator.selectInstanceAfterSelectionKeepingOperation(
                id: self.instance.id
            )
        }
        for _ in 0..<50 {
            await Task.yield()
        }

        holds[0].release()
        try await holds[1].waitUntilHeld()
        for _ in 0..<50 {
            await Task.yield()
        }
        try await Task.sleep(nanoseconds: 100_000_000)
        XCTAssertEqual(opened, 1, "It opened, or gave up, during the second request.")

        holds[1].release()
        let reopened = try await reopen.value
        try await requests.value
        XCTAssertEqual(reopened.id, instance.id)
        XCTAssertEqual(opened, 2)
    }

    /// An open that waited is dropped when the page that asked for it closed
    /// meanwhile (the sheet swiped away over a live runtime): it must not
    /// replace the runtime the user went back to.
    func testTheListsOpenIsDroppedWhenItsPageClosesDuringTheWait() async throws {
        let first = FakeMobileAuthTransport()
        first.session = snapshot(accountID: "account-1")
        let management = FakeMobileAuthTransport()
        let hold = HeldCall()
        management.pushManagementHandler = { _ in
            await hold.wait()
            return PushManagementResponse(statusCode: 200, body: [:])
        }
        var opened = 0
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [first, management, FakeMobileAuthTransport()],
            onOpen: { _ in opened += 1 }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        // The sheet over the runtime; the push request uses its transport.
        coordinator.activateAccountSurface()
        let request = Task { @MainActor in
            _ = try await coordinator.pushManagementRequest(
                PushManagementRequest(
                    method: "PATCH",
                    path: "/api/push/apns/installations/current",
                    headers: [:],
                    body: nil
                )
            )
        }
        try await hold.waitUntilHeld()
        let reopen = Task { @MainActor in
            try await coordinator.selectInstanceAfterSelectionKeepingOperation(
                id: self.instance.id
            )
        }
        for _ in 0..<50 {
            await Task.yield()
        }
        coordinator.leaveAccountSurface()

        hold.release()
        do {
            _ = try await reopen.value
            XCTFail("The open went ahead after its page closed.")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .busy)
        }
        try await request.value
        XCTAssertEqual(opened, 1)
    }

    /// Only an operation that keeps the selection is waited for: any other
    /// one (here the first session read, before a list exists) still
    /// answers busy at once.
    func testTheListsOpenAnswersBusyAtOnceForAnOperationThatDoesNotKeepTheSelection()
        async throws
    {
        let first = FakeMobileAuthTransport()
        let session = snapshot(accountID: "account-1")
        let hold = HeldCall()
        first.fetchSessionHandler = {
            await hold.wait()
            return .signedIn(session)
        }
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [first, FakeMobileAuthTransport()]
        )
        coordinator.activateAccountSurface()
        let bootstrap = Task { @MainActor in
            _ = try await coordinator.bootstrap()
        }
        try await hold.waitUntilHeld()

        let clock = ContinuousClock()
        let started = clock.now
        do {
            _ = try await coordinator.selectInstanceAfterSelectionKeepingOperation(
                id: instance.id
            )
            XCTFail("The open did not answer busy.")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .busy)
        }
        XCTAssertLessThan(started.duration(to: clock.now), .seconds(2))

        hold.release()
        try await bootstrap.value
    }

    /// The wait is bounded: a push request that does not finish in time
    /// leaves the open answering busy, not hanging.
    func testTheListsOpenAnswersBusyWhenThePushRequestOutlastsTheWait()
        async throws
    {
        let first = FakeMobileAuthTransport()
        first.session = snapshot(accountID: "account-1")
        let management = FakeMobileAuthTransport()
        let hold = HeldCall()
        management.pushManagementHandler = { _ in
            await hold.wait()
            return PushManagementResponse(statusCode: 200, body: [:])
        }
        var opened = 0
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [first, management, FakeMobileAuthTransport()],
            onOpen: { _ in opened += 1 }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        let request = Task { @MainActor in
            _ = try await coordinator.pushManagementRequest(
                PushManagementRequest(
                    method: "PATCH",
                    path: "/api/push/apns/installations/current",
                    headers: [:],
                    body: nil
                )
            )
        }
        try await hold.waitUntilHeld()

        let clock = ContinuousClock()
        let started = clock.now
        do {
            _ = try await coordinator.selectInstanceAfterSelectionKeepingOperation(
                id: instance.id,
                waitingAtMost: .milliseconds(300)
            )
            XCTFail("The open did not answer busy.")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .busy)
        }
        let waited = started.duration(to: clock.now)
        XCTAssertGreaterThanOrEqual(waited, .milliseconds(300))
        XCTAssertLessThan(waited, .seconds(5))
        XCTAssertEqual(opened, 1)

        hold.release()
        try await request.value
        XCTAssertEqual(opened, 1)
    }

    /// The instance list: the current instance first, then the ones opened on
    /// this device, most recent first, then the rest in avibe.bot's order.
    /// Each account keeps its own.
    func testInstancesListTheCurrentThenTheRecentlyOpenedThenAvibeBotsOrder() async throws {
        let instances = ["a", "b", "c", "d"].map { id in
            MobileInstance(
                id: id,
                name: "Instance \(id)",
                host: "\(id).avibe.bot",
                url: URL(string: "https://\(id).avibe.bot")!,
                relationship: "owner",
                ownerEmail: nil,
                available: true
            )
        }
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1", instances: instances)
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [transport, FakeMobileAuthTransport(), FakeMobileAuthTransport()]
        )
        let order = { (state: MobileSessionState) -> [String] in
            guard case .signedIn(let session, _) = state else { return [] }
            return session.instances.map(\.id)
        }
        coordinator.activateAccountSurface()
        let read1 = order(try await coordinator.bootstrap())

        XCTAssertEqual(read1, ["a", "b", "c", "d"])

        _ = try coordinator.selectInstance(id: "c")
        let read2 = order(try await coordinator.bootstrap())

        XCTAssertEqual(read2, ["c", "a", "b", "d"])
        try await Task.sleep(for: .milliseconds(20))
        _ = try coordinator.selectInstance(id: "b")
        let read3 = order(try await coordinator.bootstrap())

        XCTAssertEqual(read3, ["b", "c", "a", "d"])

        // A relaunch keeps it, recorded under this account only.
        let relaunched = makeCoordinator(defaults: defaults, transports: [transport])
        relaunched.activateAccountSurface()
        let read4 = order(try await relaunched.bootstrap())

        XCTAssertEqual(read4, ["b", "c", "a", "d"])
        XCTAssertEqual(
            defaults.dictionary(forKey: "avibe.mobile.instanceUse")?.keys.sorted(),
            ["account-1"]
        )
    }

    /// A swipe in from the left edge presses the page's own Back, where one is
    /// shown, and does nothing where none is.
    func testAnEdgeSwipePressesTheShownBackAndNothingWithoutOne() async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [transport, FakeMobileAuthTransport()]
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)

        var returned = 0
        let account = MobileOnboardingViewController(
            coordinator: coordinator,
            startScreen: .runtimeAccount,
            returnToRuntime: {
                returned += 1
                return true
            }
        )
        let (accountWindow, accountWebView) = try present(
            account,
            size: CGSize(width: 390, height: 700)
        )
        defer { accountWindow.isHidden = true }
        XCTAssertTrue(
            account.view.gestureRecognizers?.contains {
                ($0 as? UIScreenEdgePanGestureRecognizer)?.edges == .left
            } == true
        )
        let backShown = try await waitForJavaScriptValue(in: accountWebView) {
            "document.querySelector('[data-mobile-back]') !== null"
        }
        XCTAssertTrue(backShown)
        let pressed = await account.pressPageBack()
        XCTAssertTrue(pressed)
        for _ in 0..<50 where returned == 0 {
            try await Task.sleep(for: .milliseconds(100))
        }
        XCTAssertEqual(returned, 1)

        // The instance list with nothing behind it has no Back.
        let list = MobileOnboardingViewController(
            coordinator: coordinator,
            startScreen: .instances
        )
        let (listWindow, listWebView) = try present(
            list,
            size: CGSize(width: 390, height: 700)
        )
        defer { listWindow.isHidden = true }
        let listShown = try await waitForJavaScriptValue(in: listWebView) {
            "document.querySelector('main button') !== null"
        }
        XCTAssertTrue(listShown)
        let pressedOnList = await list.pressPageBack()
        XCTAssertFalse(pressedOnList)
    }

    func testOtherAccountBootstrapUsesTheSamePushLogoutPreparation()
        async throws
    {
        let defaults = makeDefaults()
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        let first = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport]
        )
        first.activateAccountSurface()
        _ = try await first.bootstrap()
        _ = try first.selectInstance(id: instance.id)

        let otherTransport = FakeMobileAuthTransport()
        otherTransport.session = snapshot(accountID: "account-2")
        var pushLogoutCalls = 0
        let other = makeCoordinator(
            defaults: defaults,
            transports: [otherTransport, FakeMobileAuthTransport()],
            onPreparePushLogout: { _ in
                pushLogoutCalls += 1
            }
        )
        other.activateAccountSurface()

        let state = try await other.bootstrap()
        XCTAssertEqual(state, .signedOut)
        XCTAssertEqual(pushLogoutCalls, 1)
    }

    func testRefreshFromAccountToAnotherAccountLogsOutPushWithoutSelection()
        async throws
    {
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        var pushLogoutCalls = 0
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [transport, FakeMobileAuthTransport()],
            onPreparePushLogout: { _ in
                pushLogoutCalls += 1
            }
        )
        coordinator.activateAccountSurface()
        guard case .signedIn(_, nil) = try await coordinator.bootstrap() else {
            return XCTFail("Expected an account without a persisted selection")
        }

        transport.session = snapshot(accountID: "account-2")
        let state = try await coordinator.refresh()

        XCTAssertEqual(state, .signedOut)
        XCTAssertEqual(pushLogoutCalls, 1)
    }

    func testRefreshSignedOutAnswerLogsOutPushBeforeStoreReplacement()
        async throws
    {
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        var pushLogoutCalls = 0
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [transport, FakeMobileAuthTransport()],
            onPreparePushLogout: { _ in
                pushLogoutCalls += 1
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()

        transport.session = nil
        let state = try await coordinator.refresh()
        XCTAssertEqual(state, .signedOut)
        XCTAssertEqual(pushLogoutCalls, 1)
    }

    func testRefreshWithoutAnAccountPageReleasesItsTemporaryTransport() async throws {
        let transport = FakeMobileAuthTransport()
        let fresh = snapshot(accountID: "account-1")
        transport.session = fresh
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [transport]
        )

        let state = try await coordinator.refresh()

        XCTAssertEqual(state, .signedIn(snapshot: fresh, selectedInstanceID: nil))
        XCTAssertTrue(transport.invalidated)
        XCTAssertFalse(coordinator.isAccountSurfaceActive)
    }

    func testRefreshSecondFactorRevokesTheLiveSelectionWithoutRotatingTheStore()
        async throws
    {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let storeIdentifier = store.identifier
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        let refreshTransport = FakeMobileAuthTransport()
        let requirement = MobileSecondFactorRequirement(
            email: "account-1@example.com",
            gate: .challenge,
            methods: [.totp]
        )
        refreshTransport.secondFactor = requirement
        var runtime: MobileRuntimeContext?
        var transitions = 0
        var healthEvents: [String] = []
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [firstTransport, refreshTransport],
            onOpen: { runtime = $0 },
            onPrepareAccountTransition: {
                transitions += 1
                return []
            },
            onHealthAccountEvent: { event in
                switch event {
                case .signedOut: healthEvents.append("signedOut")
                case .authorizationUnavailable: healthEvents.append("paused")
                case .authenticated: healthEvents.append("authenticated")
                }
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        let selected = try XCTUnwrap(runtime)
        coordinator.activateAccountSurface()

        let owed = try await coordinator.refresh()
        XCTAssertEqual(owed, .twoFactorRequired(requirement))
        XCTAssertFalse(coordinator.isSelectedRuntime(selected))
        XCTAssertEqual(transitions, 1)
        XCTAssertEqual(store.identifier, storeIdentifier)
        XCTAssertTrue(healthEvents.contains("paused"))
        XCTAssertFalse(healthEvents.contains("signedOut"))
        XCTAssertNil(coordinator.healthAccountID)

        refreshTransport.secondFactor = nil
        refreshTransport.session = snapshot(accountID: "account-1")
        let proved = try await coordinator.refresh()
        XCTAssertEqual(
            proved,
            .signedIn(snapshot: snapshot(accountID: "account-1"), selectedInstanceID: nil)
        )
        XCTAssertEqual(store.identifier, storeIdentifier)
        XCTAssertEqual(coordinator.healthAccountID, "account-1")
        XCTAssertEqual(healthEvents.last, "authenticated")
    }

    func testRefreshNetworkFailureKeepsSelectedRuntimeAndSnapshot() async throws {
        let defaults = makeDefaults()
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        let refreshTransport = FakeMobileAuthTransport()
        refreshTransport.fetchSessionError = MobileAccountError.network
        var runtime: MobileRuntimeContext?
        var transitions = 0
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport, refreshTransport],
            onOpen: { runtime = $0 },
            onPrepareAccountTransition: {
                transitions += 1
                return []
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        let selected = try XCTUnwrap(runtime)
        coordinator.activateAccountSurface()

        do {
            _ = try await coordinator.refresh()
            XCTFail("A refresh transport failure should be reported")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error.code, MobileAccountError.network.code)
        }
        XCTAssertTrue(coordinator.isCurrentRuntime(selected))
        XCTAssertEqual(coordinator.currentAccount?.id, "account-1")
        XCTAssertEqual(transitions, 0)
    }

    func testRefreshSameAccountKeepsSelectedRuntimeAndAppliesCatalogChanges()
        async throws
    {
        let defaults = makeDefaults()
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        let refreshedInstance = MobileInstance(
            id: instance.id,
            name: "Renamed Avibe",
            host: instance.host,
            url: instance.url,
            relationship: instance.relationship,
            ownerEmail: instance.ownerEmail,
            available: true
        )
        let refreshTransport = FakeMobileAuthTransport()
        refreshTransport.session = snapshot(
            accountID: "account-1",
            instances: [refreshedInstance]
        )
        var runtime: MobileRuntimeContext?
        var transitions = 0
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport, refreshTransport],
            onOpen: { runtime = $0 },
            onPrepareAccountTransition: {
                transitions += 1
                return []
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        let selected = try XCTUnwrap(runtime)
        coordinator.activateAccountSurface()

        guard case .signedIn = try await coordinator.refresh() else {
            return XCTFail("Expected a signed-in refresh")
        }
        XCTAssertTrue(coordinator.isCurrentRuntime(selected))
        XCTAssertEqual(coordinator.currentInstances.first?.name, "Renamed Avibe")
        XCTAssertEqual(transitions, 0)
    }

    func testSurfaceRefreshInterleavingsUseOneTransportOwner() async throws {
        enum ResultKind: Equatable {
            case sameAccount
            case networkFailure
        }
        struct Row {
            let name: String
            let result: ResultKind
            let openBeforeRefresh: Bool
            let reopenBeforeCompletion: Bool
            let expectsRuntime: Bool
            let expectsSurface: Bool
        }
        let rows = [
            Row(
                name: "dismiss during same-account refresh",
                result: .sameAccount,
                openBeforeRefresh: true,
                reopenBeforeCompletion: false,
                expectsRuntime: true,
                expectsSurface: false
            ),
            Row(
                name: "dismiss then reopen before same-account refresh completes",
                result: .sameAccount,
                openBeforeRefresh: true,
                reopenBeforeCompletion: true,
                expectsRuntime: true,
                expectsSurface: true
            ),
            Row(
                name: "dismiss during failed refresh",
                result: .networkFailure,
                openBeforeRefresh: true,
                reopenBeforeCompletion: false,
                expectsRuntime: true,
                expectsSurface: false
            ),
            Row(
                name: "native runtime refresh without an account page",
                result: .sameAccount,
                openBeforeRefresh: false,
                reopenBeforeCompletion: false,
                expectsRuntime: true,
                expectsSurface: false
            ),
            Row(
                name: "native runtime refresh fails without an account page",
                result: .networkFailure,
                openBeforeRefresh: false,
                reopenBeforeCompletion: false,
                expectsRuntime: true,
                expectsSurface: false
            ),
        ]

        for row in rows {
            let defaults = makeDefaults()
            let firstTransport = FakeMobileAuthTransport()
            firstTransport.session = snapshot(accountID: "account-1")
            let refreshTransport = FakeMobileAuthTransport()
            let refreshStarted = expectation(description: "refresh started: \(row.name)")
            let allowRefresh = expectation(description: "refresh may finish: \(row.name)")
            refreshTransport.fetchSessionHandler = {
                refreshStarted.fulfill()
                await self.fulfillment(of: [allowRefresh], timeout: 30)
                switch row.result {
                case .sameAccount:
                    return .signedIn(self.snapshot(accountID: "account-1"))
                case .networkFailure:
                    throw MobileAccountError.network
                }
            }
            var runtime: MobileRuntimeContext?
            let coordinator = makeCoordinator(
                defaults: defaults,
                transports: [firstTransport, refreshTransport],
                onOpen: { runtime = $0 }
            )
            coordinator.activateAccountSurface()
            _ = try await coordinator.bootstrap()
            _ = try coordinator.selectInstance(id: instance.id)
            let selected = try XCTUnwrap(runtime, row.name)
            if row.openBeforeRefresh {
                coordinator.activateAccountSurface()
            }

            let refresh = Task { try await coordinator.refresh() }
            await fulfillment(of: [refreshStarted], timeout: 30)
            if row.openBeforeRefresh {
                coordinator.leaveAccountSurface()
            }
            if row.reopenBeforeCompletion {
                coordinator.activateAccountSurface()
            }
            allowRefresh.fulfill()
            do {
                let state = try await refresh.value
                XCTAssertEqual(row.result, .sameAccount, row.name)
                XCTAssertEqual(
                    state,
                    .signedIn(snapshot: snapshot(accountID: "account-1"), selectedInstanceID: instance.id),
                    row.name
                )
            } catch let error as MobileAccountError {
                XCTAssertEqual(row.result, .networkFailure, row.name)
                XCTAssertEqual(error, .network, row.name)
            }
            XCTAssertEqual(refreshTransport.invalidated, !row.expectsSurface, row.name)

            XCTAssertEqual(
                coordinator.isCurrentRuntime(selected),
                row.expectsRuntime,
                row.name
            )
            XCTAssertEqual(
                coordinator.isAccountSurfaceActive,
                row.expectsSurface,
                row.name
            )
            if row.reopenBeforeCompletion {
                coordinator.leaveAccountSurface()
            }
        }
    }

    /// A reset may supersede refresh AFTER discovery while native push cleanup
    /// is suspended. Existing fetch-held tests cover only the earlier await.
    func testRefreshPushCleanupCannotOverwriteLogoutOrANewerAccount() async throws {
        let requirement = MobileSecondFactorRequirement(
            email: "account-1@example.com", gate: .challenge, methods: [.totp]
        )
        _ = requirement
        // Only the definite answers run a push cleanup inside the refresh:
        // an owed second factor keeps push, and a removed instance is
        // reconciled after the operation, so neither has a window here.
        let discoveries: [(String, MobileSessionDiscovery?)] = [
            ("signed out", nil),
            ("other account", .signedIn(snapshot(accountID: "account-2"))),
        ]
        for (kind, discovery) in discoveries {
            for order in ["during logout", "after logout", "after account B login"] {
                let name = "\(kind), \(order)"
                let first = FakeMobileAuthTransport()
                first.session = snapshot(accountID: "account-1")
                let refreshTransport = FakeMobileAuthTransport()
                refreshTransport.fetchSessionHandler = { discovery }
                let replacement = FakeMobileAuthTransport()
                let accountB = snapshot(accountID: "account-3")
                replacement.session = accountB
                let cleanupStarted = expectation(description: "push cleanup: \(name)")
                let allowCleanup = expectation(description: "release push cleanup: \(name)")
                let logoutStarted = expectation(description: "logout: \(name)")
                let allowLogout = expectation(description: "release logout: \(name)")
                refreshTransport.logoutHandler = {
                    logoutStarted.fulfill()
                    await self.fulfillment(of: [allowLogout], timeout: 30)
                }
                var opened: MobileRuntimeContext?
                var created = 0
                let coordinator = makeCoordinator(
                    defaults: makeDefaults(),
                    transports: [first, refreshTransport, replacement]
                        + (0..<4).map { _ in FakeMobileAuthTransport() },
                    onCreateTransport: { created += 1 },
                    onOpen: { opened = $0 },
                    onPreparePushLogout: { _ in
                        cleanupStarted.fulfill()
                        await self.fulfillment(of: [allowCleanup], timeout: 30)
                    }
                )
                coordinator.activateAccountSurface()
                _ = try await coordinator.bootstrap()
                _ = try coordinator.selectInstance(id: instance.id)
                coordinator.activateAccountSurface()
                let refresh = Task { try await coordinator.refresh() }
                await fulfillment(of: [cleanupStarted], timeout: 30)
                let logout = Task { try await coordinator.logout() }
                await fulfillment(of: [logoutStarted], timeout: 30)

                let result: Result<MobileSessionState, Error>
                if order == "during logout" {
                    allowCleanup.fulfill()
                    result = await refresh.result
                    allowLogout.fulfill()
                    _ = try await logout.value
                } else {
                    allowLogout.fulfill()
                    _ = try await logout.value
                    if order == "after account B login" {
                        _ = try await coordinator.verifyOTP(
                            email: "account-3@example.com", code: "123456"
                        )
                        _ = try coordinator.selectInstance(id: instance.id)
                    }
                    allowCleanup.fulfill()
                    result = await refresh.result
                }
                switch result {
                case .success:
                    XCTFail("Superseded refresh must be stale: \(name)")
                case .failure(let error):
                    XCTAssertEqual((error as? MobileAccountError)?.code, "stale_session", name)
                }
                let state = try await coordinator.bootstrap()
                if order == "after account B login" {
                    XCTAssertEqual(coordinator.currentAccount, accountB.account, name)
                    XCTAssertEqual(state, .signedIn(snapshot: accountB, selectedInstanceID: instance.id), name)
                    XCTAssertTrue(coordinator.isCurrentRuntime(try XCTUnwrap(opened)), name)
                } else {
                    XCTAssertNil(coordinator.currentAccount, name)
                    XCTAssertEqual(state, .signedOut, name)
                    XCTAssertFalse(replacement.invalidated, name)
                }
                XCTAssertEqual(created, 3, name)
            }
        }
    }

    /// Reopening during push cleanup is later than the existing fetch-held
    /// cases, but earlier than their post-transition/store-rotation bootstrap.
    func testReplacementBootstrapReadsTheAuthoritativeResultDuringPushCleanup() async throws {
        let requirement = MobileSecondFactorRequirement(
            email: "account-1@example.com", gate: .challenge, methods: [.totp]
        )
        let reduced = snapshot(accountID: "account-1", instances: [])
        let rows: [(String, MobileSessionDiscovery?, MobileSessionState)] = [
            ("signed out", nil, .signedOut),
            ("other account", .signedIn(snapshot(accountID: "account-2")), .signedOut),
        ]
        // An owed second factor keeps push and a removed instance is
        // reconciled after the operation: neither has a cleanup window.
        _ = (requirement, reduced)
        for (name, discovery, expected) in rows {
            let first = FakeMobileAuthTransport()
            first.session = snapshot(accountID: "account-1")
            let refreshTransport = FakeMobileAuthTransport()
            let fetchStarted = expectation(description: "fetch: \(name)")
            let allowFetch = expectation(description: "release fetch: \(name)")
            let cleanupStarted = expectation(description: "cleanup: \(name)")
            let allowCleanup = expectation(description: "release cleanup: \(name)")
            refreshTransport.fetchSessionHandler = {
                fetchStarted.fulfill()
                await self.fulfillment(of: [allowFetch], timeout: 30)
                return discovery
            }
            let coordinator = makeCoordinator(
                defaults: makeDefaults(),
                transports: [first, refreshTransport, FakeMobileAuthTransport()],
                onPreparePushLogout: { _ in
                    cleanupStarted.fulfill()
                    await self.fulfillment(of: [allowCleanup], timeout: 30)
                }
            )
            coordinator.activateAccountSurface()
            _ = try await coordinator.bootstrap()
            _ = try coordinator.selectInstance(id: instance.id)
            coordinator.activateAccountSurface()
            let refresh = Task { try await coordinator.refresh() }
            await fulfillment(of: [fetchStarted], timeout: 30)
            coordinator.leaveAccountSurface()
            allowFetch.fulfill()
            await fulfillment(of: [cleanupStarted], timeout: 30)
            coordinator.activateAccountSurface()
            let replacement: Result<MobileSessionState, Error>
            do {
                replacement = .success(try await coordinator.bootstrap())
            } catch {
                replacement = .failure(error)
            }
            allowCleanup.fulfill()
            let final = try await refresh.value
            XCTAssertEqual(try replacement.get(), expected, name)
            XCTAssertEqual(final, expected, name)
            XCTAssertTrue(coordinator.isAccountSurfaceActive, name)
            if expected != .signedOut {
                XCTAssertFalse(refreshTransport.invalidated, name)
            }
        }
    }

    func testPushCleanupForBootstrapSecondFactorAndLogoutRejectsSupersededResults() async throws {
        let requirement = MobileSecondFactorRequirement(
            email: "account-1@example.com", gate: .challenge, methods: [.totp]
        )
        for operation in ["bootstrap", "second factor", "logout"] {
            let original = FakeMobileAuthTransport()
            if operation == "second factor" {
                original.secondFactor = requirement
                original.verifySecondFactorHandler = { _ in throw MobileAccountError.signedOut }
            } else if operation == "logout" {
                original.session = snapshot(accountID: "account-1")
            }
            let replacement = FakeMobileAuthTransport()
            replacement.session = snapshot(accountID: "account-2")
            let started = expectation(description: "cleanup \(operation)")
            let release = expectation(description: "release cleanup \(operation)")
            var created = 0
            let coordinator = makeCoordinator(
                defaults: makeDefaults(),
                transports: [original, replacement, FakeMobileAuthTransport()],
                onCreateTransport: { created += 1 },
                onPreparePushLogout: { _ in
                    started.fulfill()
                    await self.fulfillment(of: [release], timeout: 30)
                }
            )
            coordinator.activateAccountSurface()
            if operation != "bootstrap" { _ = try await coordinator.bootstrap() }
            let pending = Task {
                switch operation {
                case "bootstrap": return try await coordinator.bootstrap()
                case "second factor": return try await coordinator.verifySecondFactor(method: .totp, code: "123456")
                default: return try await coordinator.logout()
                }
            }
            await fulfillment(of: [started], timeout: 30)
            if operation == "logout" {
                // Reset now reserves authority before cleanup. A duplicate
                // must refuse without invalidating or stranding that owner.
                do {
                    _ = try await coordinator.logout()
                    XCTFail("Duplicate logout must be busy")
                } catch {
                    XCTAssertEqual(error as? MobileAccountError, .busy)
                }
                release.fulfill()
                let signedOut = try await pending.value
                XCTAssertEqual(signedOut, .signedOut)
                _ = try await coordinator.verifyOTP(email: "account-2@example.com", code: "123456")
                XCTAssertEqual(coordinator.currentAccount?.id, "account-2")
                XCTAssertEqual(created, 2)
                continue
            }
            let signedOut = try await coordinator.logout()
            XCTAssertEqual(signedOut, .signedOut, operation)
            _ = try await coordinator.verifyOTP(email: "account-2@example.com", code: "123456")
            release.fulfill()
            switch await pending.result {
            case .success: XCTFail("Superseded \(operation) must be stale")
            case .failure(let error):
                XCTAssertEqual((error as? MobileAccountError)?.code, "stale_session", operation)
            }
            XCTAssertEqual(coordinator.currentAccount?.id, "account-2", operation)
            XCTAssertFalse(replacement.invalidated, operation)
            XCTAssertEqual(created, 2, operation)
        }
    }

    /// A rotation's sweep now runs behind it. One still listing when a newer
    /// transition records a view that holds a store removes nothing; the
    /// newer account stays current and opens. (Before, the old operation
    /// waited inside that listing and ended stale; it no longer waits there.)
    func testABackgroundSweepRemovesNothingOnceANewerTransitionRecordsARetainedView() async throws {
        for operation in ["bootstrap", "password", "OTP request"] {
            let defaults = makeDefaults()
            let registry = FakeNamedDataStoreRegistry()
            let store = AccountWebsiteDataStore(defaults: defaults, operations: registry.operations)
            let rotating = expectation(description: "old rotation \(operation)")
            let releaseRotation = expectation(description: "release old rotation \(operation)")
            var lists = 0
            registry.listIdentifiersHandler = {
                lists += 1
                if lists == 1 {
                    rotating.fulfill()
                    await self.fulfillment(of: [releaseRotation], timeout: 30)
                }
            }
            let original = FakeMobileAuthTransport()
            original.signInWithPasswordHandler = { _, _ in throw MobileAccountError.signedOut }
            let resetting = FakeMobileAuthTransport()
            let replacement = FakeMobileAuthTransport()
            let accountB = snapshot(accountID: "account-2")
            replacement.session = accountB
            let configuration = WKWebViewConfiguration()
            configuration.websiteDataStore = .nonPersistent()
            let retainedView = WKWebView(frame: .zero, configuration: configuration)
            let lateBarrier = WebsiteDataStoreReleaseBarrier(webViews: [retainedView])
            var transitions = 0
            let transports = [original, resetting, replacement]
                + (0..<3).map { _ in FakeMobileAuthTransport() }
            var opened: MobileRuntimeContext?
            let coordinator = makeCoordinator(
                defaults: defaults, websiteDataStore: store, transports: transports,
                onOpen: { opened = $0 },
                onPrepareAccountTransition: {
                    transitions += 1
                    // The NEW reset records a retained view after the old
                    // rotation has already entered its asynchronous listing.
                    return transitions == 2 ? [lateBarrier] : []
                }
            )
            coordinator.activateAccountSurface()
            let pending = Task {
                switch operation {
                case "bootstrap": _ = try await coordinator.bootstrap()
                case "password":
                    _ = try await coordinator.signInWithPassword(email: "old@example.com", password: "fixture")
                default: _ = try await coordinator.requestOTP(email: "old@example.com")
                }
            }
            await fulfillment(of: [rotating], timeout: 30)
            // The old operation does not wait for its sweep.
            _ = await pending.result
            _ = try await coordinator.logout()
            _ = try await coordinator.verifyOTP(email: "account-2@example.com", code: "123456")
            _ = try coordinator.selectInstance(id: instance.id)
            let runtime = try XCTUnwrap(opened)
            releaseRotation.fulfill()
            // Every sweep started so far has ended once one queued after
            // them (that removes nothing itself) has.
            await store.startSweep(canSweep: { false }).value
            let state = try await coordinator.bootstrap()
            XCTAssertEqual(state, .signedIn(snapshot: accountB, selectedInstanceID: instance.id), operation)
            XCTAssertTrue(coordinator.isCurrentRuntime(runtime), operation)
            XCTAssertFalse(coordinator.isAccountSurfaceActive, operation)
            XCTAssertTrue(registry.removalAttempts.isEmpty, operation)
            withExtendedLifetime(retainedView) {}
        }
    }

    func testLogoutReservesAuthorityBeforeAnOlderRefreshReturns() async throws {
        let requirement = MobileSecondFactorRequirement(
            email: "account-1@example.com", gate: .challenge, methods: [.totp]
        )
        let rows: [(String, MobileSessionDiscovery?)] = [
            ("second factor", .secondFactorRequired(requirement)),
            ("removed origin", .signedIn(snapshot(accountID: "account-1", instances: []))),
            ("signed out", nil),
            ("other account", .signedIn(snapshot(accountID: "account-2"))),
        ]
        for (kind, discovery) in rows {
            for refreshFirst in [false, true] {
                let name = "\(kind), refresh completes first: \(refreshFirst)"
                let defaults = makeDefaults()
                let store = makeAccountStore(defaults: defaults)
                let oldIdentifier = store.identifier
                let first = FakeMobileAuthTransport()
                first.session = snapshot(accountID: "account-1")
                let fetch = FakeMobileAuthTransport()
                let fetched = expectation(description: "fetch \(name)")
                let releaseFetch = expectation(description: "release fetch \(name)")
                fetch.fetchSessionHandler = {
                    fetched.fulfill()
                    await self.fulfillment(of: [releaseFetch], timeout: 30)
                    return discovery
                }
                let replacement = FakeMobileAuthTransport()
                let cleanup = expectation(description: "logout owns cleanup \(name)")
                let releaseCleanup = expectation(description: "release cleanup \(name)")
                let coordinator = makeCoordinator(
                    defaults: defaults, websiteDataStore: store,
                    transports: [first, fetch, replacement, FakeMobileAuthTransport()],
                    onPreparePushLogout: { _ in
                        cleanup.fulfill()
                        await self.fulfillment(of: [releaseCleanup], timeout: 30)
                    }
                )
                coordinator.activateAccountSurface()
                _ = try await coordinator.bootstrap()
                _ = try coordinator.selectInstance(id: instance.id)
                coordinator.activateAccountSurface()
                let refresh = Task { try await coordinator.refresh() }
                await fulfillment(of: [fetched], timeout: 30)
                let logout = Task { try await coordinator.logout() }
                await fulfillment(of: [cleanup], timeout: 30)
                let refreshResult: Result<MobileSessionState, Error>
                let logoutResult: Result<MobileSessionState, Error>
                if refreshFirst {
                    releaseFetch.fulfill()
                    refreshResult = await refresh.result
                    releaseCleanup.fulfill()
                    logoutResult = await logout.result
                } else {
                    releaseCleanup.fulfill()
                    logoutResult = await logout.result
                    releaseFetch.fulfill()
                    refreshResult = await refresh.result
                }
                switch refreshResult {
                case .success: XCTFail("Older refresh must lose: \(name)")
                case .failure(let error):
                    XCTAssertEqual((error as? MobileAccountError)?.code, "stale_session", name)
                }
                XCTAssertEqual(try logoutResult.get(), .signedOut, name)
                XCTAssertNil(coordinator.currentAccount, name)
                XCTAssertNotEqual(store.identifier, oldIdentifier, name)
                let bootstrap = try await coordinator.bootstrap()
                XCTAssertEqual(bootstrap, .signedOut, name)
                let cooldown = try await coordinator.requestOTP(email: "next@example.com")
                XCTAssertEqual(cooldown, 60, name)
            }
        }
    }

    /// An older account's cleanup still in flight (its session ended) is
    /// borrowed by the sign-out, and does not suppress the next account's.
    func testAnOlderCleanupDoesNotSuppressANewerAccountsCleanup() async throws {
        let initial = FakeMobileAuthTransport()
        initial.session = snapshot(accountID: "account-1")
        let oldRefresh = FakeMobileAuthTransport()
        oldRefresh.fetchSessionHandler = { nil }
        let replacement = FakeMobileAuthTransport()
        replacement.session = snapshot(accountID: "account-2")
        let newRefresh = FakeMobileAuthTransport()
        newRefresh.fetchSessionHandler = { nil }
        let oldCleanup = expectation(description: "old account cleanup")
        let releaseOld = expectation(description: "release old account cleanup")
        var cleanups = 0
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [initial, oldRefresh, replacement, newRefresh]
                + (0..<3).map { _ in FakeMobileAuthTransport() },
            onPreparePushLogout: { _ in
                cleanups += 1
                if cleanups == 1 {
                    oldCleanup.fulfill()
                    await self.fulfillment(of: [releaseOld], timeout: 30)
                }
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        coordinator.activateAccountSurface()
        let pending = Task { try await coordinator.refresh() }
        await fulfillment(of: [oldCleanup], timeout: 30)
        _ = try await coordinator.logout()
        _ = try await coordinator.verifyOTP(email: "account-2@example.com", code: "123456")
        _ = try coordinator.selectInstance(id: instance.id)
        let state = try await coordinator.refresh()
        releaseOld.fulfill()
        switch await pending.result {
        case .success: XCTFail("Old account refresh must lose authority")
        case .failure(let error):
            XCTAssertEqual((error as? MobileAccountError)?.code, "stale_session")
        }
        // account-1's (borrowed by the sign-out), then account-2's.
        XCTAssertEqual(cleanups, 2)
        XCTAssertEqual(state, .signedOut)
        XCTAssertNil(coordinator.currentAccount)
    }

    func testRefreshPushLogoutKeepsTheOuterTransportOwner() async throws {
        let requirement = MobileSecondFactorRequirement(
            email: "account-1@example.com",
            gate: .challenge,
            methods: [.totp]
        )
        let removed = snapshot(accountID: "account-1", instances: [])
        // `cleanup`: the account's push logout, or none (an owed second
        // factor keeps push; a removed instance is reconciled afterwards).
        let rows: [(name: String, discovery: MobileSessionDiscovery?, state: MobileSessionState, transports: Int, cleanup: String)] = [
            ("second factor", .secondFactorRequired(requirement), .twoFactorRequired(requirement), 2, "none"),
            ("selected origin removed", .signedIn(removed), .signedIn(snapshot: removed, selectedInstanceID: nil), 2, "none"),
            ("signed out", nil, .signedOut, 3, "logout"),
            ("other account", .signedIn(snapshot(accountID: "account-2")), .signedOut, 3, "logout"),
        ]
        for visible in [false, true] {
            for row in rows {
                let name = "\(row.name), visible surface: \(visible)"
                let first = FakeMobileAuthTransport()
                first.session = snapshot(accountID: "account-1")
                let refresh = FakeMobileAuthTransport()
                refresh.fetchSessionHandler = { row.discovery }
                let replacement = FakeMobileAuthTransport()
                var runtime: MobileRuntimeContext?
                var created = 0
                var pushLogoutCalls = 0
                weak var callbackCoordinator: MobileSessionCoordinator?
                let coordinator = makeCoordinator(
                    defaults: makeDefaults(),
                    // An unexpected intermediate transport must be observable
                    // as a failed count assertion, not crash the test host.
                    transports: [first, refresh, replacement, FakeMobileAuthTransport()],
                    onCreateTransport: { created += 1 },
                    onOpen: { runtime = $0 },
                    onPreparePushLogout: { _ in
                        pushLogoutCalls += 1
                        guard let callbackCoordinator else {
                            return XCTFail("Missing push logout coordinator: \(name)")
                        }
                        do {
                            let response = try await callbackCoordinator.pushManagementRequest(
                                PushManagementRequest(
                                    method: "POST",
                                    path: "/api/push/logout",
                                    headers: [:],
                                    body: nil
                                )
                            )
                            XCTAssertEqual(response.statusCode, 200, name)
                        } catch {
                            XCTFail("Push logout failed: \(error), \(name)")
                        }
                    }
                )
                callbackCoordinator = coordinator
                coordinator.activateAccountSurface()
                _ = try await coordinator.bootstrap()
                _ = try coordinator.selectInstance(id: instance.id)
                let selected = try XCTUnwrap(runtime)
                if visible {
                    coordinator.activateAccountSurface()
                }

                let state = try await coordinator.refresh()

                XCTAssertEqual(state, row.state, name)
                XCTAssertEqual(pushLogoutCalls, row.cleanup == "logout" ? 1 : 0, name)
                XCTAssertEqual(created, row.transports, name)
                XCTAssertFalse(coordinator.isSelectedRuntime(selected), name)
                XCTAssertEqual(coordinator.isAccountSurfaceActive, visible, name)
                if visible {
                    coordinator.leaveAccountSurface()
                    XCTAssertFalse(coordinator.isAccountSurfaceActive, name)
                }
                XCTAssertTrue(refresh.invalidated, name)
                if row.transports == 3 {
                    XCTAssertTrue(replacement.invalidated, name)
                }
            }
        }
    }

    func testRefreshRemovingSelectedOriginReleasesRuntimeButKeepsAccount()
        async throws
    {
        let defaults = makeDefaults()
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        let removedTransport = FakeMobileAuthTransport()
        let replacement = MobileInstance(
            id: "instance-2",
            name: "Team Avibe",
            host: "team-app.avibe.bot",
            url: URL(string: "https://team-app.avibe.bot")!,
            relationship: "shared",
            ownerEmail: "owner@example.com",
            available: true
        )
        removedTransport.session = snapshot(
            accountID: "account-1",
            instances: [replacement]
        )
        var runtime: MobileRuntimeContext?
        var transitions = 0
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport, removedTransport],
            onOpen: { runtime = $0 },
            onPrepareAccountTransition: {
                transitions += 1
                return []
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        let selected = try XCTUnwrap(runtime)
        coordinator.activateAccountSurface()

        let state = try await coordinator.refresh()

        guard case .signedIn(_, let selectedInstanceID) = state else {
            return XCTFail("Expected a signed-in account after catalog removal")
        }
        XCTAssertNil(selectedInstanceID)
        XCTAssertFalse(coordinator.isCurrentRuntime(selected))
        XCTAssertEqual(coordinator.currentAccount?.id, "account-1")
        XCTAssertEqual(transitions, 1)
    }

    func testRefreshAfterSheetDismissReleasesHiddenTransportWhenOperationEnds()
        async throws
    {
        let defaults = makeDefaults()
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        let refreshTransport = FakeMobileAuthTransport()
        refreshTransport.session = snapshot(accountID: "account-1")
        let refreshStarted = expectation(description: "refresh started")
        let allowRefresh = expectation(description: "refresh may finish")
        refreshTransport.fetchSessionHandler = {
            refreshStarted.fulfill()
            await self.fulfillment(of: [allowRefresh], timeout: 30)
            return .signedIn(self.snapshot(accountID: "account-1"))
        }
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport, refreshTransport]
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        coordinator.activateAccountSurface()

        let refresh = Task { try await coordinator.refresh() }
        await fulfillment(of: [refreshStarted], timeout: 30)
        coordinator.leaveAccountSurface()
        XCTAssertFalse(refreshTransport.invalidated)

        allowRefresh.fulfill()
        _ = try await refresh.value
        XCTAssertTrue(refreshTransport.invalidated)
    }

    func testReopeningSheetCancelsDeferredTransportRelease() async throws {
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [transport]
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        let refreshStarted = expectation(description: "refresh started")
        let allowRefresh = expectation(description: "refresh may finish")
        transport.fetchSessionHandler = {
            refreshStarted.fulfill()
            await self.fulfillment(of: [allowRefresh], timeout: 30)
            return .signedIn(self.snapshot(accountID: "account-1"))
        }

        let refresh = Task { try await coordinator.refresh() }
        await fulfillment(of: [refreshStarted], timeout: 30)
        coordinator.leaveAccountSurface()
        coordinator.activateAccountSurface()
        allowRefresh.fulfill()
        _ = try await refresh.value
        XCTAssertFalse(transport.invalidated)
    }

    func testLogoutAllowsReplacementBootstrapDuringReset() async throws {
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        let logoutStarted = expectation(description: "logout started")
        let allowLogout = expectation(description: "logout may finish")
        transport.logoutHandler = {
            logoutStarted.fulfill()
            await self.fulfillment(of: [allowLogout], timeout: 30)
        }
        let replacement = FakeMobileAuthTransport()
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [transport, replacement]
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()

        let logout = Task { try await coordinator.logout() }
        await fulfillment(of: [logoutStarted], timeout: 30)
        let replacementState = try await coordinator.bootstrap()
        XCTAssertEqual(replacementState, .signedOut)

        allowLogout.fulfill()
        let logoutState = try await logout.value
        XCTAssertEqual(logoutState, .signedOut)
        XCTAssertTrue(transport.invalidated)
        XCTAssertFalse(replacement.invalidated)
        XCTAssertTrue(coordinator.isAccountSurfaceActive)
    }

    func testRefreshAccountChangeStillReleasesSelectedRuntime() async throws {
        let defaults = makeDefaults()
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        let refreshTransport = FakeMobileAuthTransport()
        refreshTransport.session = snapshot(accountID: "account-2")
        var runtime: MobileRuntimeContext?
        var transitions = 0
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport, refreshTransport, FakeMobileAuthTransport()],
            onOpen: { runtime = $0 },
            onPrepareAccountTransition: {
                transitions += 1
                return []
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        let selected = try XCTUnwrap(runtime)
        coordinator.activateAccountSurface()

        let refreshState = try await coordinator.refresh()
        XCTAssertEqual(refreshState, .signedOut)
        XCTAssertFalse(coordinator.isCurrentRuntime(selected))
        XCTAssertEqual(transitions, 1)
    }

    func testHiddenTransportStopsBeforeRuntimeAndRestartsOnlyForAccountSurface()
        async throws
    {
        let defaults = makeDefaults()
        var events: [String] = []
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        firstTransport.onInvalidate = {
            events.append("transport.invalidated")
        }
        let secondTransport = FakeMobileAuthTransport()
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport, secondTransport],
            onCreateTransport: {
                events.append("transport.created")
            },
            onOpen: { _ in
                events.append("runtime.opened")
            }
        )

        XCTAssertFalse(coordinator.isAccountSurfaceActive)
        coordinator.activateAccountSurface()
        XCTAssertTrue(coordinator.isAccountSurfaceActive)
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)

        XCTAssertFalse(coordinator.isAccountSurfaceActive)
        XCTAssertEqual(
            events,
            [
                "transport.created",
                "transport.invalidated",
                "runtime.opened",
            ]
        )

        coordinator.activateAccountSurface()
        XCTAssertTrue(coordinator.isAccountSurfaceActive)
        XCTAssertEqual(events.last, "transport.created")
    }

    func testAccountOverARuntimeKeepsRefreshAndReleasesForLogout() async throws {
        for operation in ["refresh", "logout"] {
            let defaults = makeDefaults()
            var events: [String] = []
            let bootstrapTransport = FakeMobileAuthTransport()
            bootstrapTransport.session = snapshot(accountID: "account-1")
            let accountTransport = FakeMobileAuthTransport()
            accountTransport.session = snapshot(accountID: "account-1")
            accountTransport.logoutHandler = {
                events.append("transport.logout")
            }
            let coordinator = makeCoordinator(
                defaults: defaults,
                transports: [
                    bootstrapTransport,
                    accountTransport,
                    FakeMobileAuthTransport(),
                ],
                onCreateTransport: {
                    events.append("transport.created")
                },
                onPrepareAccountTransition: {
                    events.append("runtime.released")
                    return []
                }
            )
            coordinator.activateAccountSurface()
            _ = try await coordinator.bootstrap()
            _ = try coordinator.selectInstance(id: instance.id)
            events.removeAll()

            // The account page over the runtime reads the session snapshot.
            guard case .signedIn = try await coordinator.bootstrap() else {
                return XCTFail("Expected the covered runtime's account")
            }
            XCTAssertFalse(coordinator.isAccountSurfaceActive, operation)
            XCTAssertEqual(events, [], operation)

            if operation == "refresh" {
                // A sheet refresh reuses the selected runtime and activates
                // only the hidden account transport.
                coordinator.activateAccountSurface()
                _ = try await coordinator.refresh()
                XCTAssertEqual(
                    events,
                    ["transport.created"],
                    operation
                )
            } else {
                let state = try await coordinator.logout()
                XCTAssertEqual(state, .signedOut)
                XCTAssertEqual(
                    events,
                    [
                        "runtime.released",
                        "transport.created",
                        "transport.logout",
                        "transport.created",
                    ],
                    operation
                )
            }
            XCTAssertEqual(coordinator.isAccountSurfaceActive, operation == "refresh")
        }
    }

    func testLogoutRevokesRuntimeAdmissionBeforeTheFirstSuspension() async throws {
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        var finishLogout: CheckedContinuation<Void, Never>?
        transport.logoutHandler = {
            await withCheckedContinuation { continuation in
                finishLogout = continuation
            }
        }
        var transitions = 0
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [transport, FakeMobileAuthTransport()],
            onPrepareAccountTransition: {
                transitions += 1
                return []
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()

        let logout = Task {
            try await coordinator.logout()
        }
        await Task.yield()

        XCTAssertEqual(transitions, 1)
        XCTAssertThrowsError(try coordinator.selectInstance(id: instance.id)) {
            XCTAssertEqual($0 as? MobileAccountError, .busy)
        }

        finishLogout?.resume()
        let state = try await logout.value
        XCTAssertEqual(state, .signedOut)
    }

    func testAccountSwitchInvalidatesADelayedRuntimeOpen() async throws {
        let defaults = makeDefaults()
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        let loginTransport = FakeMobileAuthTransport()
        var finishLogin: CheckedContinuation<MobileSessionSnapshot, Error>?
        loginTransport.verifyOTPHandler = { _, _ in
            try await withCheckedThrowingContinuation { continuation in
                finishLogin = continuation
            }
        }
        var pendingRuntime: MobileRuntimeContext?
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport, loginTransport],
            onOpen: {
                pendingRuntime = $0
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)
        let oldRuntime = try XCTUnwrap(pendingRuntime)
        XCTAssertTrue(coordinator.isCurrentRuntime(oldRuntime))

        coordinator.activateAccountSurface()
        let login = Task {
            try await coordinator.verifyOTP(
                email: "new-account@example.com",
                code: "654321"
            )
        }
        await Task.yield()

        XCTAssertFalse(coordinator.isCurrentRuntime(oldRuntime))
        finishLogin?.resume(returning: snapshot(accountID: "account-2"))
        guard case .signedIn(let fresh, _) = try await login.value else {
            return XCTFail("Expected the new account to sign in")
        }
        XCTAssertEqual(fresh.account.id, "account-2")
        XCTAssertFalse(coordinator.isCurrentRuntime(oldRuntime))
    }

    func testSingleFlightRejectsDuplicateOTPRequests() async throws {
        let defaults = makeDefaults()
        let bootstrapTransport = FakeMobileAuthTransport()
        let transport = FakeMobileAuthTransport()
        var finish: CheckedContinuation<Int, Error>?
        transport.requestOTPHandler = { _ in
            try await withCheckedThrowingContinuation { continuation in
                finish = continuation
            }
        }
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [bootstrapTransport, transport]
        )
        coordinator.activateAccountSurface()
        let bootstrapState = try await coordinator.bootstrap()
        XCTAssertEqual(bootstrapState, .signedOut)

        let first = Task {
            try await coordinator.requestOTP(email: "alex@example.com")
        }
        await Task.yield()

        do {
            _ = try await coordinator.requestOTP(email: "alex@example.com")
            XCTFail("Expected a busy error")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .busy)
        }

        finish?.resume(returning: 17)
        let result = try await first.value
        XCTAssertEqual(result, 17)
    }

    func testSingleFlightRejectsDuplicateOTPVerificationWithoutStalingTheFirst() async throws {
        let defaults = makeDefaults()
        let transport = FakeMobileAuthTransport()
        var finish: CheckedContinuation<MobileSessionSnapshot, Error>?
        transport.verifyOTPHandler = { _, _ in
            try await withCheckedThrowingContinuation { continuation in
                finish = continuation
            }
        }
        let coordinator = makeCoordinator(
            defaults: defaults,
            transports: [transport]
        )
        coordinator.activateAccountSurface()

        let first = Task {
            try await coordinator.verifyOTP(
                email: "alex@example.com",
                code: "123456"
            )
        }
        await Task.yield()

        do {
            _ = try await coordinator.verifyOTP(
                email: "alex@example.com",
                code: "123456"
            )
            XCTFail("Expected a busy error")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .busy)
        }

        finish?.resume(returning: snapshot(accountID: "account-1"))
        let state = try await first.value
        guard case .signedIn(let fresh, _) = state else {
            return XCTFail("Expected the first verification to succeed")
        }
        XCTAssertEqual(fresh.account.id, "account-1")
    }

    func testLogoutRotatesStoreAndRejectsLateResultsEvenWhenRemoteLogoutFails() async throws {
        let defaults = makeDefaults()
        let bootstrapTransport = FakeMobileAuthTransport()
        let oldTransport = FakeMobileAuthTransport()
        var finish: CheckedContinuation<Int, Error>?
        oldTransport.requestOTPHandler = { _ in
            try await withCheckedThrowingContinuation { continuation in
                finish = continuation
            }
        }
        oldTransport.logoutError = MobileAccountError.network
        let replacement = FakeMobileAuthTransport()
        let store = makeAccountStore(defaults: defaults)
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [bootstrapTransport, oldTransport, replacement]
        )
        coordinator.activateAccountSurface()
        let bootstrapState = try? await coordinator.bootstrap()
        XCTAssertEqual(bootstrapState, .signedOut)
        let oldIdentifier = store.identifier

        let lateRequest = Task {
            try await coordinator.requestOTP(email: "alex@example.com")
        }
        await Task.yield()
        let state = try await coordinator.logout()
        finish?.resume(returning: 21)

        XCTAssertEqual(state, .signedOut)
        XCTAssertNotEqual(store.identifier, oldIdentifier)
        XCTAssertTrue(oldTransport.cancelled)
        XCTAssertTrue(oldTransport.invalidated)
        do {
            _ = try await lateRequest.value
            XCTFail("Expected the old generation to be rejected")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error.code, "stale_session")
        } catch {
            XCTFail("Unexpected error: \(error)")
        }
    }

    func testSecondFactorKeepsTheSignInStoreUntilItPasses() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let transport = FakeMobileAuthTransport()
        transport.secondFactor = MobileSecondFactorRequirement(
            email: nil,
            gate: .challenge,
            methods: [.totp]
        )
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [transport]
        )
        coordinator.activateAccountSurface()
        let storeIdentifier = store.identifier

        let owed = try await coordinator.verifyOTP(
            email: " alex@example.com ",
            code: "123456"
        )
        XCTAssertEqual(
            owed,
            .twoFactorRequired(
                MobileSecondFactorRequirement(
                    email: "alex@example.com",
                    gate: .challenge,
                    methods: [.totp]
                )
            )
        )
        XCTAssertThrowsError(try coordinator.selectInstance(id: instance.id)) {
            XCTAssertEqual(($0 as? MobileAccountError)?.code, "unauthorized_instance")
        }

        do {
            _ = try await coordinator.verifySecondFactor(method: .totp, code: "000000")
            XCTFail("Expected the rejected code to fail")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .secondFactorInvalid)
        }
        XCTAssertEqual(store.identifier, storeIdentifier)
        let relaunched = try await coordinator.bootstrap()
        XCTAssertEqual(relaunched, owed)

        let proved = snapshot(accountID: "account-1")
        transport.verifySecondFactorHandler = { _ in
            transport.secondFactor = nil
            transport.session = proved
            return .signedIn(proved)
        }
        let state = try await coordinator.verifySecondFactor(
            method: .totp,
            code: " 287082 "
        )
        XCTAssertEqual(
            state,
            .signedIn(snapshot: proved, selectedInstanceID: nil)
        )
        XCTAssertEqual(transport.proofs.count, 2)
        XCTAssertEqual(transport.proofs.last?.codeProof?.0, .totp)
        XCTAssertEqual(transport.proofs.last?.codeProof?.1, "287082")
        XCTAssertEqual(store.identifier, storeIdentifier)
        XCTAssertFalse(transport.invalidated)
        XCTAssertEqual(try coordinator.selectInstance(id: instance.id), instance)
    }

    func testPasswordSignInRotatesTheStoreAfterEveryFailureAndKeepsItOnSuccess() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let rejected = FakeMobileAuthTransport()
        let endedSession = FakeMobileAuthTransport()
        endedSession.signInWithPasswordHandler = { _, _ in
            throw MobileAccountError.signedOut
        }
        let accepted = FakeMobileAuthTransport()
        accepted.signInWithPasswordHandler = { _, _ in
            MobilePasswordSignInDiscovery(
                discovery: .secondFactorRequired(
                    MobileSecondFactorRequirement(
                        email: nil,
                        gate: .challenge,
                        methods: [.totp]
                    )
                ),
                weakPasswordReasons: [.pwned]
            )
        }
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [rejected, endedSession, accepted]
        )
        coordinator.activateAccountSurface()
        var storeIdentifier = store.identifier

        // The page requires only a password; native repeats the email check.
        for (email, password) in [
            ("alex@example.com", ""),
            ("alex@", "correct-horse"),
        ] {
            do {
                _ = try await coordinator.signInWithPassword(
                    email: email,
                    password: password
                )
                XCTFail("Expected a malformed request for \(email)")
            } catch let error as MobileAccountError {
                XCTAssertEqual(error, .invalidRequest)
            }
        }
        XCTAssertTrue(rejected.passwordAttempts.isEmpty)
        XCTAssertEqual(store.identifier, storeIdentifier)

        do {
            _ = try await coordinator.signInWithPassword(
                email: " alex@example.com ",
                password: " correct horse "
            )
            XCTFail("Expected the rejected password to fail")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .invalidCredentials)
        }
        XCTAssertEqual(rejected.passwordAttempts.map(\.email), ["alex@example.com"])
        // A password is never trimmed.
        XCTAssertEqual(rejected.passwordAttempts.map(\.password), [" correct horse "])
        XCTAssertTrue(rejected.invalidated)
        XCTAssertNotEqual(store.identifier, storeIdentifier)
        storeIdentifier = store.identifier

        // The session's 401 is the explicit signed-out answer; it rotates too.
        let ended = try await coordinator.signInWithPassword(
            email: "alex@example.com",
            password: "correct-horse"
        )
        XCTAssertEqual(
            ended,
            MobilePasswordSignInResult(state: .signedOut, weakPasswordReasons: nil)
        )
        XCTAssertNil(ended.jsonObject["weak_password"])
        XCTAssertTrue(endedSession.invalidated)
        XCTAssertNotEqual(store.identifier, storeIdentifier)
        storeIdentifier = store.identifier

        let owed = try await coordinator.signInWithPassword(
            email: "alex@example.com",
            password: "correct-horse"
        )
        XCTAssertEqual(
            owed,
            MobilePasswordSignInResult(
                state: .twoFactorRequired(
                    MobileSecondFactorRequirement(
                        email: "alex@example.com",
                        gate: .challenge,
                        methods: [.totp]
                    )
                ),
                weakPasswordReasons: [.pwned]
            )
        )
        XCTAssertTrue(JSONSerialization.isValidJSONObject(owed.jsonObject))
        XCTAssertEqual(owed.jsonObject["status"] as? String, "twoFactorRequired")
        XCTAssertEqual(
            owed.jsonObject["weak_password"] as? NSDictionary,
            ["reasons": ["pwned"]]
        )
        XCTAssertEqual(store.identifier, storeIdentifier)
        XCTAssertFalse(accepted.invalidated)

        // The second factor continues on the same store, unchanged.
        let proved = snapshot(accountID: "account-1")
        accepted.verifySecondFactorHandler = { _ in .signedIn(proved) }
        let state = try await coordinator.verifySecondFactor(
            method: .totp,
            code: "287082"
        )
        XCTAssertEqual(state, .signedIn(snapshot: proved, selectedInstanceID: nil))
        XCTAssertEqual(store.identifier, storeIdentifier)
        XCTAssertEqual(try coordinator.selectInstance(id: instance.id), instance)
    }

    /// One store by construction: an account page that appears while a signed-out store is being
    /// prepared (the bootstrap's `401` waits for the old store's views before it rotates) gets no
    /// transport on the store about to be retired. The transport is made on the new store once it
    /// is current; Welcome's ways in, asked meanwhile, come from it, and the sign-in that follows
    /// runs, and lands, there.
    func testATransportAskedForWhileTheStoreRotatesIsMadeOnTheNewStore() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let retiring = store.identifier
        let signedOut = FakeMobileAuthTransport()
        let signingIn = FakeMobileAuthTransport()
        signingIn.advertised = [.google]
        let fresh = snapshot(accountID: "account-1")
        signingIn.signInWithPasswordHandler = { _, _ in
            MobilePasswordSignInDiscovery(discovery: .signedIn(fresh), weakPasswordReasons: nil)
        }
        // A view of the old store still alive keeps the rotation in its release wait.
        let held = WKWebView()
        var holds = true
        var coordinator: MobileSessionCoordinator?
        var askedWhileRotating = false
        // Welcome asks for the ways in as it appears: the new store's transport answers.
        var welcome: Task<MobileSignInMethods?, Never>?
        signedOut.onInvalidate = {
            Task { @MainActor in
                askedWhileRotating = store.identifier == retiring
                coordinator?.activateAccountSurface()
                welcome = Task { await coordinator?.signInMethods(within: 10) }
            }
        }
        coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [signedOut, signingIn],
            onPrepareAccountTransition: {
                defer { holds = false }
                return holds ? [WebsiteDataStoreReleaseBarrier(webViews: [held])] : []
            }
        )
        let account = try XCTUnwrap(coordinator)
        account.activateAccountSurface()

        let state = try await account.bootstrap()

        XCTAssertEqual(state, .signedOut)
        XCTAssertTrue(askedWhileRotating)
        XCTAssertNotEqual(store.identifier, retiring)
        XCTAssertEqual(signingIn.storeIdentifier, store.identifier)
        let methods = await welcome?.value
        XCTAssertEqual(methods?.providers, [.google])
        let result = try await account.signInWithPassword(email: "alex@example.com", password: "correct-horse")
        XCTAssertEqual(result.state, .signedIn(snapshot: fresh, selectedInstanceID: nil))
        XCTAssertEqual(signingIn.passwordAttempts.count, 1)
        withExtendedLifetime(held) {}
    }

    /// The sign-in guard, password: published only once the account's current store holds
    /// avibe.bot's session. When the store answered without it, the password (still in the call)
    /// signs in once more on the same store. A read that did not answer is not repeated, and a
    /// repeat that fails or does not hold either fails as the ordinary sign-in failure (`network`):
    /// nothing is published and the store is retired.
    func testPasswordSignInIsPublishedOnlyWhenTheCurrentStoreHoldsTheSession() async throws {
        enum Case: CaseIterable {
            case repeatHolds, repeatDoesNotHold, repeatFails, readDoesNotAnswer
        }
        let fresh = snapshot(accountID: "account-1")
        for path in Case.allCases {
            let defaults = makeDefaults()
            let store = makeAccountStore(defaults: defaults)
            let transport = FakeMobileAuthTransport()
            transport.writesSessionCookies = false
            transport.signInWithPasswordHandler = { [unowned transport] _, _ in
                if transport.passwordAttempts.count == 2 {
                    if path == .repeatFails {
                        throw MobileAccountError(code: "rate_limited", message: "Too many attempts.")
                    }
                    transport.writesSessionCookies = path == .repeatHolds
                }
                return MobilePasswordSignInDiscovery(discovery: .signedIn(fresh), weakPasswordReasons: nil)
            }
            let coordinator = makeCoordinator(
                defaults: defaults,
                websiteDataStore: store,
                transports: [transport, FakeMobileAuthTransport()],
                readStoreCookies: path == .readDoesNotAnswer ? { _ in nil } : nil
            )
            coordinator.activateAccountSurface()
            let signingStore = store.identifier

            if path == .repeatHolds {
                let result = try await coordinator.signInWithPassword(email: "alex@example.com", password: "correct-horse")
                XCTAssertEqual(result.state, .signedIn(snapshot: fresh, selectedInstanceID: nil))
                XCTAssertEqual(store.identifier, signingStore)
                XCTAssertFalse(transport.invalidated)
            } else {
                do {
                    _ = try await coordinator.signInWithPassword(email: "alex@example.com", password: "correct-horse")
                    XCTFail("Expected \(path) to fail closed")
                } catch let error as MobileAccountError {
                    XCTAssertEqual(error, .network, "\(path)")
                }
                XCTAssertNil(coordinator.currentAccount, "\(path)")
                XCTAssertNotEqual(store.identifier, signingStore, "\(path)")
                XCTAssertTrue(transport.invalidated, "\(path)")
            }
            XCTAssertEqual(transport.passwordAttempts.count, path == .readDoesNotAnswer ? 1 : 2, "\(path)")
        }
    }

    /// The sign-in guard where the sign-in's material is spent by the time the session is read (the
    /// email code, a passkey, a provider): no repeat. When the current store does not hold the
    /// session, or the transport is bound to a store that is no longer current, the attempt fails as
    /// an ordinary sign-in failure (`network`), nothing is published, and the store is retired.
    func testSignInsThatCannotRepeatFailClosedWhenTheStoreDoesNotHoldTheSession() async throws {
        enum Path: CaseIterable {
            case code, codeOnAnOldStore, passkey, provider
        }
        let fresh = snapshot(accountID: "account-1")
        for path in Path.allCases {
            let defaults = makeDefaults()
            let store = makeAccountStore(defaults: defaults)
            let transport = FakeMobileAuthTransport()
            transport.writesSessionCookies = path == .codeOnAnOldStore
            let authenticator = FakePasskeyAuthenticator()
            let web = FakeWebAuthenticator()
            var ranIn: UUID?
            var sentState = ""
            switch path {
            case .code:
                transport.verifyOTPHandler = { _, _ in
                    ranIn = store.identifier
                    return fresh
                }
            case .codeOnAnOldStore:
                // The session lands, in a store that is not the account's current one.
                transport.verifyOTPHandler = { [unowned transport] _, _ in
                    ranIn = store.identifier
                    transport.storeIdentifier = UUID()
                    return fresh
                }
            case .passkey:
                transport.primaryPasskeyStartHandler = {
                    MobilePrimaryPasskeyStart(
                        flow: "flow-1",
                        request: MobilePasskeyRequest(challenge: Data([7]), allowedCredentialIDs: [])
                    )
                }
                transport.primaryPasskeyVerifyHandler = { _, _ in ranIn = store.identifier }
                transport.session = fresh
                authenticator.result = .success(passkeyAssertion())
            case .provider:
                transport.providerStartHandler = { _, _, state in
                    sentState = state
                    return .browser(
                        transactionID: "transaction-1",
                        url: URL(string: "http://127.0.0.1:43127/api/mobile/auth/browser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA")!
                    )
                }
                web.handler = { _, _, _ in
                    URL(string: "https://127.0.0.1/mobile/auth/complete?code=one-time&state=\(sentState)")!
                }
                transport.providerExchangeHandler = { _, _, _ in
                    ranIn = store.identifier
                    return MobileProviderExchange(discovery: .signedIn(fresh), accountCreated: false)
                }
            }
            // Passkey and provider sign-ins start from a fresh store: the first one is rotated away.
            let startsFresh = path == .passkey || path == .provider
            let coordinator = makeCoordinator(
                defaults: defaults,
                websiteDataStore: store,
                transports: (startsFresh ? [FakeMobileAuthTransport()] : []) + [transport, FakeMobileAuthTransport()],
                passkeyAuthenticator: authenticator,
                webAuthenticator: web
            )
            coordinator.activateAccountSurface()

            do {
                switch path {
                case .code, .codeOnAnOldStore:
                    _ = try await coordinator.verifyOTP(email: "alex@example.com", code: "123456")
                case .passkey:
                    _ = try await coordinator.signInWithPasskey(presentationAnchor: UIWindow())
                case .provider:
                    _ = try await coordinator.signInWithProvider(.github, presentationAnchor: UIWindow())
                }
                XCTFail("Expected \(path) to fail closed")
            } catch let error as MobileAccountError {
                XCTAssertEqual(error, .network, "\(path)")
            }
            XCTAssertNil(coordinator.currentAccount, "\(path)")
            XCTAssertNotNil(ranIn, "\(path)")
            XCTAssertNotEqual(store.identifier, ranIn, "\(path)")
            XCTAssertTrue(transport.invalidated, "\(path)")
            XCTAssertLessThanOrEqual(transport.primaryPasskeyVerifications.count, 1)
            XCTAssertLessThanOrEqual(transport.providerExchanges.count, 1)
        }
    }

    /// The stored session opens an instance first only while avibe.bot's
    /// last confirmation of it is within its lifetime (14 days): an instance
    /// address that left the account cannot be another account's sooner than
    /// that. Past it, with no record of a confirmation (a session stored by
    /// an earlier build), or with one dated in the future, nothing is
    /// restored and the launch asks avibe.bot first. Only a signed-in answer
    /// from avibe.bot dates the session: reading it back does not, and a
    /// failed read does not.
    func testTheLastGoodSessionOpensFirstOnlyWithinItsConfirmationsLifetime() async throws {
        let confirmedAtKey = "avibe.mobile.lastGoodSessionConfirmedAt"
        let lifetime = MobileSessionConfirmation.lifetime
        XCTAssertEqual(lifetime, 14 * 24 * 60 * 60)
        let defaults = makeDefaults()
        let signedInAt = Date(timeIntervalSince1970: 1_800_000_000)
        var clock = signedInAt
        let first = FakeMobileAuthTransport()
        first.session = snapshot(accountID: "account-1")
        // Spare transports: an operation may open a new one.
        let spares = { (0..<4).map { _ in FakeMobileAuthTransport() } }
        let signedIn = makeCoordinator(defaults: defaults, transports: [first] + spares(), now: { clock })
        XCTAssertFalse(signedIn.sessionConfirmationIsCurrent)
        signedIn.activateAccountSurface()
        _ = try await signedIn.bootstrap()
        _ = try signedIn.selectInstance(id: instance.id)
        XCTAssertEqual(defaults.double(forKey: confirmedAtKey), signedInAt.timeIntervalSince1970)
        XCTAssertTrue(signedIn.sessionConfirmationIsCurrent)

        func relaunch(
            at date: Date,
            transports: [FakeMobileAuthTransport] = []
        ) -> MobileSessionCoordinator {
            clock = date
            return makeCoordinator(defaults: defaults, transports: transports + spares(), now: { clock })
        }
        let renewalAge = MobileSessionConfirmation.renewalAge
        XCTAssertEqual(renewalAge, 7 * 24 * 60 * 60)
        let rows: [(name: String, after: TimeInterval, opensFirst: Bool, renews: Bool)] = [
            ("at once", 0, true, false),
            ("a moment before it is asked for again", renewalAge - 1, true, false),
            ("old enough to be asked for again", renewalAge, true, true),
            ("a moment before the lifetime ends", lifetime - 1, true, true),
            ("as the lifetime ends", lifetime, false, false),
            ("long after", 45 * 24 * 60 * 60, false, false),
            ("the clock set back before the confirmation", -60, false, false),
        ]
        for row in rows {
            let relaunched = relaunch(at: signedInAt.addingTimeInterval(row.after))
            XCTAssertEqual(relaunched.restoreLastGoodSession() != nil, row.opensFirst, row.name)
            XCTAssertEqual(relaunched.sessionConfirmationIsCurrent, row.opensFirst, row.name)
            XCTAssertEqual(relaunched.sessionConfirmationIsDueForRenewal, row.renews, row.name)
            // Refused, it leaves no account behind for anything to open.
            XCTAssertEqual(relaunched.currentAccount?.id, row.opensFirst ? "account-1" : nil, row.name)
            // Reading the session back never dates it.
            XCTAssertEqual(defaults.double(forKey: confirmedAtKey), signedInAt.timeIntervalSince1970, row.name)
        }

        // A read that fails does not date it.
        let stale = signedInAt.addingTimeInterval(lifetime + 60)
        let failing = FakeMobileAuthTransport()
        failing.fetchSessionError = URLError(.notConnectedToInternet)
        let offline = relaunch(at: stale, transports: [failing])
        offline.activateAccountSurface()
        _ = try? await offline.bootstrap()
        XCTAssertEqual(defaults.double(forKey: confirmedAtKey), signedInAt.timeIntervalSince1970)
        XCTAssertFalse(offline.sessionConfirmationIsCurrent)

        // avibe.bot answering, signed in, dates it again: the next launch
        // opens first.
        let answering = FakeMobileAuthTransport()
        answering.session = snapshot(accountID: "account-1")
        let checked = relaunch(at: stale, transports: [answering])
        checked.activateAccountSurface()
        _ = try await checked.bootstrap()
        XCTAssertEqual(defaults.double(forKey: confirmedAtKey), stale.timeIntervalSince1970)
        XCTAssertNotNil(relaunch(at: stale.addingTimeInterval(60)).restoreLastGoodSession())

        // A session stored by a build from before the record: not opened
        // first.
        defaults.removeObject(forKey: confirmedAtKey)
        XCTAssertNil(relaunch(at: stale).restoreLastGoodSession())
        defaults.set(stale.timeIntervalSince1970, forKey: confirmedAtKey)

        // A refresh that answers dates it too; a sign-out takes the record
        // with the session.
        let refreshing = FakeMobileAuthTransport()
        refreshing.session = snapshot(accountID: "account-1")
        let later = stale.addingTimeInterval(3_600)
        let running = relaunch(at: later, transports: [refreshing])
        XCTAssertNotNil(running.restoreLastGoodSession())
        _ = try await running.refresh()
        XCTAssertEqual(defaults.double(forKey: confirmedAtKey), later.timeIntervalSince1970)
        running.activateAccountSurface()
        _ = try await running.logout()
        XCTAssertNil(defaults.object(forKey: confirmedAtKey))
        XCTAssertNil(defaults.object(forKey: "avibe.mobile.lastGoodSession"))
    }

    /// The Action Button's background take reads the stored selection
    /// without the account coordinator. It has a target only while
    /// avibe.bot's confirmation of the stored session is current; past it,
    /// or with no record, it has none (the take then asks for the App).
    func testTheBackgroundTakeHasNoTargetPastTheConfirmationsLifetime() throws {
        let defaults = makeDefaults()
        let store = UUID()
        defaults.set(
            Data(#"{"accountID":"account-1","instanceID":"instance-1","url":"https://alex-app.avibe.bot"}"#.utf8),
            forKey: VoiceCaptureTarget.selectionKey
        )
        defaults.set(store.uuidString, forKey: VoiceCaptureTarget.storeIdentifierKey)
        let confirmed = { (daysAgo: Double) in
            defaults.set(
                Date().addingTimeInterval(-daysAgo * 24 * 60 * 60).timeIntervalSince1970,
                forKey: MobileSessionConfirmation.key
            )
        }
        XCTAssertNil(VoiceCaptureTarget.current(defaults: defaults))
        confirmed(13)
        let target = try XCTUnwrap(VoiceCaptureTarget.current(defaults: defaults))
        XCTAssertEqual(target.accountID, "account-1")
        XCTAssertEqual(target.storeIdentifier, store)
        XCTAssertEqual(target.origin, WebOrigin.parseConfigured("https://alex-app.avibe.bot"))
        confirmed(15)
        XCTAssertNil(VoiceCaptureTarget.current(defaults: defaults))
        confirmed(-1)
        XCTAssertNil(VoiceCaptureTarget.current(defaults: defaults))
    }

    /// The last session avibe.bot confirmed, kept on the device so a cold
    /// start can open the selected instance before checking again: restored
    /// only for the account the selection belongs to, and gone with a
    /// sign-out (no account data is kept past it).
    func testTheLastGoodSessionRestoresTheSelectionAndGoesWithASignOut() async throws {
        let defaults = makeDefaults()
        let first = FakeMobileAuthTransport()
        let reported = MobileInstance(id: instance.id, name: instance.name, host: instance.host,
            url: instance.url, relationship: instance.relationship, ownerEmail: nil, available: true, version: "3.2.15rc45")
        first.session = snapshot(accountID: "account-1", instances: [reported])
        let signedIn = makeCoordinator(defaults: defaults, transports: [first] + (0..<3).map { _ in FakeMobileAuthTransport() })
        signedIn.activateAccountSurface()
        _ = try await signedIn.bootstrap()
        _ = try signedIn.selectInstance(id: instance.id)

        let relaunched = makeCoordinator(defaults: defaults, transports: [FakeMobileAuthTransport()])
        let restored = relaunched.restoreLastGoodSession()
        XCTAssertEqual(
            restored,
            .signedIn(snapshot: snapshot(accountID: "account-1"), selectedInstanceID: instance.id)
        )
        XCTAssertEqual(relaunched.currentAccount?.id, "account-1")
        let runtime = try XCTUnwrap(relaunched.restorableRuntime(from: try XCTUnwrap(restored)))
        XCTAssertEqual(runtime.instance.id, instance.id)
        XCTAssertEqual(runtime.instance.version, "3.2.15rc45")

        // Another account's selection, or a selected instance the stored
        // list shows unavailable: nothing opens first, and the stored
        // session stays for the check to replace.
        let stored = try XCTUnwrap(defaults.data(forKey: "avibe.mobile.lastGoodSession"))
        let selection = try XCTUnwrap(defaults.data(forKey: "avibe.mobile.selection"))
        defaults.set(
            Data(#"{"accountID":"account-2","instanceID":"instance-1","url":"https://alex-app.avibe.bot"}"#.utf8),
            forKey: "avibe.mobile.selection"
        )
        XCTAssertNil(makeCoordinator(defaults: defaults, transports: []).restoreLastGoodSession())
        defaults.set(selection, forKey: "avibe.mobile.selection")
        let offline = MobileSessionSnapshot(
            account: snapshot(accountID: "account-1").account,
            instances: [MobileInstance(
                id: instance.id, name: instance.name, host: instance.host, url: instance.url,
                relationship: "owner", ownerEmail: nil, available: false
            )]
        )
        defaults.set(try JSONEncoder().encode(offline), forKey: "avibe.mobile.lastGoodSession")
        let unavailable = makeCoordinator(defaults: defaults, transports: [])
        XCTAssertNil(unavailable.restoreLastGoodSession())
        XCTAssertNil(unavailable.currentAccount)
        XCTAssertNotNil(defaults.data(forKey: "avibe.mobile.lastGoodSession"))
        defaults.set(stored, forKey: "avibe.mobile.lastGoodSession")

        // Without a selection there is nothing to open first.
        let noSelection = makeDefaults()
        let other = FakeMobileAuthTransport()
        other.session = snapshot(accountID: "account-1")
        let signedInOnly = makeCoordinator(defaults: noSelection, transports: [other])
        signedInOnly.activateAccountSurface()
        _ = try await signedInOnly.bootstrap()
        XCTAssertNil(makeCoordinator(defaults: noSelection, transports: []).restoreLastGoodSession())

        // A sign-out takes it with it.
        signedIn.activateAccountSurface()
        _ = try await signedIn.logout()
        let afterSignOut = makeCoordinator(defaults: defaults, transports: [])
        XCTAssertNil(afterSignOut.restoreLastGoodSession())
        XCTAssertNil(afterSignOut.currentAccount)
        XCTAssertNil(defaults.object(forKey: "avibe.mobile.lastGoodSession"))
    }

    func testColdLaunchSecondFactorKeepsTheSelectionForTheSameAccount() async throws {
        let defaults = makeDefaults()
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        let first = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport]
        )
        first.activateAccountSurface()
        _ = try await first.bootstrap()
        _ = try first.selectInstance(id: instance.id)

        let store = makeAccountStore(defaults: defaults)
        let storeIdentifier = store.identifier
        let transport = FakeMobileAuthTransport()
        transport.secondFactor = MobileSecondFactorRequirement(
            email: "account-1@example.com",
            gate: .enroll,
            methods: []
        )
        let relaunched = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [transport]
        )
        relaunched.activateAccountSurface()
        let owed = try await relaunched.bootstrap()
        XCTAssertEqual(
            owed,
            .twoFactorRequired(
                MobileSecondFactorRequirement(
                    email: "account-1@example.com",
                    gate: .enroll,
                    methods: []
                )
            )
        )
        XCTAssertNil(relaunched.restorableRuntime(from: owed))

        transport.secondFactor = MobileSecondFactorRequirement(
            email: "account-1@example.com",
            gate: .challenge,
            methods: [.passkey]
        )
        guard case .twoFactorRequired(let enrolled) = try await relaunched.refresh() else {
            return XCTFail("Expected the session to still owe the second factor")
        }
        XCTAssertEqual(enrolled.gate, .challenge)

        transport.secondFactor = nil
        transport.session = snapshot(accountID: "account-1")
        let state = try await relaunched.refresh()
        XCTAssertEqual(
            state,
            .signedIn(
                snapshot: snapshot(accountID: "account-1"),
                selectedInstanceID: instance.id
            )
        )
        XCTAssertEqual(store.identifier, storeIdentifier)
    }

    func testSecondFactorSignedOutAnswerReplacesTheStore() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let transport = FakeMobileAuthTransport()
        transport.secondFactor = MobileSecondFactorRequirement(
            email: "alex@example.com",
            gate: .challenge,
            methods: [.passkey, .totp]
        )
        transport.verifySecondFactorHandler = { _ in
            throw MobileAccountError.signedOut
        }
        let replacement = FakeMobileAuthTransport()
        var pushLogouts: [PushRevokeReason] = []
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [transport, replacement],
            onPreparePushLogout: { reason in
                pushLogouts.append(reason)
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        let storeIdentifier = store.identifier

        let state = try await coordinator.verifySecondFactor(
            method: .recovery,
            code: "k7m2p-9xq4r"
        )

        XCTAssertEqual(state, .signedOut)
        XCTAssertNotEqual(store.identifier, storeIdentifier)
        XCTAssertTrue(transport.invalidated)
        XCTAssertTrue(coordinator.isAccountSurfaceActive)
        // The first factor lapsed while the second was owed: the session expired.
        XCTAssertEqual(pushLogouts, [.sessionExpired])
    }

    func testPasskeyExchangeStaysBetweenTransportAndNativeCode() async throws {
        let transport = FakeMobileAuthTransport()
        transport.secondFactor = MobileSecondFactorRequirement(
            email: "alex@example.com",
            gate: .challenge,
            methods: [.passkey, .totp]
        )
        let request = MobilePasskeyRequest(
            challenge: Data([1, 2, 3]),
            allowedCredentialIDs: [Data("cred-1".utf8)]
        )
        transport.passkeyChallengeHandler = {
            MobilePasskeyChallenge(request: request, token: "signed-challenge")
        }
        let authenticator = FakePasskeyAuthenticator()
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [transport],
            passkeyAuthenticator: authenticator
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        let anchor = UIWindow(frame: .zero)

        do {
            _ = try await coordinator.verifyPasskey(presentationAnchor: anchor)
            XCTFail("Expected the cancelled passkey to fail")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .passkeyCancelled)
        }
        XCTAssertTrue(transport.proofs.isEmpty)

        let assertion = MobilePasskeyAssertion(
            credentialID: Data("cred-1".utf8),
            clientDataJSON: Data("{}".utf8),
            authenticatorData: Data([1]),
            signature: Data([2]),
            userHandle: nil
        )
        authenticator.result = .success(assertion)
        let proved = snapshot(accountID: "account-1")
        transport.verifySecondFactorHandler = { _ in .signedIn(proved) }
        let state = try await coordinator.verifyPasskey(presentationAnchor: anchor)

        XCTAssertEqual(state, .signedIn(snapshot: proved, selectedInstanceID: nil))
        XCTAssertEqual(authenticator.requests, [request, request])
        let proof = try XCTUnwrap(transport.proofs.last?.passkeyProof)
        XCTAssertEqual(proof.token, "signed-challenge")
        XCTAssertEqual(
            proof.response as NSDictionary,
            assertion.authenticationResponseJSON as NSDictionary
        )

        let unavailable = FakeMobileAuthTransport()
        unavailable.secondFactor = transport.secondFactor
        let noPasskey = makeCoordinator(
            defaults: makeDefaults(),
            transports: [unavailable],
            passkeyAuthenticator: authenticator
        )
        noPasskey.activateAccountSurface()
        _ = try await noPasskey.bootstrap()
        do {
            _ = try await noPasskey.verifyPasskey(presentationAnchor: anchor)
            XCTFail("Expected an account without a passkey to fail")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error, .passkeyUnavailable)
        }
        XCTAssertEqual(authenticator.requests.count, 2)
    }

    func testPasskeyOptionsAndAssertionUseWebAuthnJSON() throws {
        XCTAssertEqual(MobileBase64URL.decode("AAEC_-8"), Data([0, 1, 2, 255, 239]))
        XCTAssertEqual(MobileBase64URL.encode(Data([0xfb, 0xff])), "-_8")
        for invalid in ["", "a", "AAEC+-8", "AAEC/-8", "AAEC_-8="] {
            XCTAssertNil(MobileBase64URL.decode(invalid), invalid)
        }

        let request = try MobilePasskeyRequest(
            options: [
                "challenge": "AAEC_-8",
                "rpId": "avibe.bot",
                "userVerification": "required",
                "allowCredentials": [
                    ["id": "Y3JlZC0x", "type": "public-key", "transports": ["internal"]],
                ],
            ]
        )
        XCTAssertEqual(request.challenge, Data([0, 1, 2, 255, 239]))
        XCTAssertEqual(request.allowedCredentialIDs, [Data("cred-1".utf8)])

        XCTAssertThrowsError(
            try MobilePasskeyRequest(options: ["challenge": "AAEC_-8", "rpId": "evil.example"])
        ) {
            XCTAssertEqual($0 as? MobileAccountError, .passkeyUnavailable)
        }
        XCTAssertThrowsError(
            try MobilePasskeyRequest(options: ["challenge": "AAEC_-8"])
        ) {
            XCTAssertEqual($0 as? MobileAccountError, .passkeyUnavailable)
        }
        XCTAssertThrowsError(
            try MobilePasskeyRequest(options: ["challenge": "not base64url!", "rpId": "avibe.bot"])
        ) {
            XCTAssertEqual($0 as? MobileAccountError, .network)
        }

        let response = MobilePasskeyAssertion(
            credentialID: Data("cred-1".utf8),
            clientDataJSON: Data("{}".utf8),
            authenticatorData: Data([1]),
            signature: Data([2]),
            userHandle: Data()
        ).authenticationResponseJSON
        let inner = try XCTUnwrap(response["response"] as? [String: Any])
        XCTAssertEqual(response["id"] as? String, "Y3JlZC0x")
        XCTAssertEqual(response["rawId"] as? String, "Y3JlZC0x")
        XCTAssertEqual(response["type"] as? String, "public-key")
        XCTAssertEqual(inner["clientDataJSON"] as? String, "e30")
        XCTAssertNil(inner["userHandle"])

        XCTAssertEqual(
            MobilePasskeyAuthenticator.mappedError(ASAuthorizationError(.canceled)),
            .passkeyCancelled
        )
        for error: Error in [
            ASAuthorizationError(.failed),
            ASAuthorizationError(.notHandled),
            URLError(.notConnectedToInternet),
        ] {
            XCTAssertEqual(
                MobilePasskeyAuthenticator.mappedError(error),
                .passkeyUnavailable
            )
        }
    }

    func testNamedStoreRemovalFailurePersistsUntilALaterSweep() async {
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let store = AccountWebsiteDataStore(
            defaults: defaults,
            operations: registry.operations
        )
        let oldIdentifier = store.identifier
        registry.failingIdentifiers.insert(oldIdentifier)

        await store.rotate()?.value

        XCTAssertTrue(registry.identifiers.contains(oldIdentifier))
        XCTAssertTrue(registry.identifiers.contains(store.identifier))
        XCTAssertEqual(registry.removalAttempts, [oldIdentifier])

        let relaunched = AccountWebsiteDataStore(
            defaults: defaults,
            operations: registry.operations
        )

        registry.failingIdentifiers.remove(oldIdentifier)
        await relaunched.sweepOrphans()

        XCTAssertFalse(registry.identifiers.contains(oldIdentifier))
        XCTAssertTrue(registry.identifiers.contains(relaunched.identifier))
        XCTAssertEqual(
            registry.removalAttempts.filter { $0 == oldIdentifier }.count,
            2
        )
        XCTAssertFalse(
            registry.removalAttempts.contains(relaunched.identifier)
        )
    }

    func testARemovedStoreThatComesBackIsRemovedAgainAndForgottenOnlyOnceGone() async {
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let store = AccountWebsiteDataStore(
            defaults: defaults,
            operations: registry.operations
        )
        let oldIdentifier = store.identifier
        // WebKit reports the removal as done, and the store's directory comes
        // back while its network session finishes closing (#3418).
        registry.returningIdentifiers.insert(oldIdentifier)

        await store.rotate()?.value

        XCTAssertEqual(registry.removalAttempts, [oldIdentifier])
        XCTAssertTrue(registry.identifiers.contains(oldIdentifier))
        XCTAssertTrue(store.ownedIdentifiers.contains(oldIdentifier))

        // The next launch removes it again, its session long closed.
        registry.returningIdentifiers.remove(oldIdentifier)
        let relaunched = AccountWebsiteDataStore(
            defaults: defaults,
            operations: registry.operations
        )
        await relaunched.sweepOrphans()

        XCTAssertEqual(registry.removalAttempts, [oldIdentifier, oldIdentifier])
        XCTAssertFalse(registry.identifiers.contains(oldIdentifier))
        XCTAssertTrue(relaunched.ownedIdentifiers.contains(oldIdentifier))

        // Gone now: the launch after forgets it, without removing it again.
        let gone = AccountWebsiteDataStore(
            defaults: defaults,
            operations: registry.operations
        )
        await gone.sweepOrphans()

        XCTAssertEqual(registry.removalAttempts, [oldIdentifier, oldIdentifier])
        XCTAssertEqual(gone.ownedIdentifiers, [gone.identifier])
        XCTAssertEqual(
            AccountWebsiteDataStore(
                defaults: defaults,
                operations: registry.operations
            ).ownedIdentifiers,
            [gone.identifier]
        )
    }

    /// WebKit answers a removal only once the store's own web process has
    /// exited, which can take minutes. A sign-out moves to the new store
    /// and is done without waiting for that; the removal goes on behind it,
    /// and the store is gone once WebKit answers.
    func testASignOutDoesNotWaitForAStoreRemovalWebKitHasNotAnswered() async throws {
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let store = AccountWebsiteDataStore(defaults: defaults, operations: registry.operations)
        let old = store.identifier
        registry.unansweredRemovals.insert(old)
        let coordinator = makeCoordinator(
            defaults: defaults, websiteDataStore: store,
            transports: [FakeMobileAuthTransport(), FakeMobileAuthTransport(), FakeMobileAuthTransport()]
        )
        coordinator.activateAccountSurface()

        let state = try await coordinator.logout()
        XCTAssertEqual(state, .signedOut)
        XCTAssertNotEqual(store.identifier, old)
        try await registry.removalAsked(for: old)
        XCTAssertTrue(registry.identifiers.contains(old), "WebKit has not answered yet")

        registry.answerRemoval(of: old)
        // A sweep asked for now runs after the one still going.
        await store.sweepOrphans()
        XCTAssertFalse(registry.identifiers.contains(old))
        XCTAssertFalse(store.ownedIdentifiers.contains(old))
    }

    /// The launch's sweep is started, not waited for, and a later sweep
    /// runs after it.
    func testALaunchSweepIsStartedWithoutWaiting() async throws {
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let orphan = UUID()
        registry.identifiers.insert(orphan)
        defaults.set([orphan.uuidString], forKey: "avibe.mobile.ownedWebsiteDataStoreIdentifiers")
        registry.unansweredRemovals.insert(orphan)
        let store = AccountWebsiteDataStore(defaults: defaults, operations: registry.operations)

        let sweep = store.startSweep()
        try await registry.removalAsked(for: orphan)
        XCTAssertTrue(registry.identifiers.contains(orphan))
        registry.answerRemoval(of: orphan)
        await sweep.value
        XCTAssertFalse(registry.identifiers.contains(orphan))
        XCTAssertTrue(registry.identifiers.contains(store.identifier))
    }

    /// A rotation while an earlier sweep still waits on WebKit: the store in
    /// use after it is never removed (each sweep takes its candidates when
    /// it starts, without the current store), and the stores before it are.
    func testARotationDuringABackgroundSweepNeverRemovesTheNewCurrentStore() async throws {
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let store = AccountWebsiteDataStore(defaults: defaults, operations: registry.operations)
        let first = store.identifier
        registry.unansweredRemovals.insert(first)

        let firstSweep = await store.rotate()
        try await registry.removalAsked(for: first)
        let second = store.identifier
        let secondSweep = await store.rotate()
        let current = store.identifier

        registry.answerRemoval(of: first)
        await firstSweep?.value
        await secondSweep?.value
        XCTAssertFalse(registry.removalAttempts.contains(current))
        XCTAssertTrue(registry.identifiers.contains(current))
        XCTAssertFalse(registry.identifiers.contains(first))
        XCTAssertFalse(registry.identifiers.contains(second))
    }

    /// A sign-out whose sweep waits behind a slow one, then a sign-in before
    /// it runs: the signed-out account's store is still removed (a newer
    /// account is no reason to skip it; only a view holding a store is).
    func testASignOutsSweepStillRemovesTheStoreAfterALaterSignIn() async throws {
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let orphan = UUID()
        registry.identifiers.insert(orphan)
        defaults.set([orphan.uuidString], forKey: "avibe.mobile.ownedWebsiteDataStoreIdentifiers")
        registry.unansweredRemovals.insert(orphan)
        let store = AccountWebsiteDataStore(defaults: defaults, operations: registry.operations)
        let signedOut = store.identifier
        let launchSweep = store.startSweep()
        try await registry.removalAsked(for: orphan)
        let coordinator = makeCoordinator(
            defaults: defaults, websiteDataStore: store,
            transports: (0..<6).map { _ in FakeMobileAuthTransport() }
        )
        coordinator.activateAccountSurface()

        _ = try await coordinator.logout()
        XCTAssertNotEqual(store.identifier, signedOut)
        _ = try await coordinator.requestOTP(email: "account-2@example.com")

        registry.answerRemoval(of: orphan)
        await launchSweep.value
        await store.startSweep(canSweep: { false }).value
        XCTAssertTrue(registry.removalAttempts.contains(signedOut))
        XCTAssertFalse(registry.identifiers.contains(signedOut))
        XCTAssertTrue(registry.identifiers.contains(store.identifier))
    }

    /// A transition that rotates while a view still holds the old store
    /// leaves it; a later sweep gated as the launch's is (`canSweepStores`)
    /// removes nothing while that view lives, and removes it once it is gone.
    func testALaterSweepLeavesAStoreAViewStillHolds() async throws {
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let store = AccountWebsiteDataStore(defaults: defaults, operations: registry.operations)
        let old = store.identifier
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        var heldView: WKWebView? = WKWebView(frame: .zero, configuration: configuration)
        let barrier = WebsiteDataStoreReleaseBarrier(webViews: [try XCTUnwrap(heldView)])
        var transitions = 0
        let coordinator = makeCoordinator(
            defaults: defaults, websiteDataStore: store,
            transports: (0..<4).map { _ in FakeMobileAuthTransport() },
            onPrepareAccountTransition: {
                transitions += 1
                return transitions == 1 ? [barrier] : []
            }
        )
        coordinator.activateAccountSurface()

        _ = try await coordinator.logout()
        XCTAssertNotEqual(store.identifier, old)
        XCTAssertFalse(coordinator.canSweepStores)
        await store.startSweep(canSweep: { coordinator.canSweepStores }).value
        XCTAssertTrue(registry.removalAttempts.isEmpty)
        XCTAssertTrue(registry.identifiers.contains(old))

        heldView = nil
        let released = await barrier.waitForRelease()
        XCTAssertTrue(released)
        XCTAssertTrue(coordinator.canSweepStores)
        await store.startSweep(canSweep: { coordinator.canSweepStores }).value
        XCTAssertEqual(registry.removalAttempts, [old])
        XCTAssertFalse(registry.identifiers.contains(old))
    }

    /// A removal that took over a second is kept, in milliseconds, for the
    /// next rendezvous request; one an answered request carried goes.
    func testASlowStoreRemovalIsKeptForTheNextRendezvous() async throws {
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let store = AccountWebsiteDataStore(defaults: defaults, operations: registry.operations)
        let old = store.identifier
        registry.unansweredRemovals.insert(old)
        let recorded = SlowStoreRemovals.shared.pending.count

        let sweep = await store.rotate()
        try await registry.removalAsked(for: old)
        // Longer than `slowRemoval`: the time it takes is what is measured.
        try await Task.sleep(for: .milliseconds(1_200))
        registry.answerRemoval(of: old)
        await sweep?.value

        let pending = SlowStoreRemovals.shared.pending
        XCTAssertEqual(pending.count, min(recorded + 1, SlowStoreRemovals.limit))
        let newest = try XCTUnwrap(pending.last)
        XCTAssertGreaterThanOrEqual(newest.milliseconds, 1_000)
        SlowStoreRemovals.shared.answered(pending)
        XCTAssertTrue(SlowStoreRemovals.shared.pending.isEmpty)
    }

    func testLaunchSweepIgnoresUnownedStoresAndPreservesTheCurrentStore() async {
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let store = AccountWebsiteDataStore(
            defaults: defaults,
            operations: registry.operations
        )
        let orphan = UUID()
        registry.identifiers.insert(orphan)

        await store.sweepOrphans()

        XCTAssertTrue(registry.identifiers.contains(orphan))
        XCTAssertTrue(registry.identifiers.contains(store.identifier))
        XCTAssertTrue(registry.removalAttempts.isEmpty)
    }

    func testStoreRemovalWaitIsBoundedAndDefersCleanupForARetainedWebView() async throws {
        for supersedesWaiter in [false, true] {
            let defaults = makeDefaults()
            let registry = FakeNamedDataStoreRegistry()
            let store = AccountWebsiteDataStore(defaults: defaults, operations: registry.operations)
            let oldIdentifier = store.identifier
            let configuration = WKWebViewConfiguration()
            configuration.websiteDataStore = .nonPersistent()
            var retainedWebView: WKWebView? = WKWebView(frame: .zero, configuration: configuration)
            var secondRetainedWebView: WKWebView? = WKWebView(frame: .zero, configuration: configuration)
            // A web content launch that finishes inside the timed sign-out
            // has held the main actor 1.2-1.4 s on CI (47089214093,
            // 143284766079): bring both views' processes up first.
            for view in [retainedWebView, secondRetainedWebView].compactMap({ $0 }) {
                let _: Bool = try await WebKitReadiness.withinLaunch(
                    onTimeout: WebKitReadiness.WebKitSilent(
                        message: "WebKit did not start a retained view's process within \(WebKitReadiness.webContentLaunch)"
                    )
                ) { done in
                    view.evaluateJavaScript("0") { _, _ in done(true) }
                }
            }
            let releaseBarrier = WebsiteDataStoreReleaseBarrier(webViews: [try XCTUnwrap(retainedWebView)])
            let secondReleaseBarrier = WebsiteDataStoreReleaseBarrier(webViews: [try XCTUnwrap(secondRetainedWebView)])
            let firstWait = supersedesWaiter
                ? expectation(description: "old transport released before barrier wait") : nil
            let original = FakeMobileAuthTransport()
            if let firstWait { original.onInvalidate = { firstWait.fulfill() } }
            var transitions = 0
            let coordinator = makeCoordinator(
                defaults: defaults, websiteDataStore: store,
                transports: [original, FakeMobileAuthTransport(), FakeMobileAuthTransport()],
                onPrepareAccountTransition: {
                    transitions += 1
                    // AppModel drains the barriers once, not again on reset.
                    return transitions == 1 ? [releaseBarrier, secondReleaseBarrier] : []
                }
            )
            coordinator.activateAccountSurface()
            var older: Task<Int, Error>?
            if let firstWait {
                older = Task { try await coordinator.requestOTP(email: "old@example.com") }
                await fulfillment(of: [firstWait], timeout: 30)
                XCTAssertEqual(store.identifier, oldIdentifier)
            }
            let clock = ContinuousClock()
            let startedAt = clock.now
            let state = try await coordinator.logout()
            let elapsed = startedAt.duration(to: clock.now)
            if let older {
                switch await older.result {
                case .success: XCTFail("Old rotation must lose reset authority")
                case .failure(let error):
                    XCTAssertEqual((error as? MobileAccountError)?.code, "stale_session")
                }
            }
            XCTAssertEqual(state, .signedOut)
            XCTAssertLessThan(elapsed, .milliseconds(1500))
            XCTAssertNotEqual(store.identifier, oldIdentifier)
            XCTAssertTrue(registry.identifiers.contains(oldIdentifier))
            XCTAssertTrue(registry.removalAttempts.isEmpty, "supersedes waiter: \(supersedesWaiter)")

            retainedWebView = nil
            secondRetainedWebView = nil
            let unreleased = await WebsiteDataStoreReleaseBarrier.waitForRelease(of: [releaseBarrier, secondReleaseBarrier])
            XCTAssertTrue(unreleased.isEmpty)
            await store.sweepOrphans()
            XCTAssertFalse(registry.identifiers.contains(oldIdentifier))
            XCTAssertEqual(registry.removalAttempts, [oldIdentifier])
        }
    }

    func testAccountTransitionReleasesARealPopupBeforeStoreRemoval() async throws {
        let steps = PopupTestSteps()
        let defaults = makeDefaults()
        let registry = FakeNamedDataStoreRegistry()
        let store = AccountWebsiteDataStore(
            defaults: defaults,
            operations: registry.operations
        )
        let oldIdentifier = store.identifier
        let controller = WebViewController(
            instanceOrigin: WebOrigin.parseConfigured(
                "https://alice-app.avibe.bot"
            )!,
            websiteDataStore: store.dataStore,
            // No automatic load of the instance over the network: the test
            // loads its own document below.
            directLoadGate: { .held },
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )
        // Hosted in the app's window scene, as the tests that need a live
        // WebKit page are (HealthDataReaderTests, NavigationPolicyTests):
        // a window made with only a frame belongs to no scene.
        let scene = try XCTUnwrap(
            UIApplication.shared.connectedScenes
                .compactMap { $0 as? UIWindowScene }
                .first,
            "The popup test hosts its page in the app's window scene."
        )
        let previous = scene.windows.first(where: \.isKeyWindow)
        let window = UIWindow(windowScene: scene)
        window.frame = CGRect(x: 0, y: 0, width: 390, height: 700)
        window.windowLevel = .normal + 1
        window.rootViewController = controller
        window.makeKeyAndVisible()
        controller.loadViewIfNeeded()
        controller.view.frame = window.bounds
        controller.view.layoutIfNeeded()
        defer {
            window.isHidden = true
            previous?.makeKey()
        }
        steps.ended("host-window")

        var runtimeWebView: WKWebView? = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        runtimeWebView?.loadHTMLString(
            """
            <!doctype html>
            <html>
              <body>
                <button id="open-popup" onclick="window.open('about:blank', '_blank')">
                  Open
                </button>
              </body>
            </html>
            """,
            baseURL: URL(string: "https://alice-app.avibe.bot")!
        )
        // Waited for apart from the button so the step line tells a silent
        // process from a page.
        //
        // TEMPORARY 600 s budget for this one wait; every other bound in
        // this test and the bundle stays at `webContentLaunch` (120 s). A
        // known, unsolved, intermittent stall of the test host and WebKit
        // holds this first document for about 8 minutes, and the test then
        // goes on: slow in 4 of 6 observations on CI (47098377387 passed in
        // 601 s, 47145567707 in 497 s; 47116950334 failed at 516 s on a
        // bound that fired late), 2.7 s in 47181493079. At 120 s it would
        // turn the RC gate red at random, and the gate's stall retry covers
        // only proven launch stalls. A real hang still fails, at 600 s, with
        // the clock summary. Return to the default budget once the stall's
        // cause is known. Past 120 s, `PopupSlowWait` records what each
        // clock is doing, so a slow run that passes still says why.
        let slowWait = PopupSlowWait(test: self, page: runtimeWebView)
        defer { slowWait.cancel() }
        try await steps.bounded("runtime-document") {
            try await WebKitReadiness.waitForDocument(
                in: try XCTUnwrap(runtimeWebView),
                budget: .seconds(600)
            )
        }
        slowWait.finish()
        let popupButtonReady = try await steps.bounded("popup-button") {
            try await waitForJavaScriptValue(
                in: try XCTUnwrap(runtimeWebView)
            ) {
                """
                document.querySelector("#open-popup") instanceof HTMLButtonElement
                """
            }
        }
        XCTAssertTrue(popupButtonReady)
        // Weak: the view must be released before the store is removed.
        try await steps.run("click") { [weak runtimeWebView] in
            _ = try await runtimeWebView?.evaluateJavaScript(
                """
                document.querySelector("#open-popup").click()
                """
            )
        }

        var popupNavigationController: UINavigationController?
        for _ in 0..<50 {
            if let presented = controller.presentedViewController
                as? UINavigationController
            {
                popupNavigationController = presented
                break
            }
            try await Task.sleep(for: .milliseconds(100))
        }
        steps.ended("popup-presented")
        var popupController: UIViewController? = try XCTUnwrap(
            popupNavigationController?.topViewController
        )
        popupController?.loadViewIfNeeded()

        var childWebView: WKWebView? = try XCTUnwrap(
            descendantWebViews(in: try XCTUnwrap(popupController?.view)).first
        )
        let navigationProbe = NavigationCallbackProbe()
        childWebView?.navigationDelegate = navigationProbe
        childWebView?.loadHTMLString(
            "<!doctype html><title>Child</title><p>Loading</p>",
            baseURL: nil
        )
        // The popup's first navigation may need a web content launch.
        await fulfillment(
            of: [navigationProbe.started],
            timeout: WebKitReadiness.webContentLaunchSeconds
        )
        steps.ended("popup-navigation-started")

        let runtimeReference = WeakObjectReference(runtimeWebView)
        let childReference = WeakObjectReference(childWebView)
        let popupNavigationReference = WeakObjectReference(
            popupNavigationController
        )
        runtimeWebView = nil
        childWebView = nil
        popupController = nil
        popupNavigationController = nil

        var releasedBeforeRemoval = false
        registry.beforeRemoval = { identifier in
            if identifier == oldIdentifier {
                releasedBeforeRemoval =
                    runtimeReference.value == nil
                    && childReference.value == nil
            }
        }
        let coordinator = makeCoordinator(
            defaults: defaults,
            websiteDataStore: store,
            transports: [
                FakeMobileAuthTransport(),
                FakeMobileAuthTransport(),
            ],
            onPrepareAccountTransition: {
                [controller.invalidateForAccountTransition()]
            }
        )
        coordinator.activateAccountSurface()

        try await steps.run("logout") {
            _ = try await coordinator.logout()
        }
        // The removal runs behind the sign-out: wait for it.
        try await steps.run("store-removal") {
            await store.sweepOrphans()
        }

        XCTAssertEqual(registry.removalAttempts, [oldIdentifier])
        XCTAssertTrue(releasedBeforeRemoval)
        XCTAssertNil(runtimeReference.value)
        XCTAssertNil(childReference.value)
        var popupWasDismissed = false
        for _ in 0..<50 {
            if controller.presentedViewController == nil {
                popupWasDismissed = true
                break
            }
            try await Task.sleep(for: .milliseconds(100))
        }
        steps.ended("popup-dismissed")
        XCTAssertTrue(popupWasDismissed)
        XCTAssertNil(
            popupNavigationReference.value?.presentingViewController
        )

        let callbackCountAfterLogout = navigationProbe.callbackCount
        try await Task.sleep(for: .milliseconds(500))
        steps.ended("after-logout-quiet")
        XCTAssertEqual(
            navigationProbe.callbackCount,
            callbackCountAfterLogout
        )
    }

    func testInvalidatedRuntimeControllerDoesNotRecreateAStoreWebView() {
        let controller = WebViewController(
            instanceOrigin: WebOrigin.parseConfigured(
                "https://alice-app.avibe.bot"
            )!,
            websiteDataStore: .nonPersistent(),
            didStartLoading: {},
            didFinishLoading: {},
            didFailLoading: {}
        )

        _ = controller.invalidateForAccountTransition()
        controller.loadViewIfNeeded()

        XCTAssertTrue(
            controller.view.subviews.compactMap { $0 as? WKWebView }.isEmpty
        )
    }

    private var instance: MobileInstance {
        MobileInstance(
            id: "instance-1",
            name: "Personal Avibe",
            host: "alex-app.avibe.bot",
            url: URL(string: "https://alex-app.avibe.bot")!,
            relationship: "owner",
            ownerEmail: nil,
            available: true
        )
    }

    private func snapshot(
        accountID: String,
        instances: [MobileInstance]? = nil
    ) -> MobileSessionSnapshot {
        MobileSessionSnapshot(
            account: MobileAccount(
                id: accountID,
                email: "\(accountID)@example.com"
            ),
            instances: instances ?? [instance]
        )
    }

    func testColdSecondFactorAuthenticationRestoresSavedHealthWithoutForegroundEntry() async throws {
        let defaults = makeDefaults()
        let store = makeAccountStore(defaults: defaults)
        let health = try makeSavedHealthFixture(binding: store.identifier)
        let transport = FakeMobileAuthTransport()
        transport.secondFactor = MobileSecondFactorRequirement(
            email: "account-1@example.com", gate: .challenge, methods: [.totp]
        )
        transport.verifySecondFactorHandler = { _ in .signedIn(self.snapshot(accountID: "account-1")) }
        let coordinator = makeCoordinator(defaults: defaults, websiteDataStore: store, transports: [transport],
            onHealthAccountEvent: { health.coordinator.accountEvent($0) })
        health.coordinator.accountIDProvider = { [weak coordinator] in coordinator?.healthAccountID }
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        await health.coordinator.resume(foreground: false)
        XCTAssertEqual(health.reader.starts, 0)
        _ = try await coordinator.verifySecondFactor(method: .totp, code: "123456")
        try await waitForHealthRestore(health)
        XCTAssertEqual(health.reader.starts, 1)
        XCTAssertEqual(health.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, 1)
    }

    func testHealthAuthenticationWaitsForPushCleanupAndLogoutRetiresIt() async throws {
        // Since #3953 a refresh settles push first only when the persisted push account
        // names another account; removing the selected instance runs no push cleanup.
        for scenario in ["pushCleanup", "pushCleanupThenSignOut", "removedInstance"] {
            let signOut = scenario == "pushCleanupThenSignOut"
            let removedInstance = scenario == "removedInstance"
            let defaults = makeDefaults()
            let store = makeAccountStore(defaults: defaults)
            let health = try makeSavedHealthFixture(binding: store.identifier)
            let initial = FakeMobileAuthTransport()
            initial.session = snapshot(accountID: "account-1")
            let refreshTransport = FakeMobileAuthTransport()
            refreshTransport.session = removedInstance
                ? snapshot(accountID: "account-1", instances: []) : snapshot(accountID: "account-1")
            // Not registered with the test: the removed-instance scenario never waits on them.
            let started = XCTestExpectation(description: "push cleanup")
            let release = XCTestExpectation(description: "release push cleanup")
            var cleanups = 0
            var forward = false
            var authentications = 0
            let coordinator = makeCoordinator(defaults: defaults, websiteDataStore: store,
                transports: [initial, refreshTransport, FakeMobileAuthTransport(), FakeMobileAuthTransport()],
                onHealthAccountEvent: { event in
                    guard forward else { return }
                    if case .authenticated = event { authentications += 1 }
                    health.coordinator.accountEvent(event)
                }, onPreparePushLogout: { _ in
                    cleanups += 1
                    if cleanups == 1 {
                        started.fulfill()
                        await self.fulfillment(of: [release], timeout: 10)
                    }
                })
            health.coordinator.accountIDProvider = { [weak coordinator] in coordinator?.healthAccountID }
            coordinator.activateAccountSurface()
            _ = try await coordinator.bootstrap()
            _ = try coordinator.selectInstance(id: instance.id)
            coordinator.activateAccountSurface()
            if !removedInstance {
                // The persisted push record names another account, so this refresh settles push first.
                defaults.set("account-0", forKey: "avibe.mobile.pushAccount")
            }
            forward = true
            let refresh = Task { try await coordinator.refresh() }
            if removedInstance {
                _ = try await refresh.value
                try await waitForHealthRestore(health)
                XCTAssertEqual(cleanups, 0)
                XCTAssertEqual(authentications, 1)
                XCTAssertEqual(health.reader.starts, 1)
                XCTAssertEqual(health.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, 1)
                continue
            }
            await fulfillment(of: [started], timeout: 10)
            XCTAssertNil(coordinator.healthAccountID)
            XCTAssertEqual(authentications, 0)
            XCTAssertEqual(health.reader.starts, 0)
            if signOut { _ = try await coordinator.logout() }
            release.fulfill()
            if signOut {
                switch await refresh.result {
                case .success: XCTFail("A superseded refresh must not authenticate Health")
                case .failure(let error):
                    XCTAssertEqual((error as? MobileAccountError)?.code, "stale_session")
                }
                XCTAssertEqual(authentications, 0)
                XCTAssertNil(coordinator.healthAccountID)
                XCTAssertEqual(health.reader.starts, 0)
                XCTAssertTrue(health.client.calls.allSatisfy { $0.method == "DELETE" })
            } else {
                _ = try await refresh.value
                try await waitForHealthRestore(health)
                XCTAssertEqual(authentications, 1)
                XCTAssertEqual(health.reader.starts, 1)
                XCTAssertEqual(health.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, 1)
            }
        }
    }

    private func makeSavedHealthFixture(binding: UUID) throws -> HealthCoordinatorFixture {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("MobileHealthConsumer.\(UUID().uuidString)", isDirectory: true)
        let health = HealthCoordinatorFixture(directory: directory, savedIdentity: true)
        health.credentials.identity?.websiteDataStoreID = binding
        health.coordinator.websiteDataStoreIDProvider = { binding }
        addTeardownBlock { @MainActor in
            await health.coordinator.logout()
            health.client.releasePending()
        }
        return health
    }

    private func waitForHealthRestore(_ health: HealthCoordinatorFixture) async throws {
        let deadline = ContinuousClock.now.advanced(by: .seconds(5))
        while health.client.calls.filter({ $0.path.hasSuffix("/manifest") }).isEmpty {
            guard ContinuousClock.now < deadline else {
                return XCTFail("Authenticated Health restoration did not run")
            }
            try await Task.sleep(for: .milliseconds(10))
        }
    }

    func testLogoutRevokesAndDetachesBeforeAwaitingPushCleanup() async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        let cleanupStarted = expectation(description: "push cleanup started")
        let releaseCleanup = expectation(description: "release push cleanup")
        var transitionPreparations = 0
        var transitionEvents: [String] = []
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [
                transport,
                FakeMobileAuthTransport(),
                FakeMobileAuthTransport(),
            ],
            onPrepareAccountTransition: {
                transitionPreparations += 1
                transitionEvents.append("runtime_revoked")
                return []
            },
            onDetachActiveOwner: {
                transitionEvents.append("detached")
                return true
            },
            onHealthAccountEvent: { event in
                if case .signedOut = event { transitionEvents.append("health_revoked") }
            },
            onPreparePushLogout: { _ in
                transitionEvents.append("push_cleanup_started")
                cleanupStarted.fulfill()
                await self.fulfillment(of: [releaseCleanup], timeout: 30)
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)

        let logout = Task { try await coordinator.logout() }
        await fulfillment(of: [cleanupStarted], timeout: 30)
        XCTAssertEqual(transitionPreparations, 1)
        XCTAssertEqual(
            transitionEvents,
            [
                "runtime_revoked",
                "health_revoked",
                "detached",
                "push_cleanup_started",
            ]
        )
        releaseCleanup.fulfill()
        let logoutRoute = try await logout.value
        XCTAssertEqual(logoutRoute, .signedOut)
        XCTAssertEqual(transitionPreparations, 1)
    }

    // Route B: schedule persistence cannot retain an account's authorization.
    // E1/E5 still require immediate detach notification before awaited cleanup;
    // the file store owns its pending durable revocation, not this transaction.
    func testDetachFailureStillCompletesLogoutAfterImmediateRevocation() async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-1")
        var transitionPreparations = 0
        var pushCleanupCalls = 0
        let cleanupStarted = expectation(description: "push cleanup after failed detach")
        let releaseCleanup = expectation(description: "release push cleanup after failed detach")
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [transport, FakeMobileAuthTransport(), FakeMobileAuthTransport()],
            onPrepareAccountTransition: {
                transitionPreparations += 1
                return []
            },
            onDetachActiveOwner: { false },
            onPreparePushLogout: { _ in
                pushCleanupCalls += 1
                cleanupStarted.fulfill()
                await self.fulfillment(of: [releaseCleanup], timeout: 30)
            }
        )
        coordinator.activateAccountSurface()
        _ = try await coordinator.bootstrap()
        _ = try coordinator.selectInstance(id: instance.id)

        let logout = Task { try await coordinator.logout() }
        await fulfillment(of: [cleanupStarted], timeout: 30)
        XCTAssertEqual(transitionPreparations, 1)
        XCTAssertThrowsError(try coordinator.selectInstance(id: instance.id))
        let duringCleanup = try await coordinator.bootstrap()
        XCTAssertEqual(duringCleanup, .signedOut)
        releaseCleanup.fulfill()
        let state = try await logout.value
        XCTAssertEqual(state, .signedOut)
        XCTAssertEqual(transitionPreparations, 1)
        XCTAssertEqual(pushCleanupCalls, 1)
        XCTAssertNil(coordinator.currentAccount)
        XCTAssertThrowsError(try coordinator.selectInstance(id: instance.id))
    }

    // I3 review E1: a new authenticated account is not exposed until owner sync commits.
    func testAuthenticatedAccountWaitsWhenScheduleOwnerCommitFails() async throws {
        let transport = FakeMobileAuthTransport()
        transport.session = snapshot(accountID: "account-2")
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [transport],
            onAuthenticatedAccount: { _ in false }
        )
        coordinator.activateAccountSurface()

        do {
            _ = try await coordinator.bootstrap()
            XCTFail("Bootstrap should stop when the schedule owner cannot be committed.")
        } catch let error as MobileAccountError {
            XCTAssertEqual(error.code, "local_state_unavailable")
        }
        XCTAssertNil(coordinator.currentAccount)
    }

    // I3 review D2: server-signed-out bootstrap is not an explicit owner detach.
    func testColdStartSignedOutPreservesThePersistedScheduleOwner() async throws {
        let defaults = makeDefaults()
        let signedIn = FakeMobileAuthTransport()
        signedIn.session = snapshot(accountID: "account-1")
        let first = makeCoordinator(
            defaults: defaults,
            transports: [signedIn]
        )
        first.activateAccountSurface()
        _ = try await first.bootstrap()
        _ = try first.selectInstance(id: instance.id)

        let signedOut = FakeMobileAuthTransport()
        signedOut.session = nil
        var detachedAccounts: [String] = []
        let relaunched = makeCoordinator(
            defaults: defaults,
            transports: [signedOut, FakeMobileAuthTransport()],
            onDetachActiveOwner: {
                detachedAccounts.append("detached")
                return true
            }
        )
        relaunched.activateAccountSurface()

        let relaunchedRoute = try await relaunched.bootstrap()
        XCTAssertEqual(relaunchedRoute, .signedOut)
        XCTAssertEqual(detachedAccounts, [])
    }

    // I3 simplification 2: stale selection cannot prove the persisted schedule owner changed.
    func testColdStartStaleSelectionUsesAuthenticatedAccountOwnerFence() async throws {
        let defaults = makeDefaults()
        let staleTransport = FakeMobileAuthTransport()
        staleTransport.session = snapshot(accountID: "account-2")
        let first = makeCoordinator(
            defaults: defaults,
            transports: [staleTransport]
        )
        first.activateAccountSurface()
        _ = try await first.bootstrap()
        _ = try first.selectInstance(id: instance.id)

        let matchingOwnerTransport = FakeMobileAuthTransport()
        matchingOwnerTransport.session = snapshot(accountID: "account-1")
        let matchingOwnerBootstrapTransport = FakeMobileAuthTransport()
        matchingOwnerBootstrapTransport.session = snapshot(accountID: "account-1")
        var explicitDetachCount = 0
        var authenticatedAccounts: [String] = []
        let relaunched = makeCoordinator(
            defaults: defaults,
            transports: [matchingOwnerTransport, matchingOwnerBootstrapTransport],
            onDetachActiveOwner: {
                explicitDetachCount += 1
                return true
            },
            onDetachActiveOwnerForAuthenticatedAccount: { accountID in
                authenticatedAccounts.append(accountID)
                return true
            }
        )
        relaunched.activateAccountSurface()

        let relaunchedRoute = try await relaunched.bootstrap()
        XCTAssertEqual(relaunchedRoute, .signedOut)
        XCTAssertNil(relaunched.currentAccount)
        XCTAssertEqual(explicitDetachCount, 0)
        XCTAssertEqual(authenticatedAccounts, ["account-1"])
    }

    // I3 simplification 2: a proven different account detaches the persisted owner.
    func testColdStartDifferentAccountDetachesThePersistedDepartingAccount() async throws {
        let defaults = makeDefaults()
        let firstTransport = FakeMobileAuthTransport()
        firstTransport.session = snapshot(accountID: "account-1")
        let first = makeCoordinator(
            defaults: defaults,
            transports: [firstTransport]
        )
        first.activateAccountSurface()
        _ = try await first.bootstrap()
        _ = try first.selectInstance(id: instance.id)

        let replacementTransport = FakeMobileAuthTransport()
        replacementTransport.session = snapshot(accountID: "account-2")
        let replacementBootstrapTransport = FakeMobileAuthTransport()
        replacementBootstrapTransport.session = snapshot(accountID: "account-2")
        var explicitDetachCount = 0
        var authenticatedAccounts: [String] = []
        let relaunched = makeCoordinator(
            defaults: defaults,
            transports: [replacementTransport, replacementBootstrapTransport],
            onDetachActiveOwner: {
                explicitDetachCount += 1
                return true
            },
            onDetachActiveOwnerForAuthenticatedAccount: { accountID in
                authenticatedAccounts.append(accountID)
                return true
            }
        )
        relaunched.activateAccountSurface()

        let relaunchedRoute = try await relaunched.bootstrap()
        XCTAssertEqual(relaunchedRoute, .signedOut)
        XCTAssertNil(relaunched.currentAccount)
        XCTAssertEqual(explicitDetachCount, 0)
        XCTAssertEqual(authenticatedAccounts, ["account-2"])
    }

    // I3 review E4: 2FA is not an inferred logout and preserves the owner.
    func testColdStartSecondFactorPreservesThePersistedScheduleOwner() async throws {
        let defaults = makeDefaults()
        let signedIn = FakeMobileAuthTransport()
        signedIn.session = snapshot(accountID: "account-1")
        let first = makeCoordinator(defaults: defaults, transports: [signedIn])
        first.activateAccountSurface()
        _ = try await first.bootstrap()
        _ = try first.selectInstance(id: instance.id)

        let owed = FakeMobileAuthTransport()
        owed.secondFactor = MobileSecondFactorRequirement(
            email: "account-1@example.com",
            gate: .challenge,
            methods: [.totp]
        )
        var detachCount = 0
        let relaunched = makeCoordinator(
            defaults: defaults,
            transports: [owed],
            onDetachActiveOwner: {
                detachCount += 1
                return true
            }
        )
        relaunched.activateAccountSurface()

        let state = try await relaunched.bootstrap()
        guard case .twoFactorRequired = state else {
            return XCTFail("Expected two-factor state")
        }
        XCTAssertEqual(detachCount, 0)
    }

    // I3 review E5: explicit logout detaches the ledger owner without snapshot or selection.
    func testExplicitLogoutDetachesEvenWithoutSnapshotOrSelection() async throws {
        let cleanupStarted = expectation(description: "push cleanup started")
        let releaseCleanup = expectation(description: "release push cleanup")
        var detachCount = 0
        let coordinator = makeCoordinator(
            defaults: makeDefaults(),
            transports: [FakeMobileAuthTransport(), FakeMobileAuthTransport()],
            onDetachActiveOwner: {
                detachCount += 1
                return true
            },
            onPreparePushLogout: { _ in
                cleanupStarted.fulfill()
                await self.fulfillment(of: [releaseCleanup], timeout: 30)
            }
        )
        coordinator.activateAccountSurface()

        let logout = Task { try await coordinator.logout() }
        await fulfillment(of: [cleanupStarted], timeout: 30)
        XCTAssertEqual(detachCount, 1)
        releaseCleanup.fulfill()
        let state = try await logout.value
        XCTAssertEqual(state, .signedOut)
    }

    func testConfirmedListedOriginStaysUnconfirmedOnColdRestoreUntilControlPlaneAnswers() async throws {
        let defaults = makeDefaults()
        let initial = FakeMobileAuthTransport()
        initial.session = snapshot(accountID: "account-1")
        let first = makeCoordinator(defaults: defaults, transports: [initial, FakeMobileAuthTransport()])
        first.activateAccountSurface()
        _ = try await first.bootstrap()
        _ = try first.selectInstance(id: "instance-1")
        let selectedURL = try XCTUnwrap(first.selectedInstance?.url)
        let expectedOrigin = try XCTUnwrap(WebOrigin(url: selectedURL)).serialized

        // Cold relaunch restoring the cached snapshot from disk: `confirmedListedOrigin`
        // MUST stay `.unconfirmed` until avibe.bot answers in this process.
        let refreshTransport = FakeMobileAuthTransport()
        refreshTransport.session = snapshot(accountID: "account-1")
        var observedDuringAuthEvent: DeviceListedOrigin?
        var observedDuringConfirmedLogout: DeviceListedOrigin?
        var observedDuringConfirmedPushCleanup: DeviceListedOrigin?
        var relaunchedRef: MobileSessionCoordinator?
        let relaunched = makeCoordinator(
            defaults: defaults,
            transports: [refreshTransport, FakeMobileAuthTransport(), FakeMobileAuthTransport()],
            onHealthAccountEvent: { event in
                switch event {
                case .authenticated:
                    observedDuringAuthEvent = relaunchedRef?.confirmedListedOrigin(
                        accountID: "account-1", instanceID: "instance-1"
                    )
                case .signedOut(explicit: true):
                    observedDuringConfirmedLogout = relaunchedRef?.confirmedListedOrigin(
                        accountID: "account-1", instanceID: "instance-1"
                    )
                default:
                    break
                }
            },
            onPreparePushLogout: { _ in
                observedDuringConfirmedPushCleanup = relaunchedRef?.confirmedListedOrigin(
                    accountID: "account-1", instanceID: "instance-1"
                )
            }
        )
        relaunchedRef = relaunched
        XCTAssertNotNil(relaunched.restoreLastGoodSession())
        XCTAssertEqual(relaunched.currentInstances.first?.id, "instance-1")
        XCTAssertEqual(
            relaunched.confirmedListedOrigin(accountID: "account-1", instanceID: "instance-1"),
            .unconfirmed,
            "a cached cold-start snapshot must never confirm a listed origin"
        )

        // Once avibe.bot answers `refresh()`, the confirmed origin is available
        // synchronously inside `onHealthAccountEvent(.authenticated)` and after.
        _ = try await relaunched.refresh()
        XCTAssertEqual(observedDuringAuthEvent, .confirmed(expectedOrigin))
        XCTAssertEqual(
            relaunched.confirmedListedOrigin(accountID: "account-1", instanceID: "instance-1"),
            .confirmed(expectedOrigin)
        )
        XCTAssertEqual(
            relaunched.confirmedListedOrigin(accountID: "account-1", instanceID: "missing-instance"),
            .confirmedAbsent
        )
        XCTAssertEqual(
            relaunched.confirmedListedOrigin(accountID: "other-account", instanceID: "instance-1"),
            .confirmedAbsent
        )

        // Explicit logout after an in-process confirmed session keeps the
        // confirmed origin available during teardown (including `.pushLogout(_, resetting: true)`,
        // where `deviceLink.signedOut()`'s async `withdrawPending()` runs),
        // then returns `.unconfirmed` once logout finishes.
        _ = try await relaunched.logout()
        XCTAssertEqual(observedDuringConfirmedLogout, .confirmed(expectedOrigin))
        XCTAssertEqual(observedDuringConfirmedPushCleanup, .confirmed(expectedOrigin))
        XCTAssertEqual(
            relaunched.confirmedListedOrigin(accountID: "account-1", instanceID: "instance-1"),
            .unconfirmed
        )

        // Explicit logout of an UNCONFIRMED cold-restored snapshot stays `.unconfirmed` throughout.
        let defaults2 = makeDefaults()
        let seedTransport = FakeMobileAuthTransport()
        seedTransport.session = snapshot(accountID: "account-1")
        let seeded = makeCoordinator(defaults: defaults2, transports: [seedTransport, FakeMobileAuthTransport()])
        seeded.activateAccountSurface()
        _ = try await seeded.bootstrap()
        _ = try seeded.selectInstance(id: "instance-1")

        var observedDuringUnconfirmedLogout: DeviceListedOrigin?
        var observedDuringUnconfirmedPushCleanup: DeviceListedOrigin?
        var unconfirmedRef: MobileSessionCoordinator?
        let unconfirmed = makeCoordinator(
            defaults: defaults2,
            transports: [FakeMobileAuthTransport(), FakeMobileAuthTransport(), FakeMobileAuthTransport()],
            onHealthAccountEvent: { event in
                if case .signedOut(explicit: true) = event {
                    observedDuringUnconfirmedLogout = unconfirmedRef?.confirmedListedOrigin(
                        accountID: "account-1", instanceID: "instance-1"
                    )
                }
            },
            onPreparePushLogout: { _ in
                observedDuringUnconfirmedPushCleanup = unconfirmedRef?.confirmedListedOrigin(
                    accountID: "account-1", instanceID: "instance-1"
                )
            }
        )
        unconfirmedRef = unconfirmed
        XCTAssertNotNil(unconfirmed.restoreLastGoodSession())
        _ = try await unconfirmed.logout()
        XCTAssertEqual(observedDuringUnconfirmedLogout, .unconfirmed)
        XCTAssertEqual(observedDuringUnconfirmedPushCleanup, .unconfirmed)
        XCTAssertEqual(
            unconfirmed.confirmedListedOrigin(accountID: "account-1", instanceID: "instance-1"),
            .unconfirmed
        )
    }

    private func makeDefaults() -> UserDefaults {
        let suite = "MobileOnboardingTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        addTeardownBlock {
            defaults.removePersistentDomain(forName: suite)
        }
        return defaults
    }

    private func makeCoordinator(
        defaults: UserDefaults,
        websiteDataStore: AccountWebsiteDataStore? = nil,
        transports: [FakeMobileAuthTransport],
        cookieJar: FakeSessionCookieJar? = nil,
        readStoreCookies: (@MainActor (WKWebsiteDataStore) async -> [HTTPCookie]?)? = nil,
        passkeyAuthenticator: MobilePasskeyAuthenticating? = nil,
        webAuthenticator: MobileWebAuthenticating? = nil,
        appleAuthorizer: MobileAppleAuthorizing? = nil,
        onCreateTransport: @escaping () -> Void = {},
        onOpen: @escaping (MobileRuntimeContext) -> Void = { _ in },
        onPrepareAccountTransition: @escaping () -> [
            WebsiteDataStoreReleaseBarrier
        ] = { [] },
        onDetachActiveOwner: @escaping @MainActor () -> Bool = { true },
        onDetachActiveOwnerForAuthenticatedAccount: @escaping @MainActor (String) -> Bool = { _ in true },
        onAuthenticatedAccount: @escaping @MainActor (String) -> Bool = { _ in true },
        onHealthAccountEvent: @escaping @MainActor (HealthAccountEvent) -> Void = { _ in },
        onPreparePushLogout: @escaping @MainActor (PushRevokeReason) async -> Void = { _ in },
        onReconcileInstancePush: @escaping @MainActor (Set<String>, String) async -> Void = { _, _ in },
        now: @escaping () -> Date = Date.init
    ) -> MobileSessionCoordinator {
        var queue = transports
        let accountStore = websiteDataStore ?? makeAccountStore(defaults: defaults)
        let jar = cookieJar ?? FakeSessionCookieJar()
        return MobileSessionCoordinator(
            defaults: defaults,
            controlPlane: MobileControlPlaneConfiguration(
                testBaseURL: URL(string: "http://127.0.0.1:43127")!
            ),
            websiteDataStore: accountStore,
            transportFactory: { _, _, identifier in
                precondition(!queue.isEmpty)
                onCreateTransport()
                let transport = queue.removeFirst()
                transport.storeIdentifier = identifier
                transport.cookieJar = jar
                return transport
            },
            // The jar stands in for WebKit's cookie stores: what the current store holds.
            readStoreCookies: readStoreCookies ?? { _ in jar.cookies[accountStore.identifier] ?? [] },
            passkeyAuthenticator: passkeyAuthenticator ?? FakePasskeyAuthenticator(),
            webAuthenticator: webAuthenticator ?? FakeWebAuthenticator(),
            appleAuthorizer: appleAuthorizer ?? FakeAppleAuthorizer(),
            onOpenRuntime: onOpen,
            onPrepareAccountTransition: onPrepareAccountTransition,
            onDetachActiveOwner: onDetachActiveOwner,
            onDetachActiveOwnerForAuthenticatedAccount: onDetachActiveOwnerForAuthenticatedAccount,
            onAuthenticatedAccount: onAuthenticatedAccount,
            onHealthAccountEvent: onHealthAccountEvent,
            onPreparePushLogout: onPreparePushLogout,
            onReconcileInstancePush: onReconcileInstancePush,
            now: now
        )
    }

    private func makeAccountStore(
        defaults: UserDefaults
    ) -> AccountWebsiteDataStore {
        let registry = FakeNamedDataStoreRegistry()
        return AccountWebsiteDataStore(
            defaults: defaults,
            operations: registry.operations
        )
    }

    private func descendantWebViews(in view: UIView) -> [WKWebView] {
        let direct = view.subviews.compactMap { $0 as? WKWebView }
        return direct + view.subviews.flatMap(descendantWebViews(in:))
    }

    private func present(
        _ controller: UIViewController,
        size: CGSize
    ) throws -> (UIWindow, WKWebView) {
        let window = UIWindow(
            frame: CGRect(origin: .zero, size: size)
        )
        window.rootViewController = controller
        window.makeKeyAndVisible()
        controller.beginAppearanceTransition(true, animated: false)
        controller.endAppearanceTransition()
        controller.view.frame = window.bounds
        controller.view.layoutIfNeeded()
        let webView = try XCTUnwrap(
            controller.view.subviews.compactMap { $0 as? WKWebView }.first
        )
        return (window, webView)
    }

    private func replaceText(
        _ text: String,
        in webView: WKWebView,
        selector: String
    ) async throws -> Bool {
        let result = try await webView.callAsyncJavaScript(
            """
            const input = document.querySelector(selector);
            if (!(input instanceof HTMLInputElement)) return false;
            input.focus();
            // WebKit emits the editing events React observes for keyboard input.
            return document.execCommand("insertText", false, text)
              && input.value === text;
            """,
            arguments: [
                "selector": selector,
                "text": text,
            ],
            in: nil,
            contentWorld: .page
        )
        return result as? Bool == true
    }

    /// Waits for the page's own state. The web content process and the
    /// document are waited for first, on WebKit's bound (`WebKitReadiness`),
    /// so the five seconds left are the page's alone. Each evaluation is
    /// bounded too, within one `webContentLaunch` for the whole check: a
    /// script WebKit never answers ends the test with that, not with the
    /// execution allowance.
    private func waitForJavaScriptValue(
        in webView: WKWebView,
        file: StaticString = #filePath,
        line: UInt = #line,
        script: () -> String
    ) async throws -> Bool {
        try await WebKitReadiness.waitForDocument(
            in: webView,
            file: file,
            line: line
        )
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: WebKitReadiness.webContentLaunch)
        for _ in 0..<50 {
            let source = script()
            let answer: Result<Bool, Error>
            do {
                answer = try await WebKitReadiness.withinLaunch(
                    budget: clock.now.duration(to: deadline),
                    onTimeout: WebKitReadiness.WebKitSilent(
                        message: "WebKit did not answer the page-state script within \(WebKitReadiness.webContentLaunch)"
                    )
                ) { done in
                    webView.evaluateJavaScript(source) { value, error in
                        if let error {
                            done(.failure(error))
                        } else {
                            done(.success(value as? Bool == true))
                        }
                    }
                }
            } catch {
                throw recordThrown("The page-state script was not answered", error, file: file, line: line)
            }
            if try answer.get() {
                return true
            }
            try await Task.sleep(for: .milliseconds(100))
        }
        return false
    }
}

@MainActor
private final class WebViewLoadProbe: NSObject, WKNavigationDelegate {
    private var continuation: CheckedContinuation<Void, Error>?
    private var result: Result<Void, Error>?

    func waitForLoad() async throws {
        if let result {
            return try result.get()
        }
        return try await withCheckedThrowingContinuation {
            continuation = $0
        }
    }

    func webView(
        _ webView: WKWebView,
        didFinish navigation: WKNavigation?
    ) {
        finish(.success(()))
    }

    func webView(
        _ webView: WKWebView,
        didFail navigation: WKNavigation?,
        withError error: Error
    ) {
        finish(.failure(error))
    }

    func webView(
        _ webView: WKWebView,
        didFailProvisionalNavigation navigation: WKNavigation?,
        withError error: Error
    ) {
        finish(.failure(error))
    }

    private func finish(_ result: Result<Void, Error>) {
        guard self.result == nil else {
            return
        }
        self.result = result
        continuation?.resume(with: result)
        continuation = nil
    }
}

@MainActor
private final class FakeNamedDataStoreRegistry {
    var identifiers = Set<UUID>()
    var failingIdentifiers = Set<UUID>()
    /// Stores whose removal reports success while their directory stays (or
    /// comes straight back), as WebKit's do while their session closes.
    var returningIdentifiers = Set<UUID>()
    var removalAttempts: [UUID] = []
    /// Stores whose removal WebKit does not answer until `answerRemoval`,
    /// as WebKit does while the store's web process has not exited.
    var unansweredRemovals = Set<UUID>()
    private var waitingRemovals: [UUID: [CheckedContinuation<Void, Never>]] = [:]
    var beforeRemoval: ((UUID) -> Void)?

    func answerRemoval(of identifier: UUID) {
        unansweredRemovals.remove(identifier)
        for waiting in waitingRemovals.removeValue(forKey: identifier) ?? [] {
            waiting.resume()
        }
    }

    /// Until a removal of `identifier` has been asked for.
    func removalAsked(for identifier: UUID) async throws {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .seconds(5))
        while !removalAttempts.contains(identifier) {
            guard clock.now < deadline else {
                XCTFail("No removal of \(identifier) was asked for")
                throw CancellationError()
            }
            try await Task.sleep(for: .milliseconds(10))
        }
    }
    var listIdentifiersHandler: (() async -> Void)?

    var operations: AccountWebsiteDataStoreOperations {
        AccountWebsiteDataStoreOperations(
            makeDataStore: { [self] identifier in
                identifiers.insert(identifier)
                return .nonPersistent()
            },
            removeIdentifier: { [self] identifier in
                beforeRemoval?(identifier)
                removalAttempts.append(identifier)
                if unansweredRemovals.contains(identifier) {
                    await withCheckedContinuation { continuation in
                        waitingRemovals[identifier, default: []].append(continuation)
                    }
                }
                guard !failingIdentifiers.contains(identifier) else {
                    return NSError(
                        domain: "FakeNamedDataStoreRegistry",
                        code: 1
                    )
                }
                if !returningIdentifiers.contains(identifier) {
                    identifiers.remove(identifier)
                }
                return nil
            },
            listIdentifiers: { [self] in
                await listIdentifiersHandler?()
                return identifiers
            }
        )
    }
}

@MainActor
private final class NavigationCallbackProbe: NSObject, WKNavigationDelegate {
    let started = XCTestExpectation(description: "child navigation started")
    private(set) var callbackCount = 0

    func webView(
        _ webView: WKWebView,
        didStartProvisionalNavigation navigation: WKNavigation?
    ) {
        callbackCount += 1
        started.fulfill()
    }

    func webView(
        _ webView: WKWebView,
        didCommit navigation: WKNavigation?
    ) {
        callbackCount += 1
    }

    func webView(
        _ webView: WKWebView,
        didFinish navigation: WKNavigation?
    ) {
        callbackCount += 1
    }

    func webView(
        _ webView: WKWebView,
        didFail navigation: WKNavigation?,
        withError error: Error
    ) {
        callbackCount += 1
    }

    func webView(
        _ webView: WKWebView,
        didFailProvisionalNavigation navigation: WKNavigation?,
        withError error: Error
    ) {
        callbackCount += 1
    }
}

/// The popup test's steps, each printed when it ends as
/// `[popup-test] step=<name> elapsed=<s>` (seconds since the test began), so
/// a run that stalls shows the last step that ended and how long it took.
/// `run` bounds a step that has no bound of its own.
@MainActor
private final class PopupTestSteps {
    struct Silent: Error, CustomStringConvertible {
        let step: String
        let budget: Duration
        var description: String { "popup test step \(step) did not end within \(budget)" }
    }

    private let clock = ContinuousClock()
    private let started: ContinuousClock.Instant

    init() {
        started = clock.now
    }

    private var elapsed: String {
        let components = started.duration(to: clock.now).components
        let seconds = Double(components.seconds) + Double(components.attoseconds) / 1e18
        return String(format: "%.1f", seconds)
    }

    func ended(_ step: String, _ outcome: String = "") {
        print("[popup-test] step=\(step) elapsed=\(elapsed)\(outcome.isEmpty ? "" : " \(outcome)")")
    }

    /// A step with a bound of its own (`WebKitReadiness`): printed when it
    /// returns or throws.
    func bounded<Value>(
        _ step: String,
        _ operation: () async throws -> Value
    ) async throws -> Value {
        do {
            let value = try await operation()
            ended(step)
            return value
        } catch {
            ended(step, "threw")
            throw error
        }
    }

    /// `operation` within `budget`; past it, a failure naming the step and
    /// the elapsed time ends the test.
    func run(
        _ step: String,
        budget: Duration = WebKitReadiness.webContentLaunch,
        file: StaticString = #filePath,
        line: UInt = #line,
        _ operation: @escaping @MainActor () async throws -> Void
    ) async throws {
        let result: Result<Void, Error>
        do {
            result = try await WebKitReadiness.withinLaunch(
                budget: budget,
                onTimeout: Silent(step: step, budget: budget)
            ) { done in
                Task { @MainActor in
                    do {
                        try await operation()
                        done(.success(()))
                    } catch {
                        done(.failure(error))
                    }
                }
            }
        } catch {
            ended(step, "silent past \(budget)")
            throw recordThrown("step=\(step) elapsed=\(elapsed)", error, file: file, line: line)
        }
        if case .failure = result {
            ended(step, "threw")
        } else {
            ended(step)
        }
        try result.get()
    }
}

/// TEMPORARY, with the 600 s budget of the popup test's first document wait.
/// Past `webContentLaunch` (120 s) of that wait, and again when a slow wait
/// ends, records what each clock last did (`ClockBeats`) and WebKit's view
/// of the page in two places:
/// - a printed `[popup-test] slow-wait ...` line behind the `[gate-notice] `
///   marker, which `method_gate collect` turns into a notice on the shard
///   job. A passing shard uploads neither its log nor its result bundle,
///   and the console replay of the log is cut off after 2 s.
/// - an attachment kept even when the test passes, which a failed shard's
///   uploaded result bundle carries.
@MainActor
private final class PopupSlowWait {
    private weak var test: XCTestCase?
    private weak var page: WKWebView?
    private let started = ContinuousClock.now
    private var bound: WebKitReadiness.WallClockBound?
    private var fired = false

    init(test: XCTestCase, page: WKWebView?) {
        self.test = test
        self.page = page
        ClockBeats.start()
        bound = WebKitReadiness.WallClockBound(after: WebKitReadiness.webContentLaunch) { [weak self] in
            self?.fired = true
            self?.record("still waiting")
        }
    }

    /// The wait returned; a slow one records the clocks once more.
    func finish() {
        cancel()
        if fired {
            record("ended")
        }
    }

    func cancel() {
        bound?.cancel()
        bound = nil
    }

    private func record(_ stage: String) {
        let line = "[popup-test] slow-wait \(stage): "
            + ClockBeats.summary(since: started, page: page)
        print("\n[gate-notice] \(line)")
        let attachment = XCTAttachment(string: line)
        attachment.name = "popup-test slow-wait \(stage)"
        attachment.lifetime = .keepAlways
        test?.add(attachment)
    }
}

private final class WeakObjectReference<Value: AnyObject> {
    weak var value: Value?

    init(_ value: Value?) {
        self.value = value
    }
}

/// A fake transport call that stays in flight until `release()`.
@MainActor
private final class HeldCall {
    private var held = false
    private var released = false
    private var continuation: CheckedContinuation<Void, Never>?

    func wait() async {
        held = true
        guard !released else {
            return
        }
        await withCheckedContinuation { continuation = $0 }
    }

    func waitUntilHeld() async throws {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .seconds(10))
        while !held {
            guard clock.now < deadline else {
                throw MobileAccountError.network
            }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
    }

    func release() {
        released = true
        continuation?.resume()
        continuation = nil
    }
}

/// WebKit's cookie stores, by store identifier, as far as the sign-in guard reads them.
@MainActor
private final class FakeSessionCookieJar {
    var cookies: [UUID: [HTTPCookie]] = [:]

    /// avibe.bot's session as the control plane's `Set-Cookie` leaves it (values are fixtures).
    static let session: [HTTPCookie] = [
        ("avibe_session", "fixture-session"), ("sb-fixture-auth-token", "fixture-supabase"),
    ].compactMap { cookie in
        HTTPCookie(properties: [.name: cookie.0, .value: cookie.1, .domain: "127.0.0.1", .path: "/"])
    }
}

@MainActor
private final class FakeMobileAuthTransport: MobileAuthTransporting {
    /// Set by the coordinator's factory: the store this transport was made on.
    var storeIdentifier = UUID()
    var cookieJar: FakeSessionCookieJar?
    /// Whether a sign-in this transport answers leaves avibe.bot's session in its own store, as the
    /// control plane's `Set-Cookie` does.
    var writesSessionCookies = true
    var session: MobileSessionSnapshot?
    /// When set, the session read answers `403 two_factor_required`.
    var secondFactor: MobileSecondFactorRequirement?
    var passkeyChallengeHandler: () async throws -> MobilePasskeyChallenge = {
        throw MobileAccountError.passkeyUnavailable
    }
    var verifySecondFactorHandler: (
        MobileSecondFactorProof
    ) async throws -> MobileSessionDiscovery = { _ in
        throw MobileAccountError.secondFactorInvalid
    }
    private(set) var proofs: [MobileSecondFactorProof] = []
    var signInWithPasswordHandler: (
        String,
        String
    ) async throws -> MobilePasswordSignInDiscovery = { _, _ in
        throw MobileAccountError.invalidCredentials
    }
    private(set) var passwordAttempts: [(email: String, password: String)] = []
    var fetchSessionError: Error?
    var fetchSessionHandler: (() async throws -> MobileSessionDiscovery?)?
    var logoutError: Error?
    var logoutHandler: () async throws -> Void = {}
    var pushManagementHandler: (
        PushManagementRequest
    ) async throws -> PushManagementResponse = { _ in
        PushManagementResponse(statusCode: 200, body: [:])
    }
    var requestOTPHandler: (String) async throws -> Int = { _ in 60 }
    var verifyOTPAccountCreated = false
    var verifyOTPHandler: (
        String,
        String
    ) async throws -> MobileSessionSnapshot = { _, _ in
        throw MobileAccountError.signedOut
    }
    private(set) var cancelled = false
    private(set) var invalidated = false
    var onInvalidate: () -> Void = {}
    var providerStartHandler: (
        MobileSignInProvider, String, String
    ) async throws -> MobileProviderStart = { provider, _, _ in
        provider == .apple
            ? .apple(transactionID: "transaction-1", nonce: "server-nonce")
            : .browser(
                transactionID: "transaction-1",
                url: URL(string: "http://127.0.0.1:43127/api/mobile/auth/browser?launch=LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLA")!
            )
    }
    private(set) var providerStarts: [(provider: MobileSignInProvider, challenge: String, state: String)] = []
    var providerExchangeHandler: (
        String, String, String
    ) async throws -> MobileProviderExchange = { _, _, _ in
        throw MobileAccountError.invalidOrExpired
    }
    private(set) var providerExchanges: [(transactionID: String, code: String, verifier: String)] = []
    var appleExchangeHandler: (
        String, String, String, String
    ) async throws -> MobileProviderExchange = { _, _, _, _ in
        throw MobileAccountError.invalidOrExpired
    }
    private(set) var appleExchanges: [
        (transactionID: String, identityToken: String, authorizationCode: String, verifier: String)
    ] = []
    var primaryPasskeyStartHandler: () async throws -> MobilePrimaryPasskeyStart = {
        throw MobileAccountError.providerUnavailable
    }
    var primaryPasskeyVerifyHandler: (
        String, [String: Any]
    ) async throws -> Void = { _, _ in
        throw MobileAccountError.passkeyRejected
    }
    private(set) var primaryPasskeyVerifications: [(flow: String, response: [String: Any])] = []
    private(set) var primaryPasskeyCancellations: [String] = []

    func requestOTP(email: String) async throws -> Int {
        try await requestOTPHandler(email)
    }

    /// The session cookies an answered sign-in leaves in this transport's store.
    private func signedIn<Answer>(_ answer: Answer) -> Answer {
        if writesSessionCookies {
            cookieJar?.cookies[storeIdentifier] = FakeSessionCookieJar.session
        }
        return answer
    }

    func verifyOTP(
        email: String,
        code: String
    ) async throws -> MobileOTPVerificationDiscovery {
        signedIn(try await answerOTP(email: email, code: code))
    }

    private func answerOTP(
        email: String,
        code: String
    ) async throws -> MobileOTPVerificationDiscovery {
        if let secondFactor {
            return MobileOTPVerificationDiscovery(
                discovery: .secondFactorRequired(secondFactor),
                accountCreated: verifyOTPAccountCreated
            )
        }
        if let session {
            return MobileOTPVerificationDiscovery(
                discovery: .signedIn(session),
                accountCreated: verifyOTPAccountCreated
            )
        }
        return MobileOTPVerificationDiscovery(
            discovery: .signedIn(try await verifyOTPHandler(email, code)),
            accountCreated: verifyOTPAccountCreated
        )
    }

    func signInWithPassword(
        email: String,
        password: String
    ) async throws -> MobilePasswordSignInDiscovery {
        passwordAttempts.append((email, password))
        return signedIn(try await signInWithPasswordHandler(email, password))
    }

    func fetchSession() async throws -> MobileSessionDiscovery? {
        if let fetchSessionHandler {
            return try await fetchSessionHandler()
        }
        if let fetchSessionError {
            throw fetchSessionError
        }
        if let secondFactor {
            return .secondFactorRequired(secondFactor)
        }
        return session.map(MobileSessionDiscovery.signedIn)
    }

    func passkeyChallenge() async throws -> MobilePasskeyChallenge {
        try await passkeyChallengeHandler()
    }

    func verifySecondFactor(
        _ proof: MobileSecondFactorProof
    ) async throws -> MobileSessionDiscovery {
        proofs.append(proof)
        return signedIn(try await verifySecondFactorHandler(proof))
    }

    var advertised: [MobileSignInProvider]? = []
    var passkeyAdvertised = false
    var advertisedDelay: UInt64 = 0

    func signInMethods() async -> MobileSignInMethods? {
        if advertisedDelay > 0 {
            try? await Task.sleep(nanoseconds: advertisedDelay)
        }
        return advertised.map { MobileSignInMethods(providers: $0, passkey: passkeyAdvertised) }
    }

    func providerStart(
        provider: MobileSignInProvider,
        challenge: String,
        state: String
    ) async throws -> MobileProviderStart {
        providerStarts.append((provider, challenge, state))
        return try await providerStartHandler(provider, challenge, state)
    }

    func providerExchange(
        transactionID: String,
        code: String,
        verifier: String
    ) async throws -> MobileProviderExchange {
        providerExchanges.append((transactionID, code, verifier))
        return signedIn(try await providerExchangeHandler(transactionID, code, verifier))
    }

    func appleExchange(
        transactionID: String,
        identityToken: String,
        authorizationCode: String,
        verifier: String
    ) async throws -> MobileProviderExchange {
        appleExchanges.append((transactionID, identityToken, authorizationCode, verifier))
        return signedIn(try await appleExchangeHandler(transactionID, identityToken, authorizationCode, verifier))
    }

    func primaryPasskeyStart() async throws -> MobilePrimaryPasskeyStart {
        try await primaryPasskeyStartHandler()
    }

    func primaryPasskeyVerify(
        flow: String,
        response: [String: Any]
    ) async throws {
        primaryPasskeyVerifications.append((flow, response))
        try await primaryPasskeyVerifyHandler(flow, response)
        _ = signedIn(())
    }

    func primaryPasskeyCancel(flow: String) async {
        primaryPasskeyCancellations.append(flow)
    }

    func logout() async throws {
        try await logoutHandler()
        if let logoutError {
            throw logoutError
        }
    }

    func pushManagementRequest(
        _ request: PushManagementRequest
    ) async throws -> PushManagementResponse {
        try await pushManagementHandler(request)
    }

    func cancelAll() async {
        cancelled = true
    }

    func invalidate() -> WebsiteDataStoreReleaseBarrier? {
        invalidated = true
        onInvalidate()
        return nil
    }
}

@MainActor
private final class FakePasskeyAuthenticator: MobilePasskeyAuthenticating {
    var result: Result<MobilePasskeyAssertion, MobileAccountError> = .failure(
        .passkeyCancelled
    )
    /// When set, answers instead of `result` (a sheet held open).
    var handler: ((MobilePasskeyRequest) async throws -> MobilePasskeyAssertion)?
    private(set) var requests: [MobilePasskeyRequest] = []

    func assert(
        _ request: MobilePasskeyRequest,
        presentationAnchor: ASPresentationAnchor
    ) async throws -> MobilePasskeyAssertion {
        requests.append(request)
        if let handler {
            return try await handler(request)
        }
        return try result.get()
    }
}

private func passkeyAssertion() -> MobilePasskeyAssertion {
    MobilePasskeyAssertion(
        credentialID: Data("cred-1".utf8),
        clientDataJSON: Data("{}".utf8),
        authenticatorData: Data([1]),
        signature: Data([2]),
        userHandle: Data("account-1".utf8)
    )
}

/// avibe.bot accepted the passkey (its cookies are in the store) but the session read after it
/// failed (both reads the attempt makes).
@MainActor
private func acceptPasskeyButFailTheSessionRead(_ transport: FakeMobileAuthTransport) {
    transport.primaryPasskeyVerifyHandler = { _, _ in }
    transport.fetchSessionError = MobileAccountError.network
}

@MainActor
private func letTheSessionReadSucceed(_ transport: FakeMobileAuthTransport, _ session: MobileSessionSnapshot) {
    transport.fetchSessionError = nil
    transport.session = session
}

private extension MobileSecondFactorProof {
    var codeProof: (MobileSecondFactorCodeMethod, String)? {
        guard case .code(let method, let code) = self else {
            return nil
        }
        return (method, code)
    }

    var passkeyProof: (token: String, response: [String: Any])? {
        guard case .passkey(let token, let response) = self else {
            return nil
        }
        return (token, response)
    }
}

private extension Result where Success == NativeBridgeRequest, Failure == NativeBridgeError {
    var success: NativeBridgeRequest? {
        guard case .success(let value) = self else {
            return nil
        }
        return value
    }
}

@MainActor
private final class QuietPushNotificationCenter: PushNotificationCentering {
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
private final class FakeWebAuthenticator: MobileWebAuthenticating {
    var handler: (URL, String, String) async throws -> URL = { _, _, _ in
        throw MobileAccountError.providerCancelled
    }
    var onCancel: () -> Void = {}
    private(set) var opened: [URL] = []
    private(set) var cancels = 0

    func authenticate(
        url: URL,
        callbackHost: String,
        callbackPath: String,
        presentationAnchor: ASPresentationAnchor
    ) async throws -> URL {
        opened.append(url)
        return try await handler(url, callbackHost, callbackPath)
    }

    func cancel() {
        cancels += 1
        onCancel()
    }
}

@MainActor
private final class FakeAppleAuthorizer: MobileAppleAuthorizing {
    var handler: (String, String) async throws -> MobileAppleCredential = { _, _ in
        throw MobileAccountError.providerCancelled
    }
    private(set) var cancels = 0

    func authorize(
        nonce: String,
        state: String,
        presentationAnchor: ASPresentationAnchor
    ) async throws -> MobileAppleCredential {
        try await handler(nonce, state)
    }

    func cancel() {
        cancels += 1
    }
}
