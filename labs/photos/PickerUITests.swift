import XCTest

final class PickerUITests: XCTestCase {
    func testCancelThenSelectImportedPhoto() {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        app.launch()

        let open = app.buttons["openPhotoPicker"]
        XCTAssertTrue(open.waitForExistence(timeout: 10))

        open.tap()
        let cancel = app.buttons["Cancel"].firstMatch
        XCTAssertTrue(cancel.waitForExistence(timeout: 15), app.debugDescription)
        cancel.tap()
        assertStatus("Cancelled", in: app)

        open.tap()
        XCTAssertTrue(cancel.waitForExistence(timeout: 15), app.debugDescription)
        // The grid orders recent photos first. Target the image itself, because
        // its parent groups all image labels and its center can hit an older asset.
        let photo = app.images.matching(
            NSPredicate(format: "label BEGINSWITH %@ AND label CONTAINS %@", "Photo", ",")
        ).firstMatch
        XCTAssertTrue(photo.waitForExistence(timeout: 20), app.debugDescription)
        photo.tap()
        assertStatus("Selected", in: app)
    }

    private func assertStatus(_ expected: String, in app: XCUIApplication) {
        let status = app.staticTexts["pickerStatus"]
        let updated = XCTNSPredicateExpectation(predicate: NSPredicate(format: "label == %@", expected), object: status)
        XCTAssertEqual(XCTWaiter.wait(for: [updated], timeout: 10), .completed, app.debugDescription)
    }
}
