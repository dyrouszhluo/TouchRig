import SwiftUI

@main struct PencilPadApp: App {
    var body: some Scene {
        WindowGroup { PadScreen() }
    }
}

struct PadScreen: View {
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var model = PadModel()
    @State private var pairingText = ""
    @FocusState private var pairingFocused: Bool

    var body: some View {
        GeometryReader { geometry in
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    header
                    pairing
                    canvas(height: max(260, geometry.size.height * 0.43))
                    controls
                    receipt
                }
                .frame(maxWidth: 1040)
                .padding(24)
                .frame(maxWidth: .infinity)
            }
            .background(Color(uiColor: .systemGroupedBackground))
        }
        .overlay {
            if scenePhase != .active { Color(uiColor: .systemBackground).ignoresSafeArea() }
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .background {
                pairingText = ""
                pairingFocused = false
                model.disconnect()
            }
        }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(verbatim: "AppLoop Pencil Pad")
                .font(.system(.largeTitle, design: .rounded, weight: .bold))
                .accessibilityAddTraits(.isHeader)
            Text("Draw on iPad with Apple Pencil and send strokes to the simulator canvas.")
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private var pairing: some View {
        VStack(alignment: .leading, spacing: 12) {
            if !model.hasLink {
                Text("Studio pairing link").font(.headline)
                SecureField("Paste the link from Studio", text: $pairingText)
                    .font(.system(.body, design: .monospaced))
                    .textFieldStyle(.roundedBorder)
                    .autocorrectionDisabled()
                    .textInputAutocapitalization(.never)
                    .keyboardType(.URL)
                    .focused($pairingFocused)
                    .accessibilityLabel(Text("Studio pairing link"))
                Button("Connect", systemImage: "link", action: connect)
                    .buttonStyle(.borderedProminent)
                    .disabled(pairingText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 14) { status; Spacer(); connectionControls }
                VStack(alignment: .leading, spacing: 12) { status; connectionControls }
            }
            Text(model.feedback)
                .fixedSize(horizontal: false, vertical: true)
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(18)
        .background(Color(uiColor: .secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 20))
    }

    private var status: some View {
        Label(statusTitle, systemImage: model.state == .paired ? "checkmark.circle.fill" : "link.circle")
            .font(.headline)
            .foregroundStyle(model.state == .paired ? Color.teal : Color.primary)
    }

    @ViewBuilder private var connectionControls: some View {
        if model.hasLink {
            if model.remaining > 0 {
                let time = "\(model.remaining / 60):\(String(format: "%02d", model.remaining % 60))"
                Text("\(time) left").monospacedDigit().foregroundStyle(.secondary)
            }
            Button("Disconnect", role: .destructive, action: model.disconnect)
                .buttonStyle(.bordered)
        }
    }

    private var statusTitle: LocalizedStringKey {
        switch model.state {
        case .disconnected: "Disconnected"
        case .connecting: "Connecting"
        case .paired: "Paired"
        case .canvasUnavailable: "Canvas unavailable"
        case .expired: "Link expired"
        case .interrupted: "Connection interrupted"
        }
    }

    private func canvas(height: CGFloat) -> some View {
        PencilCanvas(model: model)
            .frame(height: height)
            .overlay {
                if !model.canDraw {
                    Label("Pair to start drawing", systemImage: "applepencil.tip")
                        .font(.headline)
                        .padding(14)
                        .background(.regularMaterial, in: Capsule())
                        .allowsHitTesting(false)
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: 20))
            .overlay { RoundedRectangle(cornerRadius: 20).strokeBorder(Color.secondary.opacity(0.25)) }
    }

    private var controls: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: 12) { actionButtons }
            VStack(alignment: .leading, spacing: 12) { actionButtons }
        }
        .buttonStyle(.bordered)
        .controlSize(.large)
    }

    @ViewBuilder private var actionButtons: some View {
        Button("Undo", systemImage: "arrow.uturn.backward") { model.manage(.undo) }
            .disabled(!model.canManage || !model.canDraw)
        Button("Clear", systemImage: "trash", role: .destructive) { model.manage(.clear) }
            .disabled(!model.canManage || !model.canDraw)
        Button("Refresh canvas", systemImage: "arrow.clockwise") { model.manage(.status) }
            .disabled(!model.canManage)
    }

    private var receipt: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Simulator receipt").font(.headline).accessibilityAddTraits(.isHeader)
            Text("Delivery layer: PencilKit document").foregroundStyle(.secondary)
            Grid(alignment: .leading, horizontalSpacing: 20, verticalSpacing: 6) {
                metric("Canvas strokes", model.receipt?.strokeCount)
                metric("Injected strokes", model.receipt?.injectedStrokeCount)
                metric("Latest stroke samples", model.latestSampleCount)
                metric("Latest stroke SDK posts", model.latestPostedCount)
                metric("Confirmed hover commands", model.hasLink ? model.confirmedHoverCount : nil)
                metric("Confirmed cancellations", model.hasLink ? model.confirmedCancelCount : nil)
            }
            if model.pending > 0 {
                Text("\(model.pending) awaiting receipt").foregroundStyle(.secondary).monospacedDigit()
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(18)
        .background(Color(uiColor: .secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 20))
    }

    private func metric(_ title: LocalizedStringKey, _ value: Int?) -> some View {
        GridRow {
            Text(title).foregroundStyle(.secondary)
            Text(value.map { $0.formatted() } ?? "—").monospacedDigit()
        }
        .accessibilityElement(children: .combine)
    }

    private func connect() {
        let input = pairingText
        pairingText = ""
        pairingFocused = false
        model.connect(input)
    }
}
