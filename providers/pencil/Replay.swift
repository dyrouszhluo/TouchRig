#if targetEnvironment(simulator)
import Foundation

struct Sample: Codable {
    let phase: String
    let pointerId: Int
    let time: Double
    let x: Double
    let y: Double
    let force: Double?
    let altitude: Double?
    let azimuth: Double?
    let hoverDistance: Double?
    var roll: Double? = nil
    var maximumForce: Double? = nil
    var touchType: Int? = nil
}

enum Fixture {
    static func trace(pencil: Bool, cancelled: Bool = false) -> [Sample] {
        let phases = ["down", "move", cancelled ? "cancel" : "up"]
        let stroke = phases.enumerated().map { index, phase in
            Sample(phase: phase, pointerId: 0, time: Double(index + 1) * 0.05,
                   x: 0.2 + Double(index) * 0.25, y: 0.4 + Double(index) * 0.1,
                   force: pencil ? [0.2, 0.8, 0.3][index] : nil,
                   altitude: pencil ? [0.5, 0.8, 1.1][index] : nil,
                   azimuth: pencil ? [0.3, 0.7, 1.2][index] : nil, hoverDistance: nil)
        }
        let hover = Sample(phase: "hover", pointerId: 0, time: 0, x: 0.2, y: 0.4,
                           force: nil, altitude: 0.5, azimuth: 0.3, hoverDistance: 0.4)
        return pencil ? [hover] + stroke : stroke
    }
}

final class ReplayInput {
    enum Layer: String { case sdk, document }

    struct Status: Codable {
        let delivered: String?
        let subscribed: Bool
        let count: Int
    }

    let layer: Layer
    private var receiver: ((Sample) -> Void)?
    private var running = false
    private var count = 0

    init(_ layer: Layer) { self.layer = layer }

    var status: Status {
        Status(delivered: count > 0 ? layer.rawValue : nil, subscribed: receiver != nil, count: count)
    }

    @discardableResult
    func prepare(_ receiver: @escaping (Sample) -> Void) -> Status {
        running = false
        count = 0
        self.receiver = receiver
        return status
    }

    @discardableResult
    func start() -> Status {
        running = receiver != nil
        return status
    }

    @discardableResult
    func stop() -> Status {
        running = false
        receiver = nil
        return status
    }

    func emit(_ sample: Sample) {
        guard running, let receiver else { return }
        count += 1
        receiver(sample)
    }
}

#endif
