import Foundation

func require(_ condition: @autoclosure () -> Bool, _ message: String) {
    guard condition() else { fatalError(message) }
}

require(!PencilCommand.Action.status.requiresCanvas, "availability must report a missing canvas")
for action in [PencilCommand.Action.stroke, .clear, .undo] {
    require(action.requiresCanvas, "a missing canvas must not acknowledge a drawing change")
}

func point(_ phase: PencilPoint.Phase, time: Double = 0, x: Double = 0.25,
           force: Double = 0.4, altitude: Double = 0.8, azimuth: Double = 1.2) -> PencilPoint {
    PencilPoint(x: x, y: 0.75, force: force, altitude: altitude,
                azimuth: azimuth, time: time, phase: phase)
}

func mode(_ points: [PencilPoint]) throws -> PencilCommand.Mode? {
    try PencilCommand(id: "sample", action: .stroke, points: points).validate()
}

func rejects(_ expected: PencilCommand.Invalid, _ command: PencilCommand) {
    do {
        _ = try command.validate()
        fatalError("expected error \(expected)")
    } catch let error as PencilCommand.Invalid {
        require(error == expected, "expected \(expected), got \(error)")
    } catch {
        fatalError("unexpected error \(error)")
    }
}

let polyline = try mode([point(.down), point(.move, time: 0.1), point(.up, time: 0.2)])
require(polyline == .draw, "valid polyline")
let tap = try mode([point(.down), point(.up)])
require(tap == .draw, "equal timestamps are valid")
let cancelled = try mode([point(.down), point(.cancel, time: 0.1)])
require(cancelled == .cancel, "valid cancel")
let hovering = try mode([point(.hover), point(.hover, time: 0.1)])
require(hovering == .hover, "valid hover")
let hoverEnd = try mode([point(.hoverEnd)])
require(hoverEnd == .hover, "standalone hover end")

for points in [[], [point(.move), point(.up)], [point(.down), point(.move)],
               [point(.hoverEnd), point(.hover)], [point(.hover), point(.down), point(.up)],
               [point(.down), point(.hover), point(.up)]] {
    rejects(.invalidPhases, PencilCommand(id: "invalid", action: .stroke, points: points))
}
for sample in [point(.down, x: -0.1), point(.down, force: .nan),
               point(.down, force: 1.01), point(.down, altitude: .pi),
               point(.down, azimuth: 2 * .pi + 0.01), point(.down, time: .infinity)] {
    rejects(.invalidPoint, PencilCommand(id: "invalid", action: .stroke, points: [sample, point(.up)]))
}
rejects(.invalidTime, PencilCommand(id: "invalid", action: .stroke,
                                   points: [point(.down, time: 1), point(.up)]))
rejects(.unexpectedPoints, PencilCommand(id: "invalid", action: .undo, points: [point(.up)]))
rejects(.invalidID, PencilCommand(id: "", action: .status, points: []))
let limit = Array(repeating: point(.move), count: 2046)
let atLimit = try mode([point(.down)] + limit + [point(.up)])
require(atLimit == .draw, "2048 points accepted")
rejects(.tooManyPoints, PencilCommand(id: "invalid", action: .stroke,
                                     points: [point(.down)] + limit + [point(.move), point(.up)]))

let wire = Data("""
    {"id":"wire","action":"stroke","points":[
      {"x":0,"y":1,"force":0,"altitude":0,"azimuth":6.283185307179586,"time":0,"phase":"hover"}
    ]}
    """.utf8)
let decoded = try JSONDecoder().decode(PencilCommand.self, from: wire)
let wireMode = try decoded.validate()
require(decoded.id == "wire" && wireMode == .hover, "wire format decodes with inclusive angle bounds")
require(decoded.points[0].event["phase"] as? String == "hover", "notification phase")

let viewport = CGRect(x: -20, y: 100, width: 400, height: 200)
let sample = point(.down)
require(sample.location(in: viewport) == CGPoint(x: 80, y: 250), "scrolled viewport mapping")
require(sample.location(in: viewport, zoomScale: 2) == CGPoint(x: 40, y: 125),
        "zoomed document mapping")
require(point(.down, force: 0, altitude: .pi / 2).width == 2, "zero-force width")
require(point(.down, force: 1, altitude: .pi / 2).width > sample.width, "pressure width")
require(point(.down, altitude: 0).width > point(.down, altitude: .pi / 2).width,
        "tilt width")
require(normalizedCanvasRect(CGRect(x: 85, y: 60, width: 100, height: 150),
                             in: CGRect(x: 10, y: 10, width: 300, height: 200))
        == ["x": 0.25, "y": 0.25, "width": 1.0 / 3, "height": 0.75], "screen geometry")
print("Pencil command validation and geometry passed")
