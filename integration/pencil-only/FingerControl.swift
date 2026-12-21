import XCTest

final class FingerControl: XCTestCase {
    func testNativeFingerDragInProbeAndPencilOnlyCanvas() {
        let app = XCUIApplication()
        app.launch()
        XCTAssertEqual(app.state, .runningForeground)

        let probe = app.descendants(matching: .any)["touchProbe"].firstMatch
        let canvas = app.descendants(matching: .any)["pencilOnlyCanvas"].firstMatch
        for surface in [probe, canvas] {
            guard surface.waitForExistence(timeout: 10), surface.isHittable else {
                XCTFail("Gesture target is unavailable: \(surface)")
                return
            }
            let start = surface.coordinate(withNormalizedOffset: CGVector(dx: 0.25, dy: 0.35))
            let end = surface.coordinate(withNormalizedOffset: CGVector(dx: 0.72, dy: 0.65))
            start.press(forDuration: 0.1, thenDragTo: end)
        }
    }
}
