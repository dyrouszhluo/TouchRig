import UIKit
import PencilKit

@main
final class App: UIResponder, UIApplicationDelegate {
    func application(_ application: UIApplication, configurationForConnecting session: UISceneSession, options: UIScene.ConnectionOptions) -> UISceneConfiguration {
        let config = UISceneConfiguration(name: nil, sessionRole: session.role)
        config.delegateClass = ProbeScene.self
        return config
    }
}

final class ProbeScene: UIResponder, UIWindowSceneDelegate, PKCanvasViewDelegate {
    var window: UIWindow?
    private let probe = ProbeView()
    private let canvas = PKCanvasView()
    private let document = PKCanvasView()

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options: UIScene.ConnectionOptions) {
        guard let scene = scene as? UIWindowScene else { return }
        let controller = UIViewController()
        controller.view.backgroundColor = .systemBackground
        probe.accessibilityIdentifier = "touchProbe"
        probe.isAccessibilityElement = true
        probe.accessibilityLabel = "UIKit touch probe"
        canvas.accessibilityIdentifier = "pencilOnlyCanvas"
        canvas.isAccessibilityElement = true
        canvas.accessibilityLabel = "Pencil-only canvas"
        canvas.drawingPolicy = .pencilOnly
        canvas.delegate = self
        canvas.backgroundColor = .secondarySystemBackground
        document.isUserInteractionEnabled = false
        document.backgroundColor = .secondarySystemBackground
        let layout = UIStackView(arrangedSubviews: [
            label("UIKit touch and hover · SDK preview"), probe,
            label("PencilKit · Pencil only"), canvas,
            label("PencilKit · document replay"), document
        ])
        layout.axis = .vertical
        layout.spacing = 8
        layout.translatesAutoresizingMaskIntoConstraints = false
        controller.view.addSubview(layout)
        let safe = controller.view.safeAreaLayoutGuide
        NSLayoutConstraint.activate([
            layout.leadingAnchor.constraint(equalTo: safe.leadingAnchor, constant: 12),
            layout.trailingAnchor.constraint(equalTo: safe.trailingAnchor, constant: -12),
            layout.topAnchor.constraint(equalTo: safe.topAnchor, constant: 12),
            layout.bottomAnchor.constraint(equalTo: safe.bottomAnchor, constant: -12),
            probe.heightAnchor.constraint(equalTo: canvas.heightAnchor),
            canvas.heightAnchor.constraint(equalTo: document.heightAnchor)
        ])
        let window = UIWindow(windowScene: scene)
        window.rootViewController = controller
        self.window = window
        window.makeKeyAndVisible()
        controller.view.layoutIfNeeded()
        runFixtures()
    }

    func canvasViewDrawingDidChange(_ canvasView: PKCanvasView) {
        Evidence.append("system.canvas.strokeCount", canvasView.drawing.strokes.count)
    }

    private func label(_ title: String) -> UILabel {
        let label = UILabel()
        label.text = title
        label.font = .preferredFont(forTextStyle: .headline)
        return label
    }

    private func runFixtures() {
        let sdk = ReplayInput(.sdk)
        var received = 0
        sdk.emit(Fixture.trace(pencil: false)[0])
        precondition(sdk.start().delivered == nil)
        sdk.prepare { _ in received += 1 }
        sdk.emit(Fixture.trace(pencil: false)[0])
        precondition(received == 0)
        sdk.start()
        for (name, samples) in [
            ("pencil", Fixture.trace(pencil: true)),
            ("finger", Fixture.trace(pencil: false)),
            ("cancel", Fixture.trace(pencil: true, cancelled: true))
        ] {
            sdk.prepare { sample in
                received += 1
                self.probe.replay(sample, fixture: name)
            }
            sdk.start()
            samples.forEach(sdk.emit)
            let status = sdk.stop()
            precondition(!status.subscribed && status.delivered == "sdk" && status.count == samples.count)
            sdk.emit(samples[0])
            Evidence.append("sdk.\(name).status", sdk.status)
            Evidence.append("sdk.\(name).strokeSegments", probe.strokeSegmentCount(fixture: name))
        }
        precondition(received == 11)

        let fixture = Fixture.trace(pencil: true)
        let input = ReplayInput(.document)
        let ink = PKInk(.pen, color: .systemIndigo)
        var points: [PKStrokePoint] = []
        input.prepare { sample in
            points.append(PKStrokePoint(location: CGPoint(x: sample.x * self.document.bounds.width,
                                                           y: sample.y * self.document.bounds.height),
                                        timeOffset: sample.time - fixture[1].time,
                                        size: CGSize(width: 8, height: 8), opacity: 1,
                                        force: sample.force ?? 0, azimuth: sample.azimuth ?? 0,
                                        altitude: sample.altitude ?? 0))
        }
        input.start()
        fixture.filter { $0.phase != "hover" }.forEach(input.emit)
        if let recovered = try? roundTrip(points: points, ink: ink) {
            document.drawing = recovered
            Evidence.append("document.status", input.stop())
            Evidence.append("document.pointCount", recovered.strokes[0].path.count)
            Evidence.append("document.strokeCount", document.drawing.strokes.count)
            Evidence.append("document.export", recovered.image(from: recovered.bounds, scale: 1).size != .zero)
        }
        Evidence.append("system.baseline.canvasStrokeCount", canvas.drawing.strokes.count)
    }

    private func roundTrip(points: [PKStrokePoint], ink: PKInk) throws -> PKDrawing {
        let drawing = PKDrawing(strokes: [PKStroke(ink: ink, path: PKStrokePath(controlPoints: points, creationDate: Date()))])
        let recovered = try PKDrawing(data: drawing.dataRepresentation())
        precondition(recovered.strokes.count == 1 && recovered.strokes[0].path.count == points.count)
        for (expected, actual) in zip(points, recovered.strokes[0].path) {
            precondition(hypot(expected.location.x - actual.location.x, expected.location.y - actual.location.y) < 1)
            precondition(abs(expected.force - actual.force) < 0.02)
            precondition(abs(expected.altitude - actual.altitude) < 0.02)
            precondition(abs(expected.azimuth - actual.azimuth) < 0.02)
        }
        return recovered
    }
}
