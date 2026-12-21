import SwiftUI
import UIKit

enum ScanLoginState: Equatable {
    case idle
    case scanning
    case loading
    case loggedIn
    case failed(String)
}

@MainActor
final class ScanLoginViewModel: ObservableObject {
    @Published private(set) var state: ScanLoginState = .idle

    private let scanner = ScannerSession()
    private let client = LoginClient()
    private var loginTask: Task<Void, Never>?

    func startScanning() {
        loginTask?.cancel()
        loginTask = nil
        state = .scanning
        scanner.start(
            onDecode: { [weak self] code in
                Task { @MainActor in
                    self?.submit(code: code)
                }
            },
            onFailure: { [weak self] error in
                self?.state = .failed(error.localizedDescription)
            }
        )
    }

    private func submit(code: String) {
        state = .loading
        loginTask = Task { [weak self] in
            guard let self else { return }
            do {
                try await self.client.login(code: code)
                self.state = .loggedIn
            } catch LoginError.invalidURL {
                self.state = .failed("Local login endpoint is not configured.")
            } catch LoginError.httpStatus(let status) {
                #if APPLOOP_BUGGY
                if status >= 500 {
                    // Intentional bug: server 5xx leaves UI stuck in loading state.
                    return
                }
                #endif
                self.state = .failed("Sign-in failed (HTTP \(status)).")
            } catch {
                self.state = .failed("Unable to reach sign-in service.")
            }
        }
    }
}

private struct ActionButton: UIViewRepresentable {
    let title: String
    let systemImage: String
    let identifier: String
    let action: () -> Void

    final class Coordinator: NSObject {
        var action: () -> Void
        init(action: @escaping () -> Void) { self.action = action }
        @objc func tapped() { action() }
    }

    func makeCoordinator() -> Coordinator { Coordinator(action: action) }

    func makeUIView(context: Context) -> UIButton {
        let button = UIButton(type: .system)
        button.addTarget(context.coordinator, action: #selector(Coordinator.tapped), for: .touchUpInside)
        button.setContentHuggingPriority(.required, for: .vertical)
        button.setContentHuggingPriority(.required, for: .horizontal)
        configure(button)
        return button
    }

    func updateUIView(_ uiView: UIButton, context: Context) {
        context.coordinator.action = action
        configure(uiView)
    }

    static func dismantleUIView(_ uiView: UIButton, coordinator: Coordinator) {
        uiView.accessibilityIdentifier = nil
    }

    private func configure(_ button: UIButton) {
        var config = UIButton.Configuration.filled()
        config.title = title
        config.image = UIImage(systemName: systemImage)
        config.imagePadding = 8
        config.baseBackgroundColor = .systemIndigo
        config.baseForegroundColor = .white
        config.cornerStyle = .large
        config.contentInsets = NSDirectionalEdgeInsets(top: 13, leading: 22, bottom: 13, trailing: 22)
        button.configuration = config
        button.isAccessibilityElement = true
        button.accessibilityIdentifier = identifier
        button.sizeToFit()
    }
}

private struct StatusLabel: UIViewRepresentable {
    let text: String
    let systemImage: String?
    let font: UIFont
    let color: UIColor
    let identifier: String

    func makeUIView(context: Context) -> UILabel {
        let label = UILabel()
        label.numberOfLines = 0
        label.textAlignment = .center
        label.setContentHuggingPriority(.required, for: .vertical)
        label.setContentCompressionResistancePriority(.required, for: .vertical)
        configure(label)
        return label
    }

    func updateUIView(_ uiView: UILabel, context: Context) {
        configure(uiView)
    }

    static func dismantleUIView(_ uiView: UILabel, coordinator: ()) {
        uiView.accessibilityIdentifier = nil
    }

    private func configure(_ label: UILabel) {
        if let systemImage,
           let image = UIImage(systemName: systemImage)?.withTintColor(color, renderingMode: .alwaysOriginal) {
            let attachment = NSTextAttachment(image: image)
            let result = NSMutableAttributedString(attachment: attachment)
            result.append(NSAttributedString(string: " \(text)", attributes: [.font: font, .foregroundColor: color]))
            label.attributedText = result
        } else {
            label.attributedText = nil
            label.font = font
            label.textColor = color
            label.text = text
        }
        label.isAccessibilityElement = true
        label.accessibilityLabel = text
        label.accessibilityIdentifier = identifier
        label.sizeToFit()
    }
}

private struct LoadingSpinner: UIViewRepresentable {
    let identifier: String

    func makeUIView(context: Context) -> UIActivityIndicatorView {
        let spinner = UIActivityIndicatorView(style: .medium)
        spinner.color = .systemIndigo
        spinner.isAccessibilityElement = true
        spinner.accessibilityIdentifier = identifier
        spinner.startAnimating()
        return spinner
    }

    func updateUIView(_ uiView: UIActivityIndicatorView, context: Context) {
        uiView.accessibilityIdentifier = identifier
        if !uiView.isAnimating { uiView.startAnimating() }
    }

    static func dismantleUIView(_ uiView: UIActivityIndicatorView, coordinator: ()) {
        uiView.stopAnimating()
        uiView.accessibilityIdentifier = nil
    }
}

private struct ScanReticleView: View {
    let active: Bool

    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 20, style: .continuous)
                .fill(Color.indigo.opacity(active ? 0.08 : 0.04))
            Canvas { context, size in
                let pad: CGFloat = 20
                let len: CGFloat = 24
                var path = Path()
                path.move(to: CGPoint(x: pad, y: pad + len))
                path.addLine(to: CGPoint(x: pad, y: pad))
                path.addLine(to: CGPoint(x: pad + len, y: pad))
                path.move(to: CGPoint(x: size.width - pad - len, y: pad))
                path.addLine(to: CGPoint(x: size.width - pad, y: pad))
                path.addLine(to: CGPoint(x: size.width - pad, y: pad + len))
                path.move(to: CGPoint(x: pad, y: size.height - pad - len))
                path.addLine(to: CGPoint(x: pad, y: size.height - pad))
                path.addLine(to: CGPoint(x: pad + len, y: size.height - pad))
                path.move(to: CGPoint(x: size.width - pad - len, y: size.height - pad))
                path.addLine(to: CGPoint(x: size.width - pad, y: size.height - pad))
                path.addLine(to: CGPoint(x: size.width - pad, y: size.height - pad - len))

                let color: Color = active ? .teal : .indigo
                context.stroke(path, with: .color(color), style: StrokeStyle(lineWidth: 3.5, lineCap: .round, lineJoin: .round))
            }
            if active {
                Rectangle()
                    .fill(Color.teal.opacity(0.65))
                    .frame(height: 2)
                    .padding(.horizontal, 28)
            }
        }
        .frame(width: 148, height: 148)
    }
}

struct ContentView: View {
    @StateObject private var viewModel = ScanLoginViewModel()

    var body: some View {
        VStack(alignment: .leading, spacing: 28) {
            VStack(alignment: .leading, spacing: 6) {
                Text("WORKSTATION ACCESS")
                    .font(.caption.weight(.semibold))
                    .tracking(1.4)
                    .foregroundStyle(.teal)
                Text("Scan to Sign In")
                    .font(.largeTitle.weight(.semibold))
                    .foregroundStyle(.primary)
            }

            Spacer(minLength: 8)

            VStack(spacing: 20) {
                ScanReticleView(active: viewModel.state == .scanning)

                switch viewModel.state {
                case .idle:
                    Text("Align the QR code on your desktop screen to verify this session.")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                    ActionButton(
                        title: "Start Scan",
                        systemImage: "qrcode.viewfinder",
                        identifier: "scanButton"
                    ) {
                        viewModel.startScanning()
                    }
                    .fixedSize()

                case .scanning:
                    StatusLabel(
                        text: "Looking for QR code…",
                        systemImage: "viewfinder",
                        font: .preferredFont(forTextStyle: .callout),
                        color: .systemTeal,
                        identifier: "scanningIndicator"
                    )
                    .fixedSize()

                case .loading:
                    VStack(spacing: 10) {
                        LoadingSpinner(identifier: "loadingIndicator")
                            .fixedSize()
                        Text("Verifying session…")
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                    }

                case .loggedIn:
                    StatusLabel(
                        text: "Session Verified",
                        systemImage: "checkmark.seal.fill",
                        font: .preferredFont(forTextStyle: .headline),
                        color: .systemTeal,
                        identifier: "loggedIn"
                    )
                    .fixedSize()

                case .failed(let message):
                    VStack(spacing: 14) {
                        Text(message)
                            .font(.subheadline)
                            .foregroundStyle(.red)
                            .multilineTextAlignment(.center)
                        ActionButton(
                            title: "Scan Again",
                            systemImage: "arrow.clockwise",
                            identifier: "retryButton"
                        ) {
                            viewModel.startScanning()
                        }
                        .fixedSize()
                    }
                }
            }
            .frame(maxWidth: .infinity)
            .padding(24)
            .background(
                RoundedRectangle(cornerRadius: 24, style: .continuous)
                    .fill(Color(.secondarySystemBackground))
            )

            Spacer(minLength: 8)
        }
        .padding(24)
    }
}
