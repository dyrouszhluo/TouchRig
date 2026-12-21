import UIKit

enum Evidence {
    static let file = URL.documentsDirectory.appending(path: "probe.jsonl")

    static func append<T: Encodable>(_ source: String, _ value: T) {
        let envelope = Record(source: source, value: value)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        do {
            var data = try encoder.encode(envelope)
            data.append(0x0a)
            if !FileManager.default.fileExists(atPath: file.path) {
                try data.write(to: file)
            } else {
                let handle = try FileHandle(forWritingTo: file)
                defer { try? handle.close() }
                try handle.seekToEnd()
                try handle.write(contentsOf: data)
            }
        } catch {
            print("P07 evidence: \(error.localizedDescription)")
        }
    }

    private struct Record<T: Encodable>: Encodable {
        let source: String
        let value: T
    }
}

final class ProbeView: UIView {
    private enum Origin: Hashable {
        case sdk(String)
        case touch(UITouch.TouchType)
        case pencilHover

        var source: String {
            switch self {
            case .sdk(let fixture): "sdk.\(fixture)"
            case .touch(.direct): "system.direct"
            case .touch(.pencil): "system.pencil"
            case .touch(let type): "system.touch-\(type.rawValue)"
            case .pencilHover: "system.pencil.hoverRecognizer"
            }
        }

        var color: UIColor {
            switch self {
            case .sdk: .systemIndigo
            case .touch, .pencilHover: .systemTeal
            }
        }
    }

    private var pointers: [ObjectIdentifier: Int] = [:]
    private var nextPointer = 0
    private var originTime: TimeInterval?
    private var strokes: [Origin: [Int: [Sample]]] = [:]
    private var hoverSamples: [Origin: Sample] = [:]

    override init(frame: CGRect) {
        super.init(frame: frame)
        backgroundColor = .secondarySystemBackground
        isMultipleTouchEnabled = true

        let hover = UIHoverGestureRecognizer(target: self, action: #selector(observeHover))
        hover.allowedTouchTypes = [NSNumber(value: UITouch.TouchType.pencil.rawValue)]
        addGestureRecognizer(hover)
    }

    required init?(coder: NSCoder) { fatalError("Programmatic view only") }

    func replay(_ sample: Sample, fixture: String) {
        receive(sample, from: .sdk(fixture))
    }

    func strokeSegmentCount(fixture: String) -> Int {
        strokes[.sdk(fixture)]?.values.reduce(0) { total, stroke in
            total + max(stroke.count - 1, 0)
        } ?? 0
    }

    private func receive(_ sample: Sample, from origin: Origin) {
        switch sample.phase {
        case "down":
            hoverSamples[origin] = nil
            strokes[origin, default: [:]][sample.pointerId] = [sample]
        case "move", "up":
            strokes[origin]?[sample.pointerId]?.append(sample)
        case "cancel":
            strokes[origin]?[sample.pointerId] = nil
            hoverSamples[origin] = nil
        case "hover":
            hoverSamples[origin] = sample
        case "hoverEnd":
            hoverSamples[origin] = nil
        default:
            return
        }

        Evidence.append(origin.source, sample)
        setNeedsDisplay()
    }

    override func draw(_ rect: CGRect) {
        guard let context = UIGraphicsGetCurrentContext() else { return }
        context.setLineCap(.round)
        for (origin, pointers) in strokes {
            context.setStrokeColor(origin.color.cgColor)
            for stroke in pointers.values {
                for (start, end) in zip(stroke, stroke.dropFirst()) {
                    let pressure = (end.force ?? 0) / max(end.maximumForce ?? 1, 1)
                    context.setLineWidth(2 + 8 * min(max(pressure, 0), 1))
                    context.move(to: position(of: start))
                    context.addLine(to: position(of: end))
                    context.strokePath()
                }
            }
        }
        for (origin, sample) in hoverSamples {
            let start = position(of: sample)
            let angle = sample.azimuth ?? 0
            let length = 8 + 20 * cos(sample.altitude ?? 0)
            context.setStrokeColor(origin.color.cgColor)
            context.setLineWidth(2)
            context.move(to: start)
            context.addLine(to: CGPoint(x: start.x + cos(angle) * length,
                                        y: start.y + sin(angle) * length))
            context.strokePath()
        }
    }

    private func position(of sample: Sample) -> CGPoint {
        CGPoint(x: sample.x * bounds.width, y: sample.y * bounds.height)
    }

    private func relativeTime(_ time: TimeInterval) -> Double {
        if originTime == nil { originTime = time }
        return time - (originTime ?? time)
    }

    private func capture(_ touches: Set<UITouch>, phase: String) {
        guard bounds.width > 0, bounds.height > 0 else { return }
        for touch in touches {
            let key = ObjectIdentifier(touch)
            let position = touch.location(in: self)
            if phase == "down" {
                pointers[key] = nextPointer
                nextPointer += 1
            }
            guard let pointer = pointers[key] else { continue }

            var sample = Sample(phase: phase, pointerId: pointer, time: relativeTime(touch.timestamp),
                                x: position.x / bounds.width, y: position.y / bounds.height,
                                force: touch.force, altitude: touch.altitudeAngle,
                                azimuth: touch.azimuthAngle(in: self), hoverDistance: nil,
                                maximumForce: touch.maximumPossibleForce, touchType: touch.type.rawValue)
            if #available(iOS 17.5, *), touch.type == .pencil { sample.roll = touch.rollAngle }
            receive(sample, from: .touch(touch.type))
            if phase == "up" || phase == "cancel" { pointers[key] = nil }
        }
    }

    override func touchesBegan(_ touches: Set<UITouch>, with event: UIEvent?) { capture(touches, phase: "down") }
    override func touchesMoved(_ touches: Set<UITouch>, with event: UIEvent?) { capture(touches, phase: "move") }
    override func touchesEnded(_ touches: Set<UITouch>, with event: UIEvent?) { capture(touches, phase: "up") }
    override func touchesCancelled(_ touches: Set<UITouch>, with event: UIEvent?) { capture(touches, phase: "cancel") }

    @objc private func observeHover(_ hover: UIHoverGestureRecognizer) {
        let position = hover.location(in: self)
        guard bounds.width > 0, bounds.height > 0 else { return }

        let phase: String
        switch hover.state {
        case .began, .changed: phase = "hover"
        case .ended: phase = "hoverEnd"
        case .cancelled: phase = "cancel"
        default: return
        }
        var sample = Sample(phase: phase, pointerId: -1, time: relativeTime(ProcessInfo.processInfo.systemUptime),
                            x: position.x / bounds.width, y: position.y / bounds.height,
                            force: nil, altitude: hover.altitudeAngle, azimuth: hover.azimuthAngle(in: self),
                            hoverDistance: hover.zOffset)
        if #available(iOS 17.5, *) { sample.roll = hover.rollAngle }
        receive(sample, from: .pencilHover)
    }
}
