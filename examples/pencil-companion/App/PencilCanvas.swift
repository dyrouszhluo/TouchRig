import SwiftUI
import UIKit
import UIKit.UIGestureRecognizerSubclass

struct PencilCanvas: UIViewRepresentable {
    @ObservedObject var model: PadModel

    func makeUIView(context: Context) -> PencilSurface { PencilSurface(model: model) }

    func updateUIView(_ surface: PencilSurface, context: Context) {
        surface.update(ready: model.canDraw, revision: model.previewRevision)
    }
}

// Claim Pencil contact immediately so the surrounding scroll view remains available to fingers.
private final class PencilContactGesture: UIGestureRecognizer {
    weak var surface: PencilSurface?

    override func touchesBegan(_ touches: Set<UITouch>, with event: UIEvent) {
        guard state == .possible else { return }
        state = surface?.beginContact(touches) == true ? .began : .failed
    }

    override func touchesMoved(_ touches: Set<UITouch>, with event: UIEvent) {
        if surface?.moveContact(touches, event: event) == true { state = .changed }
    }

    override func touchesEnded(_ touches: Set<UITouch>, with event: UIEvent) {
        if surface?.finishContact(touches, event: event, phase: .up) == true || surface?.hasContact == false {
            state = .ended
        }
    }

    override func touchesCancelled(_ touches: Set<UITouch>, with event: UIEvent) {
        if surface?.finishContact(touches, event: nil, phase: .cancel) == true || surface?.hasContact == false {
            state = .cancelled
        }
    }

    override func reset() {
        super.reset()
        surface?.cancelContact()
    }
}

final class PencilSurface: UIView {
    private let model: PadModel
    private var active: UITouch?
    private var stroke: PadStroke?
    private var started: TimeInterval = 0
    private var preview: [PadPoint] = []
    private var revision = 0
    private var hoverStarted: TimeInterval = 0
    private var lastHoverSent: TimeInterval = 0
    private var hoverPoint: PadPoint?
    private var remoteHover = false

    init(model: PadModel) {
        self.model = model
        super.init(frame: .zero)
        backgroundColor = UIColor { traits in
            traits.userInterfaceStyle == .dark ? UIColor(red: 0.12, green: 0.14, blue: 0.15, alpha: 1)
                : UIColor(red: 0.99, green: 0.98, blue: 0.94, alpha: 1)
        }
        isMultipleTouchEnabled = true
        isAccessibilityElement = true
        accessibilityLabel = String(localized: "Pencil drawing surface")
        accessibilityHint = String(localized: "Draw here with an Apple Pencil after pairing.")
        let contact = PencilContactGesture()
        contact.surface = self
        contact.allowedTouchTypes = [NSNumber(value: UITouch.TouchType.pencil.rawValue)]
        addGestureRecognizer(contact)
        let hover = UIHoverGestureRecognizer(target: self, action: #selector(handleHover(_:)))
        hover.allowedTouchTypes = [NSNumber(value: UITouch.TouchType.pencil.rawValue)]
        hover.cancelsTouchesInView = false
        addGestureRecognizer(hover)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError("init(coder:) is unavailable") }

    func update(ready: Bool, revision: Int) {
        guard !ready || revision != self.revision else { return }
        self.revision = revision
        active = nil
        stroke = nil
        preview.removeAll()
        hoverPoint = nil
        remoteHover = false
        setNeedsDisplay()
    }

    fileprivate var hasContact: Bool { active != nil }

    fileprivate func cancelContact() {
        if let active { _ = finishContact([active], event: nil, phase: .cancel) }
    }

    fileprivate func beginContact(_ touches: Set<UITouch>) -> Bool {
        guard active == nil, let touch = touches.first(where: { $0.type == .pencil }), model.canDraw else { return false }
        endHover()
        guard model.beginStroke() else { return false }
        active = touch
        started = touch.timestamp
        let point = sample(touch, phase: .down, previousTime: 0)
        stroke = PadStroke(first: point)
        preview = [point]
        setNeedsDisplay()
        return true
    }

    fileprivate func moveContact(_ touches: Set<UITouch>, event: UIEvent) -> Bool {
        guard let touch = active, touches.contains(touch), var stroke else { return false }
        for sampleTouch in event.coalescedTouches(for: touch) ?? [touch] where sampleTouch.type == .pencil {
            stroke.append(sample(sampleTouch, phase: .move, previousTime: stroke.last.time))
        }
        self.stroke = stroke
        preview = stroke.previewPoints
        setNeedsDisplay()
        return true
    }

    fileprivate func finishContact(_ touches: Set<UITouch>, event: UIEvent?, phase: PadPoint.Phase) -> Bool {
        guard let touch = active, touches.contains(touch), var stroke else { return false }
        if let samples = event?.coalescedTouches(for: touch) {
            for intermediate in samples where intermediate.type == .pencil && intermediate.timestamp < touch.timestamp {
                stroke.append(sample(intermediate, phase: .move, previousTime: stroke.last.time))
            }
        }
        let terminal = sample(touch, phase: phase, previousTime: stroke.last.time)
        let points = stroke.finished(with: terminal)
        active = nil
        self.stroke = nil
        preview = phase == .cancel ? [] : points
        setNeedsDisplay()
        model.finishStroke(points)
        return true
    }

    private func sample(_ touch: UITouch, phase: PadPoint.Phase, previousTime: Double) -> PadPoint {
        PadPoint(location: touch.preciseLocation(in: self), bounds: bounds,
                 force: phase == .cancel ? 0 : touch.force, maximumForce: touch.maximumPossibleForce,
                 altitude: touch.altitudeAngle, azimuth: touch.azimuthAngle(in: self),
                 elapsed: touch.timestamp - started, previousTime: previousTime, phase: phase)
    }

    @objc private func handleHover(_ gesture: UIHoverGestureRecognizer) {
        guard model.canDraw, active == nil else { return }
        let now = ProcessInfo.processInfo.systemUptime
        switch gesture.state {
        case .began, .changed:
            if gesture.state == .began || hoverPoint == nil {
                hoverStarted = now
                lastHoverSent = 0
            }
            let point = PadPoint(location: gesture.location(in: self), bounds: bounds,
                                 force: 0, maximumForce: 1, altitude: gesture.altitudeAngle,
                                 azimuth: gesture.azimuthAngle(in: self), elapsed: now - hoverStarted, phase: .hover)
            hoverPoint = point
            if now - lastHoverSent >= 0.18, model.hover(point) {
                lastHoverSent = now
                remoteHover = true
            }
            setNeedsDisplay()
        case .ended, .cancelled, .failed:
            endHover()
        default: break
        }
    }

    private func endHover() {
        if remoteHover, let last = hoverPoint {
            let point = PadPoint(location: CGPoint(x: last.x, y: last.y), bounds: CGRect(x: 0, y: 0, width: 1, height: 1),
                                 force: 0, maximumForce: 1, altitude: last.altitude, azimuth: last.azimuth,
                                 elapsed: ProcessInfo.processInfo.systemUptime - hoverStarted, phase: .hoverEnd)
            _ = model.hover(point)
        }
        hoverPoint = nil
        remoteHover = false
        setNeedsDisplay()
    }

    override func draw(_ rect: CGRect) {
        guard let context = UIGraphicsGetCurrentContext() else { return }
        UIColor.secondaryLabel.withAlphaComponent(0.23).setFill()
        for x in stride(from: 15.0, to: bounds.width, by: 20) {
            for y in stride(from: 15.0, to: bounds.height, by: 20) {
                context.fillEllipse(in: CGRect(x: x, y: y, width: 1.6, height: 1.6))
            }
        }
        UIColor.label.setStroke()
        UIColor.label.setFill()
        context.setLineCap(.round)
        if let first = preview.first {
            let origin = position(first)
            context.fillEllipse(in: CGRect(x: origin.x - 1, y: origin.y - 1, width: 2, height: 2))
            for (start, end) in zip(preview, preview.dropFirst()) {
                context.setLineWidth(1.4 + end.force * 5)
                context.move(to: position(start))
                context.addLine(to: position(end))
                context.strokePath()
            }
        }
        if let hoverPoint {
            UIColor.systemTeal.setStroke()
            let center = position(hoverPoint)
            context.setLineWidth(1.5)
            context.strokeEllipse(in: CGRect(x: center.x - 6, y: center.y - 6, width: 12, height: 12))
        }
    }

    private func position(_ point: PadPoint) -> CGPoint {
        CGPoint(x: bounds.minX + point.x * bounds.width, y: bounds.minY + point.y * bounds.height)
    }
}
