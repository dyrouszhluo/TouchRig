import CoreGraphics
import Foundation

struct PairingLink {
    let endpoint: URL
    let origin: String
    let token: String

    init?(_ pasted: String) {
        let link = pasted.trimmingCharacters(in: .whitespacesAndNewlines)
        guard link.utf8.count <= 100,
              link.range(of: #"^http://[0-9]{1,3}(\.[0-9]{1,3}){3}:[1-9][0-9]{3,4}/#token=[A-Za-z0-9_-]{43}$"#,
                         options: .regularExpression) != nil,
              let parsed = URLComponents(string: link),
              let host = parsed.host, let port = parsed.port, (1024...65535).contains(port),
              let fragment = parsed.fragment else { return nil }

        let octets = host.split(separator: ".").compactMap { UInt8($0) }
        guard octets.count == 4, octets.map(String.init).joined(separator: ".") == host else { return nil }
        let isPrivate = octets[0] == 10 || octets[0] == 127
            || (octets[0] == 172 && (16...31).contains(octets[1]))
            || (octets[0] == 192 && octets[1] == 168)
        guard isPrivate else { return nil }

        origin = "http://\(host):\(port)"
        guard let endpoint = URL(string: "\(origin)/api/pencil") else { return nil }
        self.endpoint = endpoint
        token = String(fragment.dropFirst("token=".count))
    }

    func request(for body: Data) -> URLRequest {
        var request = URLRequest(url: endpoint, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 8)
        request.httpMethod = "POST"
        request.setValue(origin, forHTTPHeaderField: "Origin")
        request.setValue(token, forHTTPHeaderField: "X-AppLoop-Token")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = body
        request.httpShouldHandleCookies = false
        return request
    }
}

struct PadPoint: Codable, Equatable {
    enum Phase: String, Codable { case down, move, up, cancel, hover, hoverEnd }

    let x: Double
    let y: Double
    let force: Double
    let altitude: Double
    let azimuth: Double
    let time: Double
    let phase: Phase

    init(location: CGPoint, bounds: CGRect, force: Double, maximumForce: Double,
         altitude: Double, azimuth: Double, elapsed: Double, previousTime: Double = 0, phase: Phase) {
        x = Self.clamp((location.x - bounds.minX) / bounds.width, to: 1)
        y = Self.clamp((location.y - bounds.minY) / bounds.height, to: 1)
        self.force = Self.clamp(force / maximumForce, to: 1)
        self.altitude = Self.clamp(altitude, to: .pi / 2)
        let wrapped = azimuth.isFinite ? azimuth.truncatingRemainder(dividingBy: 2 * .pi) : 0
        self.azimuth = wrapped < 0 ? wrapped + 2 * .pi : wrapped
        time = max(Self.clamp(elapsed, to: 3600), Self.clamp(previousTime, to: 3600))
        self.phase = phase
    }

    private static func clamp(_ value: Double, to maximum: Double) -> Double {
        value.isFinite ? min(max(0, value), maximum) : 0
    }
}

struct PadStroke {
    static let pointLimit = 2048
    private(set) var last: PadPoint
    private var sampled: [PadPoint]
    private var moveCount = 0
    private var stride = 1

    init(first: PadPoint) {
        last = first
        sampled = [first]
    }

    mutating func append(_ point: PadPoint) {
        last = point
        moveCount += 1
        if sampled.count == Self.pointLimit - 2 {
            sampled = sampled.enumerated().compactMap { $0.offset.isMultiple(of: 2) ? $0.element : nil }
            stride *= 2
        }
        if moveCount.isMultiple(of: stride) { sampled.append(point) }
    }

    var previewPoints: [PadPoint] {
        last == sampled.last ? sampled : sampled + [last]
    }

    func finished(with terminal: PadPoint) -> [PadPoint] {
        previewPoints + [terminal]
    }
}

struct PadCommand: Encodable {
    enum Action: String, Encodable { case status, stroke, undo, clear }

    let action: Action
    let requestId = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
    let points: [PadPoint]?

    init(_ action: Action, points: [PadPoint]? = nil) {
        self.action = action
        self.points = points
    }
}

struct PadReply: Decodable {
    struct Receipt: Decodable {
        let layer: String
        let nativePencil: Bool
        let canvasFound: Bool?
        let cancelled: Bool?
        let hover: Bool?
        let cursorVisible: Bool?
        let strokeCount: Int?
        let injectedStrokeCount: Int?
        let pointCount: Int?
        let sdkPosted: Int?
        let hoverCount: Int?
        let cancelCount: Int?
    }

    let ok: Bool
    let exitCode: Int
    let receipt: Receipt
    let remainingSeconds: Int

    static func validated(from data: Data) throws -> Self {
        let reply = try JSONDecoder().decode(Self.self, from: data)
        guard reply.ok, reply.exitCode == 0, reply.receipt.layer == "pencilkit-document",
              !reply.receipt.nativePencil, (0...3600).contains(reply.remainingSeconds) else {
            throw CocoaError(.coderInvalidValue)
        }
        let receipt = reply.receipt
        let counters = [receipt.strokeCount, receipt.injectedStrokeCount, receipt.pointCount,
                        receipt.sdkPosted, receipt.hoverCount, receipt.cancelCount]
        guard counters.compactMap({ $0 }).allSatisfy({ (0..<9_007_199_254_740_992).contains($0) }) else {
            throw CocoaError(.coderInvalidValue)
        }
        return reply
    }
}
