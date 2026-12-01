import XCTest

/// Uses the shipped share panel, native bridge, and Safari presenter. The local
/// HTTPS server owns all test state; ordinary CI skips without an explicit URL.
final class ShowHomeScreenUITests: XCTestCase {
    func testSharePanelOpensCurrentShowInSafariWithHomeScreenAction() throws {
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
        capture(app, "01-product-share-panel")
        home.tap()
        // Safari's native controls inside the fixture distinguish SFVC from WK or external Safari.
        XCTAssertTrue(app.buttons["OpenInSafariButton"].waitForExistence(timeout: 20))
        XCTAssertTrue(app.webViews.staticTexts["CURRENT PRIVATE SHOW home-fixture"].waitForExistence(timeout: 20))
        XCTAssertTrue(app.webViews.staticTexts["/show/home-fixture/"].exists)
        XCTAssertEqual(app.state, .runningForeground)
        capture(app, "02-current-show-in-app-safari")
        let safariShare = app.buttons["Share"].firstMatch
        XCTAssertTrue(safariShare.exists)
        safariShare.tap()
        let add = app.descendants(matching: .any).matching(NSPredicate(format: "label == %@", "Add to Home Screen")).firstMatch
        for _ in 0..<4 {
            if add.exists && add.isHittable { break }
            let collection = app.collectionViews["activityCollectionView"]
            if collection.waitForExistence(timeout: 5) { collection.swipeUp() }
        }
        XCTAssertTrue(add.exists && add.isHittable)
        capture(app, "03-system-add-to-home-screen")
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
