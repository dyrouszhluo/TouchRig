import CoreGraphics
import Foundation
import XCTest
@testable import PencilPadCore

final class PadProtocolTests: XCTestCase {
    private let fragment = "#token=" + String(repeating: "x", count: 43)

    func testOnlyCanonicalPrivateIPv4AndUnreservedPortsCanPair() {
        for address in ["10.0.0.1:1024", "127.12.0.4:65535", "172.16.0.1:8080",
                        "172.31.255.254:8080", "192.168.1.8:49152"] {
            XCTAssertNotNil(PairingLink("\n http://\(address)/\(fragment) \n"), address)
        }
        for address in ["8.8.8.8:9000", "172.32.0.1:9000", "172.15.0.1:9000", "169.254.0.1:9000",
                        "192.169.1.1:9000", "100.64.1.1:9000", "0.0.0.0:9000", "192.168.1.256:9000",
                        "localhost:9000", "myhost.local:9000", "[::1]:9000", "127.1:9000", "0177.0.0.1:9000",
                        "2130706433:9000", "0x7f000001:9000", "127.0.0.01:9000", "127.0.0.1.:9000",
                        "127.0.0.1:1023", "127.0.0.1:65536", "127.0.0.1:09000", "127.0.0.1",
                        "user:password@127.0.0.1:9000", "127.0.0.1:9000@evil.test:9000", "%31%30.0.0.1:9000"] {
            XCTAssertNil(PairingLink("http://\(address)/\(fragment)"), address)
        }
    }

    func testLinkRejectsAlteredSchemePathAndFragment() {
        let root = "http://192.168.0.5:8080"
        for link in ["https://192.168.0.5:8080/\(fragment)", "\(root)\(fragment)",
                     "\(root)/other\(fragment)", "\(root)/?extra=1\(fragment)", "\(root)//\(fragment)",
                     "\(root)/\(fragment)&token=x", "\(root)/\(fragment.dropLast())", "\(root)/\(fragment)%20",
                     "\(root)/\(fragment)\nextra", "\(root)/#Token=\(fragment.dropFirst(7))"] {
            XCTAssertNil(PairingLink(link), link)
        }
    }

    func testRequestUsesSameOriginAndSendsTokenOnlyInHeader() throws {
        let link = try XCTUnwrap(PairingLink("http://192.168.0.5:20800/\(fragment)"))
        let command = PadCommand(.status)
        let request = link.request(for: try JSONEncoder().encode(command))
        XCTAssertEqual(request.url?.absoluteString, "http://192.168.0.5:20800/api/pencil")
        XCTAssertEqual(request.value(forHTTPHeaderField: "Origin"), "http://192.168.0.5:20800")
        XCTAssertEqual(request.value(forHTTPHeaderField: "X-AppLoop-Token"), fragment.dropFirst(7).description)
        XCTAssertEqual(request.value(forHTTPHeaderField: "Content-Type"), "application/json")
        XCTAssertEqual(request.httpMethod, "POST")
        XCTAssertFalse(request.httpShouldHandleCookies)
        let body = try XCTUnwrap(request.httpBody)
        let json = try XCTUnwrap(JSONSerialization.jsonObject(with: body) as? [String: String])
        XCTAssertEqual(json, ["action": "status", "requestId": command.requestId])
        XCTAssertNotNil(command.requestId.range(of: #"^[a-f0-9]{32}$"#, options: .regularExpression))
    }

    func testGeometryClampsAndKeepsTimeMonotonic() {
        let normalized = PadPoint(location: CGPoint(x: 110, y: 135),
                                  bounds: CGRect(x: 10, y: 35, width: 200, height: 400),
                                  force: 3, maximumForce: 4, altitude: 2, azimuth: -.pi / 2,
                                  elapsed: 0.5, previousTime: 1, phase: .move)
        XCTAssertEqual(normalized.x, 0.5)
        XCTAssertEqual(normalized.y, 0.25)
        XCTAssertEqual(normalized.force, 0.75)
        XCTAssertEqual(normalized.altitude, .pi / 2)
        XCTAssertEqual(normalized.azimuth, .pi * 1.5)
        XCTAssertEqual(normalized.time, 1)
        let clipped = PadPoint(location: CGPoint(x: -5, y: 20), bounds: CGRect(x: 0, y: 0, width: 10, height: 10),
                               force: 1, maximumForce: 0, altitude: .nan, azimuth: .infinity,
                               elapsed: 4000, phase: .up)
        XCTAssertEqual(clipped.x, 0)
        XCTAssertEqual(clipped.y, 1)
        XCTAssertEqual(clipped.force, 0)
        XCTAssertEqual(clipped.altitude, 0)
        XCTAssertEqual(clipped.azimuth, 0)
        XCTAssertEqual(clipped.time, 3600)
    }

    func testLongStrokeKeepsEndpointsAndFinalMoveWithinLimit() throws {
        func point(_ phase: PadPoint.Phase, _ elapsed: Double) -> PadPoint {
            PadPoint(location: CGPoint(x: 1, y: 1), bounds: CGRect(x: 0, y: 0, width: 4, height: 4),
                     force: 1, maximumForce: 4, altitude: .pi / 2, azimuth: 0,
                     elapsed: elapsed, phase: phase)
        }
        var stroke = PadStroke(first: point(.down, 0))
        for index in 1...17001 { stroke.append(point(.move, Double(index) / 120)) }
        let lastMove = stroke.last
        let terminal = point(.cancel, 150)
        let points = stroke.finished(with: terminal)
        XCTAssertLessThanOrEqual(points.count, 2048)
        XCTAssertEqual(points.first, point(.down, 0))
        XCTAssertEqual(points.dropLast().last, lastMove)
        XCTAssertEqual(points.last, terminal)
        XCTAssertTrue(points.dropFirst().dropLast().allSatisfy { $0.phase == .move })
        XCTAssertTrue(zip(points, points.dropFirst()).allSatisfy { $0.0.time <= $0.1.time })
        let body = try JSONEncoder().encode(PadCommand(.stroke, points: points))
        XCTAssertLessThan(body.count, 512 * 1024)
        let json = try XCTUnwrap(JSONSerialization.jsonObject(with: body) as? [String: Any])
        let encodedPoints = try XCTUnwrap(json["points"] as? [[String: Any]])
        XCTAssertEqual(Set(encodedPoints[0].keys), ["x", "y", "force", "altitude", "azimuth", "time", "phase"])
        XCTAssertEqual(encodedPoints.last?["phase"] as? String, "cancel")
    }

    func testReceiptRequiresAppLayerAndBoundedCounters() throws {
        let valid = #"{"ok":true,"exitCode":0,"remainingSeconds":10,"receipt":{"layer":"pencilkit-document","nativePencil":false,"canvasFound":true,"pointCount":35}}"#
        let reply = try PadReply.validated(from: Data(valid.utf8))
        XCTAssertEqual(reply.receipt.pointCount, 35)
        XCTAssertEqual(reply.receipt.canvasFound, true)
        for (original, replacement) in [("false", "true"), ("pencilkit-document", "other"), ("35", "-1"), ("10", "3601")] {
            let invalid = valid.replacingOccurrences(of: original, with: replacement)
            XCTAssertThrowsError(try PadReply.validated(from: Data(invalid.utf8)))
        }
    }
}
