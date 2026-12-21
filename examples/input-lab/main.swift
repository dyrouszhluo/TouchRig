import PencilKit
import UIKit
import UIKit.UIGestureRecognizerSubclass

private let navy = UIColor(red: 0.07, green: 0.13, blue: 0.21, alpha: 1)
private let muted = UIColor(red: 0.30, green: 0.37, blue: 0.43, alpha: 1)
private let teal = UIColor(red: 0.02, green: 0.42, blue: 0.38, alpha: 1)
private let mint = UIColor(red: 0.42, green: 0.95, blue: 0.80, alpha: 1)
private let paper = UIColor(red: 0.96, green: 0.97, blue: 0.95, alpha: 1)
private let border = UIColor(red: 0.86, green: 0.89, blue: 0.87, alpha: 1)

private func label(_ text: String, font: UIFont, color: UIColor = navy) -> UILabel {
    let label = UILabel()
    label.text = text
    label.font = font
    label.textColor = color
    return label
}

private func stack(_ views: [UIView], axis: NSLayoutConstraint.Axis, spacing: CGFloat) -> UIStackView {
    let stack = UIStackView(arrangedSubviews: views)
    stack.axis = axis
    stack.spacing = spacing
    return stack
}

private func place(_ view: UIView, in parent: UIView) {
    parent.addSubview(view)
    view.translatesAutoresizingMaskIntoConstraints = false
}

private func fill(_ view: UIView, in parent: UIView) {
    place(view, in: parent)
    NSLayoutConstraint.activate([
        view.leadingAnchor.constraint(equalTo: parent.leadingAnchor),
        view.trailingAnchor.constraint(equalTo: parent.trailingAnchor),
        view.topAnchor.constraint(equalTo: parent.topAnchor),
        view.bottomAnchor.constraint(equalTo: parent.bottomAnchor)
    ])
}

private func symbol(_ name: String, size: CGFloat, tint: UIColor) -> UIImageView {
    let image = UIImageView(image: UIImage(systemName: name, withConfiguration: UIImage.SymbolConfiguration(pointSize: size)))
    image.tintColor = tint
    image.contentMode = .center
    return image
}

@objc(InputLabScene)
final class InputLabScene: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options: UIScene.ConnectionOptions) {
        guard let scene = scene as? UIWindowScene else { return }
        let window = UIWindow(windowScene: scene)
        window.rootViewController = LabController()
        self.window = window
        window.makeKeyAndVisible()
    }
}

final class InputLabApp: UIResponder, UIApplicationDelegate {
    #if APPLOOP_GATT
    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions options: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        AppLoopGATT.start()
        return true
    }
    #endif
}

private struct LabReport: Encodable, Equatable {
    var videoFrames = 0
    var audioPackets = 0
    var width = 0
    var height = 0
    var sampleRate = 0
    var strokeCount = 0
    var pointCount = 0
    var forceMinPermille = 0
    var forceMaxPermille = 0
    var altitudeMinMrad = 0
    var altitudeMaxMrad = 0
    var azimuthMinMrad = 0
    var azimuthMaxMrad = 0
    var nativePencilCount = 0
    var sdkCount = 0

    mutating func updatePencilMetrics(_ path: PKStrokePath?) {
        let force = Self.millirange(path, keyPath: \.force, ceiling: 1)
        let altitude = Self.millirange(path, keyPath: \.altitude, ceiling: .pi / 2)
        let azimuth = Self.millirange(path, keyPath: \.azimuth, ceiling: 2 * .pi, wraps: true)
        (forceMinPermille, forceMaxPermille) = force
        (altitudeMinMrad, altitudeMaxMrad) = altitude
        (azimuthMinMrad, azimuthMaxMrad) = azimuth
    }

    private static func millirange(
        _ path: PKStrokePath?, keyPath: KeyPath<PKStrokePoint, CGFloat>, ceiling: CGFloat, wraps: Bool = false
    ) -> (Int, Int) {
        guard let path else { return (0, 0) }
        var minimum = CGFloat.infinity
        var maximum = -CGFloat.infinity
        for point in path {
            var value = point[keyPath: keyPath]
            guard value.isFinite else { continue }
            // PencilKit can return signed azimuth. Restore the same full-turn
            // range as the command before taking the minimum and maximum.
            if wraps {
                if value < 0 { value += ceiling }
                // A tiny negative float at zero can otherwise read as 360°.
                if ceiling - value < 0.0005 { value = 0 }
            }
            minimum = min(minimum, value)
            maximum = max(maximum, value)
        }
        guard minimum.isFinite else { return (0, 0) }
        func quantize(_ value: CGFloat) -> Int {
            Int((min(ceiling, max(0, value)) * 1_000).rounded())
        }
        return (quantize(minimum), quantize(maximum))
    }
}

private final class PencilObserver: UIGestureRecognizer {
    var onPencil: ((Int) -> Void)?

    override func touchesBegan(_ touches: Set<UITouch>, with event: UIEvent) {
        onPencil?(touches.filter { $0.type == .pencil }.count)
    }

    override func touchesEnded(_ touches: Set<UITouch>, with event: UIEvent) { state = .failed }
    override func touchesCancelled(_ touches: Set<UITouch>, with event: UIEvent) { state = .failed }
    override func canPrevent(_ preventedGestureRecognizer: UIGestureRecognizer) -> Bool { false }
    override func canBePrevented(by preventingGestureRecognizer: UIGestureRecognizer) -> Bool { false }
}

private final class DottedPaper: UIView {
    override func draw(_ rect: CGRect) {
        guard let context = UIGraphicsGetCurrentContext() else { return }
        context.setFillColor(border.withAlphaComponent(0.8).cgColor)
        for x in stride(from: 16.0, to: bounds.width, by: 17) {
            for y in stride(from: 16.0, to: bounds.height, by: 17) {
                context.fillEllipse(in: CGRect(x: x, y: y, width: 1.5, height: 1.5))
            }
        }
    }
}

private final class CameraCard: UIView {
    override class var layerClass: AnyClass { CAGradientLayer.self }
    private let image = UIImageView()
    private let aperture = symbol("camera.aperture", size: 42, tint: mint)
    private let state = label("STANDBY", font: .monospacedSystemFont(ofSize: 10, weight: .semibold), color: .white)
    private let dot = UIView()
    private let detail = label("", font: .monospacedDigitSystemFont(ofSize: 12, weight: .medium), color: .white)
    private let bottomBar = UIView()

    init() {
        super.init(frame: .zero)
        layer.cornerRadius = 22
        clipsToBounds = true
        let gradient = layer as! CAGradientLayer
        gradient.colors = [navy.cgColor, UIColor(red: 0.06, green: 0.24, blue: 0.26, alpha: 1).cgColor]
        gradient.startPoint = CGPoint(x: 0, y: 0)
        gradient.endPoint = CGPoint(x: 1, y: 1)

        image.contentMode = .scaleAspectFit
        fill(image, in: self)

        let camera = label("Camera", font: .systemFont(ofSize: 16, weight: .semibold), color: .white)
        let status = stack([dot, state], axis: .horizontal, spacing: 6)
        status.alignment = .center
        dot.layer.cornerRadius = 3
        dot.translatesAutoresizingMaskIntoConstraints = false
        let header = stack([camera, UIView(), status], axis: .horizontal, spacing: 8)
        header.alignment = .center
        header.isLayoutMarginsRelativeArrangement = true
        header.directionalLayoutMargins = NSDirectionalEdgeInsets(top: 12, leading: 15, bottom: 12, trailing: 15)
        header.backgroundColor = navy.withAlphaComponent(0.77)
        header.layer.cornerRadius = 11
        place(header, in: self)
        place(aperture, in: self)

        bottomBar.backgroundColor = navy.withAlphaComponent(0.77)
        bottomBar.layer.cornerRadius = 9
        place(bottomBar, in: self)
        place(detail, in: bottomBar)

        NSLayoutConstraint.activate([
            dot.widthAnchor.constraint(equalToConstant: 6),
            dot.heightAnchor.constraint(equalToConstant: 6),
            header.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 8),
            header.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -8),
            header.topAnchor.constraint(equalTo: topAnchor, constant: 8),
            aperture.centerXAnchor.constraint(equalTo: centerXAnchor),
            aperture.centerYAnchor.constraint(equalTo: centerYAnchor, constant: 9),
            bottomBar.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 10),
            bottomBar.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -10),
            detail.leadingAnchor.constraint(equalTo: bottomBar.leadingAnchor, constant: 10),
            detail.trailingAnchor.constraint(equalTo: bottomBar.trailingAnchor, constant: -10),
            detail.topAnchor.constraint(equalTo: bottomBar.topAnchor, constant: 6),
            detail.bottomAnchor.constraint(equalTo: bottomBar.bottomAnchor, constant: -6)
        ])
        display(CaptureSnapshot())
    }

    required init?(coder: NSCoder) { fatalError("Use init()") }

    func display(_ snapshot: CaptureSnapshot) {
        let live = snapshot.image != nil
        image.image = snapshot.image
        aperture.isHidden = live
        bottomBar.isHidden = !live
        state.text = live ? "LIVE" : "STANDBY"
        state.textColor = live ? mint : UIColor.white.withAlphaComponent(0.8)
        dot.backgroundColor = state.textColor
        if live {
            detail.text = "\(snapshot.width) × \(snapshot.height)   ·   \(snapshot.videoFrames) frames"
        }
    }
}

private final class LevelMeter: UIView {
    var level: CGFloat = 0 { didSet { setNeedsDisplay() } }

    override func draw(_ rect: CGRect) {
        for index in 0..<12 {
            let progress = CGFloat(index + 1) / 12
            let height = 6 + progress * 20
            let width: CGFloat = 3
            let x = CGFloat(index) * 6
            let bar = UIBezierPath(roundedRect: CGRect(x: x, y: (bounds.height - height) / 2, width: width, height: height), cornerRadius: 1.5)
            (level >= progress ? teal : border).setFill()
            bar.fill()
        }
    }
}

private final class LabController: UIViewController, PKCanvasViewDelegate {
    private let capture = MediaCapture()
    private let camera = CameraCard()
    private let meter = LevelMeter()
    private let packets = label("Waiting for audio", font: .monospacedDigitSystemFont(ofSize: 12, weight: .medium), color: muted)
    private let canvas = PKCanvasView()
    private let pencilMetrics = label("", font: .monospacedDigitSystemFont(ofSize: 11, weight: .medium), color: muted)
    private let clearButton = UIButton(type: .system)
    private let prompt = UIView()
    private let scroll = UIScrollView()
    private var cameraHeight: NSLayoutConstraint!
    private var pageHeight: NSLayoutConstraint!
    private var topPadding: NSLayoutConstraint!
    private var bottomPadding: NSLayoutConstraint!
    private var report = LabReport()
    private var lastReport: LabReport?
    private var drawingNeedsUpdate = true
    private var nextReportTime: TimeInterval = 0
    private let reportURL = URL.documentsDirectory.appendingPathComponent("apploop-lab.json")
    private var timer: Timer?
    private var sdkObserver: NSObjectProtocol?

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = paper
        view.tintColor = teal
        buildLayout()

        let pencil = PencilObserver()
        pencil.allowedTouchTypes = [NSNumber(value: UITouch.TouchType.pencil.rawValue)]
        pencil.cancelsTouchesInView = false
        pencil.delaysTouchesBegan = false
        pencil.delaysTouchesEnded = false
        pencil.onPencil = { [weak self] count in self?.report.nativePencilCount += count }
        canvas.addGestureRecognizer(pencil)
        sdkObserver = NotificationCenter.default.addObserver(forName: Notification.Name("AppLoopPencilPoint"), object: nil, queue: .main) { [weak self] _ in
            self?.report.sdkCount += 1
        }

        refresh()
        let timer = Timer(timeInterval: 0.12, repeats: true) { [weak self] _ in self?.refresh() }
        timer.tolerance = 0.02
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
        capture.start()
    }

    deinit {
        timer?.invalidate()
        if let sdkObserver { NotificationCenter.default.removeObserver(sdkObserver) }
    }

    override func viewWillLayoutSubviews() {
        super.viewWillLayoutSubviews()
        let viewport = view.safeAreaLayoutGuide.layoutFrame.size
        let wide = viewport.width >= 630
        let compact = viewport.height < 700
        cameraHeight.constant = wide ? (compact ? 165 : 264) : (compact ? 158 : 198)
        pageHeight.constant = wide && !compact ? 300 : 218
        topPadding.constant = wide ? 21 : 12
        bottomPadding.constant = wide ? -18 : -10
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        scroll.isScrollEnabled = scroll.contentSize.height > scroll.bounds.height + 1
    }

    private func buildLayout() {
        let wordmark = label("APPLOOP", font: .monospacedSystemFont(ofSize: 12, weight: .semibold), color: teal)
        let title = label("Input Lab", font: .systemFont(ofSize: 40, weight: .bold))
        let header = stack([wordmark, title], axis: .vertical, spacing: 3)
        title.accessibilityTraits.insert(.header)

        let page = makePage()
        let microphone = makeMicrophoneCard()
        let content = stack([header, camera, microphone, page], axis: .vertical, spacing: 14)
        #if DEBUG
        if let runtime = RuntimeDemo.start() { content.insertArrangedSubview(runtime, at: 1) }
        #endif
        content.setCustomSpacing(16, after: header)
        content.setCustomSpacing(18, after: microphone)
        place(scroll, in: view)
        place(content, in: scroll)
        scroll.alwaysBounceVertical = false
        scroll.contentInsetAdjustmentBehavior = .never
        scroll.showsVerticalScrollIndicator = false
        scroll.panGestureRecognizer.allowedTouchTypes = [NSNumber(value: UITouch.TouchType.direct.rawValue)]

        let contentGuide = scroll.contentLayoutGuide
        let viewport = scroll.frameLayoutGuide
        let safe = view.safeAreaLayoutGuide
        let width = content.widthAnchor.constraint(equalTo: viewport.widthAnchor, constant: -36)
        width.priority = .defaultHigh
        let viewportHeight = contentGuide.heightAnchor.constraint(equalTo: viewport.heightAnchor)
        viewportHeight.priority = .defaultLow
        cameraHeight = camera.heightAnchor.constraint(equalToConstant: 198)
        pageHeight = page.heightAnchor.constraint(greaterThanOrEqualToConstant: 218)
        topPadding = content.topAnchor.constraint(equalTo: contentGuide.topAnchor, constant: 12)
        bottomPadding = content.bottomAnchor.constraint(equalTo: contentGuide.bottomAnchor, constant: -10)
        NSLayoutConstraint.activate([
            scroll.leadingAnchor.constraint(equalTo: safe.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: safe.trailingAnchor),
            scroll.topAnchor.constraint(equalTo: safe.topAnchor),
            scroll.bottomAnchor.constraint(equalTo: safe.bottomAnchor),
            contentGuide.widthAnchor.constraint(equalTo: viewport.widthAnchor),
            contentGuide.heightAnchor.constraint(greaterThanOrEqualTo: viewport.heightAnchor),
            content.centerXAnchor.constraint(equalTo: contentGuide.centerXAnchor),
            content.widthAnchor.constraint(lessThanOrEqualToConstant: 860),
            width, viewportHeight, cameraHeight, pageHeight, topPadding, bottomPadding
        ])
    }

    private func makeMicrophoneCard() -> UIView {
        let icon = symbol("mic", size: 19, tint: teal)
        let title = label("Microphone", font: .systemFont(ofSize: 15, weight: .semibold))
        let labels = stack([title, packets], axis: .vertical, spacing: 3)
        packets.accessibilityIdentifier = "microphonePacketCount"
        let row = stack([icon, labels, UIView(), meter], axis: .horizontal, spacing: 10)
        row.alignment = .center
        row.isLayoutMarginsRelativeArrangement = true
        row.directionalLayoutMargins = NSDirectionalEdgeInsets(top: 10, leading: 15, bottom: 10, trailing: 15)
        row.layer.cornerRadius = 15
        row.layer.borderWidth = 1
        row.layer.borderColor = border.cgColor
        row.backgroundColor = .white
        NSLayoutConstraint.activate([
            icon.widthAnchor.constraint(equalToConstant: 24),
            meter.widthAnchor.constraint(equalToConstant: 69),
            meter.heightAnchor.constraint(equalToConstant: 28)
        ])
        return row
    }

    private func makePage() -> UIView {
        let title = label("Sketch pad", font: .systemFont(ofSize: 17, weight: .semibold))
        title.accessibilityTraits.insert(.header)

        var configuration = UIButton.Configuration.filled()
        configuration.title = "Clear"
        configuration.baseForegroundColor = teal
        configuration.baseBackgroundColor = UIColor(red: 0.90, green: 0.96, blue: 0.93, alpha: 1)
        configuration.cornerStyle = .capsule
        configuration.contentInsets = NSDirectionalEdgeInsets(top: 8, leading: 16, bottom: 8, trailing: 16)
        clearButton.configuration = configuration
        clearButton.accessibilityIdentifier = "clearDrawing"
        clearButton.addTarget(self, action: #selector(clearDrawing), for: .touchUpInside)

        pencilMetrics.isHidden = true
        pencilMetrics.adjustsFontSizeToFitWidth = true
        pencilMetrics.minimumScaleFactor = 0.8
        let labels = stack([title, pencilMetrics], axis: .vertical, spacing: 2)
        let heading = stack([labels, UIView(), clearButton], axis: .horizontal, spacing: 8)
        heading.alignment = .center
        heading.isLayoutMarginsRelativeArrangement = true
        heading.directionalLayoutMargins = NSDirectionalEdgeInsets(top: 4, leading: 2, bottom: 3, trailing: 2)
        clearButton.heightAnchor.constraint(greaterThanOrEqualToConstant: 44).isActive = true

        let surface = UIView()
        surface.backgroundColor = .white
        surface.layer.borderWidth = 1
        surface.layer.borderColor = border.cgColor
        surface.layer.cornerRadius = 17
        surface.clipsToBounds = true

        let dots = DottedPaper()
        dots.isOpaque = false
        dots.backgroundColor = .clear
        dots.contentMode = .redraw
        fill(dots, in: surface)

        canvas.backgroundColor = .clear
        canvas.isOpaque = false
        canvas.delegate = self
        canvas.drawingPolicy = .anyInput
        canvas.tool = PKInkingTool(.pen, color: navy, width: 5)
        canvas.isScrollEnabled = false
        canvas.accessibilityIdentifier = "pencilCanvas"
        fill(canvas, in: surface)

        prompt.isUserInteractionEnabled = false
        prompt.isAccessibilityElement = false
        let pen = symbol("pencil.tip", size: 27, tint: teal)
        let instruction = label("Make a mark", font: .systemFont(ofSize: 15, weight: .medium), color: muted)
        let promptContent = stack([pen, instruction], axis: .vertical, spacing: 9)
        promptContent.alignment = .center
        fill(promptContent, in: prompt)
        place(prompt, in: surface)
        NSLayoutConstraint.activate([
            prompt.centerXAnchor.constraint(equalTo: surface.centerXAnchor),
            prompt.centerYAnchor.constraint(equalTo: surface.centerYAnchor)
        ])
        return stack([heading, surface], axis: .vertical, spacing: 4)
    }

    @objc private func clearDrawing() {
        canvas.drawing = PKDrawing()
        drawingNeedsUpdate = true
        updateDrawing()
    }

    func canvasViewDrawingDidChange(_ canvasView: PKCanvasView) {
        drawingNeedsUpdate = true
    }

    private func updateDrawing() {
        let strokes = canvas.drawing.strokes
        // The bridge can also replace the drawing directly. A changed count catches inserts and removals
        // even if they have not been reported by the delegate yet.
        guard drawingNeedsUpdate || strokes.count != report.strokeCount else { return }
        drawingNeedsUpdate = false
        report.strokeCount = strokes.count
        report.pointCount = strokes.reduce(0) { $0 + $1.path.count }
        report.updatePencilMetrics(strokes.last?.path)
        prompt.isHidden = !strokes.isEmpty
        pencilMetrics.isHidden = strokes.isEmpty
        let pressure = Int((Double(report.forceMaxPermille) / 10).rounded())
        let degreesPerMilliradian = 180.0 / (1_000 * Double.pi)
        let low = Int((Double(report.altitudeMinMrad) * degreesPerMilliradian).rounded())
        let high = Int((Double(report.altitudeMaxMrad) * degreesPerMilliradian).rounded())
        pencilMetrics.text = "Peak force \(pressure)% · Altitude \(low)–\(high)°"
    }

    private func refresh() {
        let now = ProcessInfo.processInfo.systemUptime
        let media = capture.snapshot(at: now)
        camera.display(media)
        meter.level = media.level
        packets.text = media.audioPackets == 0 ? "Waiting for audio" : "\(media.audioPackets) packets"

        report.videoFrames = media.videoFrames
        report.audioPackets = media.audioPackets
        report.width = media.width
        report.height = media.height
        report.sampleRate = media.sampleRate
        updateDrawing()
        guard now >= nextReportTime, report != lastReport, let data = try? JSONEncoder().encode(report) else { return }
        nextReportTime = now + 0.24
        do {
            try data.write(to: reportURL, options: .atomic)
            lastReport = report
        } catch {
            // Retry on the next refresh if the sandbox is temporarily unavailable.
        }
    }
}

UIApplicationMain(CommandLine.argc, CommandLine.unsafeArgv, nil, NSStringFromClass(InputLabApp.self))
