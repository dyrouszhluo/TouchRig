import CoreGraphics
import Foundation

struct PencilPoint: Codable {
    enum Phase: String, Codable {
        case down, move, up, cancel, hover, hoverEnd
    }

    let x: Double
    let y: Double
    let force: Double
    let altitude: Double
    let azimuth: Double
    let time: Double
    let phase: Phase

    var isValid: Bool {
        (0...1).contains(x) && (0...1).contains(y) && (0...1).contains(force)
            && (0...Double.pi / 2).contains(altitude) && (0...2 * Double.pi).contains(azimuth)
            && time.isFinite && time >= 0
    }

    func location(in viewport: CGRect, zoomScale: CGFloat = 1) -> CGPoint {
        CGPoint(x: (viewport.minX + CGFloat(x) * viewport.width) / zoomScale,
                y: (viewport.minY + CGFloat(y) * viewport.height) / zoomScale)
    }

    var width: CGFloat {
        // At low altitude the pen footprint widens.
        CGFloat(2 + 6 * force + 2 * cos(altitude))
    }

    var event: [String: Any] {
        ["x": x, "y": y, "force": force, "altitude": altitude, "azimuth": azimuth,
         "time": time, "phase": phase.rawValue]
    }
}

struct PencilCommand: Decodable {
    enum Action: String, Decodable {
        case stroke, clear, undo, status

        // Reading availability is valid even on screens without PencilKit.
        var requiresCanvas: Bool { self != .status }
    }

    enum Mode {
        case draw, cancel, hover
    }

    enum Invalid: String, Error {
        case invalidID = "id must be nonempty"
        case tooManyPoints = "maximum 2048 points per command"
        case unexpectedPoints = "clear, undo and status require an empty points array"
        case invalidPoint = "point values are outside their allowed ranges"
        case invalidTime = "point times must be nondecreasing"
        case invalidPhases = "expected down, optional moves, and up or cancel, or a hover sequence"
    }

    let id: String
    let action: Action
    let points: [PencilPoint]

    func validate() throws -> Mode? {
        guard !id.isEmpty else { throw Invalid.invalidID }
        guard points.count <= 2048 else { throw Invalid.tooManyPoints }
        guard action == .stroke else {
            guard points.isEmpty else { throw Invalid.unexpectedPoints }
            return nil
        }

        guard points.allSatisfy(\.isValid) else { throw Invalid.invalidPoint }
        guard zip(points, points.dropFirst()).allSatisfy({ $0.time <= $1.time }) else {
            throw Invalid.invalidTime
        }
        guard let last = points.last?.phase else { throw Invalid.invalidPhases }
        let preceding = points.dropLast()
        if (last == .hover || last == .hoverEnd) && preceding.allSatisfy({ $0.phase == .hover }) {
            return .hover
        }
        guard preceding.first?.phase == .down,
              preceding.dropFirst().allSatisfy({ $0.phase == .move }) else {
            throw Invalid.invalidPhases
        }
        switch last {
        case .up: return .draw
        case .cancel: return .cancel
        default: throw Invalid.invalidPhases
        }
    }
}

func normalizedCanvasRect(_ rect: CGRect, in screen: CGRect) -> [String: Double] {
    [
        "x": Double((rect.minX - screen.minX) / screen.width),
        "y": Double((rect.minY - screen.minY) / screen.height),
        "width": Double(rect.width / screen.width),
        "height": Double(rect.height / screen.height),
    ]
}
