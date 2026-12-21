import Darwin
import Foundation
import XCTest

private struct Request: Decodable {
    let action: String
    let target: String?
    let text: String?
    let direction: String?
}

private enum SwipeDirection: String {
    case up, down, left, right

    func perform(on element: XCUIElement) {
        switch self {
        case .up: element.swipeUp()
        case .down: element.swipeDown()
        case .left: element.swipeLeft()
        case .right: element.swipeRight()
        }
    }
}

private struct Reply: Encodable {
    let ok: Bool
    let ready: Bool
    let visible: [String]
    let error: String?
    var check: [String: String]? = nil
}

private enum ChannelError: Error {
    case invalidConfiguration
    case socketFailure
    case oversizedMessage
}

private struct Channel {
    let socket: Int32

    init(port: UInt16) throws {
        socket = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        guard socket >= 0 else { throw ChannelError.socketFailure }

        var suppressSignal: Int32 = 1
        setsockopt(socket, SOL_SOCKET, SO_NOSIGPIPE, &suppressSignal,
                   socklen_t(MemoryLayout.size(ofValue: suppressSignal)))
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = port.bigEndian
        address.sin_addr = in_addr(s_addr: INADDR_LOOPBACK.bigEndian)
        let result = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(socket, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard result == 0 else {
            Darwin.close(socket)
            throw ChannelError.socketFailure
        }
    }

    func send(_ data: Data) throws {
        var line = data
        line.append(0x0A)
        try line.withUnsafeBytes { bytes in
            guard let base = bytes.baseAddress else { throw ChannelError.socketFailure }
            var offset = 0
            while offset < bytes.count {
                let written = Darwin.write(socket, base.advanced(by: offset), bytes.count - offset)
                guard written > 0 else { throw ChannelError.socketFailure }
                offset += written
            }
        }
    }

    func read() throws -> Data? {
        var line = Data()
        while line.count < 16384 {
            var byte: UInt8 = 0
            let count = Darwin.read(socket, &byte, 1)
            if count == 0 { return nil }
            guard count > 0 else { throw ChannelError.socketFailure }
            if byte == 0x0A { return line }
            line.append(byte)
        }
        throw ChannelError.oversizedMessage
    }
}

final class BridgeTests: XCTestCase {
    private var recordedIssue = false

    override func record(_ issue: XCTIssue) {
        recordedIssue = true
        super.record(issue)
    }

    func testServe() throws {
        let environment = ProcessInfo.processInfo.environment
        guard let bundle = environment["APPLOOP_XCUI_BUNDLE"],
              let token = environment["APPLOOP_XCUI_TOKEN"],
              let portString = environment["APPLOOP_XCUI_PORT"],
              let port = UInt16(portString) else {
            throw ChannelError.invalidConfiguration
        }

        continueAfterFailure = true
        let app = XCUIApplication(bundleIdentifier: bundle)
        let channel = try Channel(port: port)
        defer { Darwin.close(channel.socket) }
        try channel.send(Data(token.utf8))

        while let data = try channel.read() {
            let command = try JSONDecoder().decode(Request.self, from: data)
            if command.action == "close" { return }
            let reply = perform(command, in: app)
            try channel.send(JSONEncoder().encode(reply))
        }
    }

    private func perform(_ request: Request, in app: XCUIApplication) -> Reply {
        guard app.state == .runningForeground else {
            return Reply(ok: false, ready: false, visible: [], error: "Target app is not in the foreground.")
        }
        switch request.action {
        case "hittable":
            guard let identifier = request.target, !identifier.isEmpty else {
                return Reply(ok: false, ready: true, visible: [], error: "Missing accessibility identifier.")
            }
            return Reply(ok: true, ready: true, visible: [], error: nil,
                         check: ["reason": hitCheck(identifier: identifier, in: app)])
        case "tap":
            guard let identifier = request.target else {
                return Reply(ok: false, ready: true, visible: [], error: "Missing accessibility identifier.")
            }
            let element = app.descendants(matching: .any).matching(identifier: identifier).firstMatch
            guard element.exists, element.isHittable, element.identifier == identifier else {
                return Reply(ok: false, ready: true, visible: [], error: "Target element is not tappable.")
            }
            element.tap()
        case "typeText", "swipe":
            return performInput(request, in: app)
        case "snapshot":
            break
        default:
            return Reply(ok: false, ready: true, visible: [], error: "Unsupported action.")
        }
        let appFrame = app.frame
        let visible = app.descendants(matching: .any).allElementsBoundByAccessibilityElement
            .filter { !$0.frame.isEmpty && appFrame.intersects($0.frame) }
            .map(\.identifier)
            .filter { !$0.isEmpty }
        return Reply(ok: true, ready: true, visible: Array(Set(visible)).sorted(), error: nil)
    }

    private func performInput(_ request: Request, in app: XCUIApplication) -> Reply {
        recordedIssue = false
        guard let identifier = request.target, !identifier.isEmpty else {
            return Reply(ok: false, ready: true, visible: [], error: "Missing accessibility identifier.")
        }
        let elements = app.descendants(matching: .any).matching(identifier: identifier)
            .allElementsBoundByAccessibilityElement.filter { $0.identifier == identifier }
        guard elements.count == 1, let element = elements.first,
              element.isEnabled, element.isHittable, !recordedIssue else {
            return Reply(ok: false, ready: true, visible: [], error: "Target element is not uniquely actionable.")
        }

        if request.action == "typeText" {
            guard let text = request.text, !text.isEmpty, text.unicodeScalars.count <= 256,
                  text.rangeOfCharacter(from: .controlCharacters.union(.newlines)) == nil,
                  [.textField, .textView, .searchField].contains(element.elementType), !recordedIssue else {
                return Reply(ok: false, ready: true, visible: [], error: "Expected text and a nonsecure text control.")
            }
            element.tap()
            if !recordedIssue, app.state == .runningForeground {
                element.typeText(text)
            } else {
                return Reply(ok: false, ready: false, visible: [], error: "Could not focus the text control.")
            }
        } else {
            guard let direction = request.direction.flatMap(SwipeDirection.init(rawValue:)) else {
                return Reply(ok: false, ready: true, visible: [], error: "Invalid swipe direction.")
            }
            direction.perform(on: element)
        }

        return Reply(ok: !recordedIssue, ready: true, visible: [],
                     error: recordedIssue ? "XCTest could not complete the UI action." : nil)
    }

    private func hitCheck(identifier: String, in app: XCUIApplication) -> String {
        let elements = app.descendants(matching: .any).matching(identifier: identifier)
            .allElementsBoundByAccessibilityElement.filter { $0.identifier == identifier }
        guard let element = elements.first else { return "target_not_found" }
        guard elements.count == 1 else { return "ambiguous_target" }
        guard element.isEnabled else { return "control_disabled" }
        return element.isHittable ? "hittable" : "not_hittable"
    }
}
