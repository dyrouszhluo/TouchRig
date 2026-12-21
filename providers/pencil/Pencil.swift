#if targetEnvironment(simulator)
import Foundation
import PencilKit
import UIKit

@_cdecl("AppLoopStartPencil")
func startPencil() {
    // The constructor dispatches here on the main queue, after Swift has loaded.
    MainActor.assumeIsolated {
        let env = ProcessInfo.processInfo.environment
        guard env["APPLOOP_PENCIL"] == "1", let target = env["APPLOOP_TARGET_BUNDLE"],
              !target.isEmpty, target == Bundle.main.bundleIdentifier else { return }
        PencilAdapter.shared.start()
    }
}

@MainActor
private final class PencilAdapter {
    private struct Envelope: Decodable {
        let id: String
    }

    private final class CanvasHistory {
        weak var canvas: PKCanvasView?
        var injected: [PKStroke] = []

        init(canvas: PKCanvasView) {
            self.canvas = canvas
        }
    }

    static let shared = PencilAdapter()
    private static let pointEvent = Notification.Name("AppLoopPencilPoint")

    private var timer: DispatchSourceTimer?
    private var lastInput: Data?
    private var acknowledged: [String: Data] = [:]
    private var recentIDs: [String] = []
    private var pendingOutput: Data?
    private var histories: [ObjectIdentifier: CanvasHistory] = [:]

    private weak var hoverCanvas: PKCanvasView?
    private var hoverPoint: PencilPoint?
    private let cursor = UIView(frame: .zero)

    func start() {
        guard timer == nil,
              let documents = FileManager.default.urls(for: .documentDirectory,
                                                       in: .userDomainMask).first else { return }
        try? FileManager.default.createDirectory(at: documents, withIntermediateDirectories: true)
        let input = documents.appendingPathComponent("apploop-pencil.in")
        let output = documents.appendingPathComponent("apploop-pencil.out")
        cursor.isUserInteractionEnabled = false
        cursor.isAccessibilityElement = false
        cursor.layer.borderWidth = 1.5
        cursor.layer.borderColor = UIColor.systemOrange.cgColor
        cursor.backgroundColor = UIColor.systemOrange.withAlphaComponent(0.15)

        let timer = DispatchSource.makeTimerSource(queue: .main)
        timer.schedule(deadline: .now(), repeating: .milliseconds(50), leeway: .milliseconds(10))
        timer.setEventHandler { [weak self] in
            self?.poll(input: input, output: output)
        }
        self.timer = timer
        timer.resume()
    }

    private func poll(input: URL, output: URL) {
        refreshCursor()
        if let pendingOutput {
            do {
                try pendingOutput.write(to: output, options: .atomic)
                self.pendingOutput = nil
            } catch {
                return
            }
        }
        // Open each poll so an atomic replacement always names a complete command.
        guard let file = try? FileHandle(forReadingFrom: input) else { return }
        defer { try? file.close() }
        let maxBytes = 2 * 1024 * 1024
        guard let data = try? file.read(upToCount: maxBytes + 1), data != lastInput else { return }
        lastInput = data
        let response = data.count > maxBytes
            ? reply(id: "", error: "command exceeds 2 MiB", canvas: nil)
            : handle(data)
        do {
            try response.write(to: output, options: .atomic)
        } catch {
            pendingOutput = response
        }
    }

    private func handle(_ data: Data) -> Data {
        let decoder = JSONDecoder()
        let id = (try? decoder.decode(Envelope.self, from: data))?.id ?? ""
        if let previous = acknowledged[id] { return previous }

        let canvas = foregroundCanvas()
        let response: Data
        do {
            let command = try decoder.decode(PencilCommand.self, from: data)
            let mode = try command.validate()
            response = execute(command, mode: mode, canvas: canvas)
        } catch let error as PencilCommand.Invalid {
            response = reply(id: id, error: error.rawValue, canvas: canvas)
        } catch {
            response = reply(id: id, error: "invalid command JSON", canvas: canvas)
        }
        if !id.isEmpty {
            acknowledged[id] = response
            recentIDs.append(id)
            if recentIDs.count > 128 { acknowledged.removeValue(forKey: recentIDs.removeFirst()) }
        }
        return response
    }

    private func execute(_ command: PencilCommand, mode: PencilCommand.Mode?,
                         canvas: PKCanvasView?) -> Data {
        histories = histories.filter { $0.value.canvas != nil }
        if let canvas {
            switch mode {
            case .draw:
                clearCursor()
                draw(command.points, on: canvas)
            case .cancel:
                clearCursor()
            case .hover:
                if let last = command.points.last, last.phase == .hover {
                    hoverCanvas = canvas
                    hoverPoint = last
                    refreshCursor()
                } else {
                    clearCursor()
                }
            case nil:
                switch command.action {
                case .undo: removeInjected(from: canvas, all: false)
                case .clear: removeInjected(from: canvas, all: true)
                case .status, .stroke: break
                }
            }
        } else {
            clearCursor()
        }
        for (index, point) in command.points.enumerated() {
            NotificationCenter.default.post(
                name: Self.pointEvent, object: canvas,
                userInfo: ["id": command.id, "index": index, "point": point.event, "nativePencil": false])
        }
        let missing = command.action.requiresCanvas && canvas == nil
        return reply(id: command.id, error: missing ? "no visible foreground PKCanvasView" : nil,
                     canvas: canvas, pointCount: command.points.count, sdkPosted: command.points.count)
    }

    private func reply(id: String, error: String?, canvas: PKCanvasView?,
                       pointCount: Int = 0, sdkPosted: Int = 0) -> Data {
        let strokes = canvas?.drawing.strokes ?? []
        let injected = canvas.flatMap { histories[ObjectIdentifier($0)] }?.injected ?? []
        let ownedIndices = ownedStrokeIndices(in: strokes, for: injected)
        var payload: [String: Any] = [
            "id": id, "ok": error == nil, "error": error as Any? ?? NSNull(),
            "layer": "pencilkit-document", "nativePencil": false,
            "canvasFound": canvas != nil, "strokeCount": strokes.count,
            "injectedStrokeCount": ownedIndices.count, "pointCount": pointCount,
            "sdkPosted": sdkPosted, "cursorVisible": cursor.superview != nil,
        ]
        if let canvas, let window = canvas.window, window.isKeyWindow {
            let rect = canvas.convert(canvas.bounds, to: window)
            payload["canvasRect"] = normalizedCanvasRect(rect, in: window.bounds)
        }
        // The fixed schema contains only JSON-compatible values.
        return try! JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
    }

    private func draw(_ points: [PencilPoint], on canvas: PKCanvasView) {
        let samples = points.map {
            PKStrokePoint(location: $0.location(in: canvas.bounds, zoomScale: canvas.zoomScale),
                          timeOffset: $0.time, size: CGSize(width: $0.width, height: $0.width),
                          opacity: 1, force: CGFloat($0.force),
                          azimuth: CGFloat($0.azimuth), altitude: CGFloat($0.altitude))
        }
        histories = histories.filter { $0.value.canvas != nil }
        let historyKey = ObjectIdentifier(canvas)
        let history = histories[historyKey] ?? CanvasHistory(canvas: canvas)
        histories[historyKey] = history

        let currentStrokes = canvas.drawing.strokes
        let currentSeeds = Set(currentStrokes.map(\.randomSeed))
        history.injected.removeAll { !currentSeeds.contains($0.randomSeed) }
        let usedSeeds = currentSeeds
        var seed = UInt32.random(in: UInt32.min...UInt32.max)
        while usedSeeds.contains(seed) { seed &+= 1 }

        let path = PKStrokePath(controlPoints: samples, creationDate: Date())
        let stroke = PKStroke(ink: PKInk(.pen, color: .systemBlue), path: path, randomSeed: seed)
        var drawing = canvas.drawing
        drawing.append(PKDrawing(strokes: [stroke]))
        canvas.drawing = drawing
        if let inserted = canvas.drawing.strokes.first(where: { $0.randomSeed == seed }) {
            history.injected.append(inserted)
        }
    }

    // Wrapping even the same stroke twice constructs distinct PKDrawing documents.
    // Match the actual inserted stroke and refuse to remove ambiguous or edited ink.
    private func matchesInjected(_ current: PKStroke, original: PKStroke) -> Bool {
        #if compiler(>=6.4)
        if #available(iOS 27, *), current.id != original.id { return false }
        #endif
        guard current.randomSeed == original.randomSeed,
              current.transform == original.transform, current.mask == nil,
              current.ink.inkType == original.ink.inkType,
              current.ink.color.isEqual(original.ink.color),
              current.path.creationDate == original.path.creationDate,
              current.path.count == original.path.count else { return false }
        return zip(current.path, original.path).allSatisfy { lhs, rhs in
            lhs.location == rhs.location && lhs.size == rhs.size && lhs.timeOffset == rhs.timeOffset
                && lhs.force == rhs.force && lhs.altitude == rhs.altitude && lhs.azimuth == rhs.azimuth
                && lhs.opacity == rhs.opacity
        }
    }

    private func ownedStrokeIndices(in strokes: [PKStroke], for injected: [PKStroke]) -> [Int] {
        let candidates = Dictionary(grouping: strokes.indices, by: { strokes[$0].randomSeed })
        return injected.compactMap { stroke in
            guard let matches = candidates[stroke.randomSeed], matches.count == 1,
                  let index = matches.first,
                  matchesInjected(strokes[index], original: stroke) else {
                return nil
            }
            return index
        }
    }

    private func removeInjected(from canvas: PKCanvasView, all: Bool) {
        guard let history = histories[ObjectIdentifier(canvas)] else { return }
        var drawing = canvas.drawing
        let strokes = drawing.strokes
        let indices = ownedStrokeIndices(in: strokes, for: history.injected)
        let removing = all ? Set(indices) : Set(indices.suffix(1))
        guard !removing.isEmpty else { return }
        let seeds = Set(removing.map { strokes[$0].randomSeed })
        history.injected.removeAll { seeds.contains($0.randomSeed) }
        drawing.strokes = strokes.enumerated().compactMap { removing.contains($0.offset) ? nil : $0.element }
        canvas.drawing = drawing
    }

    private func foregroundCanvas() -> PKCanvasView? {
        let windows = UIApplication.shared.connectedScenes
            .compactMap { $0 as? UIWindowScene }
            .filter { $0.activationState == .foregroundActive }
            .flatMap(\.windows)
            .reversed()
            .sorted {
                if $0.isKeyWindow != $1.isKeyWindow { return $0.isKeyWindow }
                return $0.windowLevel.rawValue > $1.windowLevel.rawValue
            }
        for window in windows where !window.isHidden && window.alpha > 0.01 {
            if let canvas = findCanvas(in: window, window: window, clip: window.bounds) {
                return canvas
            }
        }
        return nil
    }

    private func findCanvas(in view: UIView, window: UIWindow, clip: CGRect) -> PKCanvasView? {
        guard !view.isHidden && view.alpha > 0.01 else { return nil }
        let visible = clip.intersection(view.convert(view.bounds, to: window))
        if let canvas = view as? PKCanvasView, !visible.isEmpty { return canvas }
        let childClip = view.clipsToBounds ? visible : clip
        guard !childClip.isEmpty else { return nil }
        for child in view.subviews.reversed() {
            if let canvas = findCanvas(in: child, window: window, clip: childClip) {
                return canvas
            }
        }
        return nil
    }

    private func refreshCursor() {
        guard let point = hoverPoint, let canvas = hoverCanvas, let window = canvas.window,
              canvas === foregroundCanvas() else {
            clearCursor()
            return
        }

        let center = canvas.convert(point.location(in: canvas.bounds), to: window)
        let diameter = max(10, point.width + 6)
        cursor.bounds = CGRect(x: 0, y: 0, width: diameter, height: diameter)
        cursor.layer.cornerRadius = diameter / 2
        cursor.center = center
        if cursor.superview !== window { window.addSubview(cursor) }
        window.bringSubviewToFront(cursor)
    }

    private func clearCursor() {
        hoverCanvas = nil
        hoverPoint = nil
        cursor.removeFromSuperview()
    }
}
#endif
