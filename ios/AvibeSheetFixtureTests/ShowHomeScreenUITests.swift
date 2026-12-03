import XCTest

/// Uses the shipped share panel in a capable native shell. The local
/// HTTPS server owns all test state; ordinary CI skips without an explicit URL.
final class ShowHomeScreenUITests: XCTestCase {
    func testSharePanelShowsTextOnlyHomeScreenGuidance() throws {
        guard let fixtureURL = ProcessInfo.processInfo.environment["AVIBE_FIXTURE_SHOW_HOME_URL"] else {
            throw XCTSkip("Run with the isolated Show Home HTTPS fixture")
        }
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        app.launchEnvironment["AVIBE_FIXTURE_SHOW_HOME_URL"] = fixtureURL
        app.launch()
        defer { app.terminate() }
        // This WebKit runtime exposes HTML buttons as Other in AX; match the
        // real accessible label and tap it (do not invoke JavaScript).
        let share = app.webViews.descendants(matching: .any).matching(NSPredicate(format: "label == %@", "Share")).firstMatch
        let ready = share.waitForExistence(timeout: 30)
        capture(app, "00-product-fixture-ready")
        XCTAssertTrue(ready)
        share.tap()
        let home = app.webViews.descendants(matching: .any).matching(NSPredicate(format: "label == %@", "Add to Home Screen")).firstMatch
        XCTAssertTrue(home.waitForExistence(timeout: 20))
        let instruction = app.webViews.descendants(matching: .any).matching(NSPredicate(
            format: "label == %@", "On the page open in Safari, tap Share → \"Add to Home Screen\"."
        )).firstMatch
        XCTAssertTrue(instruction.waitForExistence(timeout: 20))
        XCTAssertFalse(app.webViews.buttons["Add to Home Screen"].exists)
        XCTAssertFalse(app.webViews.links["Open Show Page"].exists)
        let copy = app.webViews.descendants(matching: .any).matching(NSPredicate(format: "label == %@", "Copy link")).firstMatch
        XCTAssertTrue(copy.exists && copy.isHittable)
        XCTAssertFalse(app.buttons["OpenInSafariButton"].exists)
        XCTAssertEqual(app.state, .runningForeground)
        capture(app, "01-product-share-panel")
    }

    private func capture(_ app: XCUIApplication, _ name: String) {
        let screenshot = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        screenshot.name = name; screenshot.lifetime = .keepAlways; add(screenshot)
        let description = app.debugDescription
        print("SHOW_HOME_TREE \(name)\n\(description)")
        let tree = XCTAttachment(string: description)
        tree.name = name + "-tree"; tree.lifetime = .keepAlways; add(tree)
    }
}
