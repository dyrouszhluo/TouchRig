import Foundation
import FrameKit

private final class SingleFrameConsumer: FrameConsumer, @unchecked Sendable {
    private let lock = NSLock()
    private var received: FrameV1?

    func receive(frame: FrameV1) {
        lock.lock()
        received = frame
        lock.unlock()
    }

    func take() -> FrameV1? {
        lock.lock()
        defer { lock.unlock() }
        return received
    }
}

private final class ErrorBox: @unchecked Sendable {
    private let lock = NSLock()
    private var error: Error?
    func set(_ err: Error) {
        lock.lock()
        error = err
        lock.unlock()
    }
    func get() -> Error? {
        lock.lock()
        defer { lock.unlock() }
        return error
    }
}

private struct TransportFileReport: Codable {
    let status: String
    let inputPath: String
    let outputPath: String
    let width: UInt32
    let height: UInt32
    let bytesPerRow: UInt32
    let bytes: Int
    let seq: UInt64
    let generation: UInt32
    let ptsNs: UInt64
    let inputSha256: String
    let outputSha256: String
    let identical: Bool
    let peakResidentBytes: UInt64
}

func printUsage() {
    let text = """
    Usage:
      frame-cli transport-file --input <in.bgra> --output <out.bgra> [--width 640] [--height 480] [--stride 2560] [--socket <path>]
      frame-cli generate-sample --output <out.bgra> [--frame-index 0]
    """
    fputs(text + "\n", stderr)
}

func parseArgs(_ args: [String]) -> [String: String] {
    var result: [String: String] = [:]
    var i = 0
    while i < args.count {
        let key = args[i]
        if key.hasPrefix("--"), i + 1 < args.count {
            result[key] = args[i + 1]
            i += 2
        } else {
            i += 1
        }
    }
    return result
}

func runTransportFile(options: [String: String]) throws {
    guard let inputPath = options["--input"], let outputPath = options["--output"] else {
        printUsage()
        exit(2)
    }
    let width = UInt32(options["--width"] ?? "640") ?? 640
    let height = UInt32(options["--height"] ?? "480") ?? 480
    let stride = UInt32(options["--stride"] ?? String(width * 4)) ?? (width * 4)

    let inputURL = URL(fileURLWithPath: inputPath)
    let outputURL = URL(fileURLWithPath: outputPath)
    let inputData = try Data(contentsOf: inputURL)

    let desc = FrameDescriptor(
        streamId: 1,
        generation: 1,
        seq: 1,
        ptsNs: MonotonicClock.nowNanoseconds(),
        width: width,
        height: height,
        bytesPerRow: stride,
        pixelFormat: .bgra,
        orientation: .up,
        mirrored: false,
        payloadLength: UInt32(inputData.count)
    )
    let frame = try FrameV1(descriptor: desc, data: inputData)

    let socketPath = options["--socket"] ?? "/tmp/apploop-frame-\(getpid())-\(UUID().uuidString.prefix(8)).sock"
    let server = UnixSocketFrameServer(socketPath: socketPath, mode: .reliable)
    try server.start()
    defer { server.stop() }

    let client = UnixSocketFrameClient(socketPath: socketPath)
    let consumer = SingleFrameConsumer()
    let doneSem = DispatchSemaphore(value: 0)
    let clientError = ErrorBox()

    let consumerThread = Thread {
        do {
            try client.connect()
            try client.pump(to: consumer, maxFrames: 1)
            client.disconnect()
        } catch {
            clientError.set(error)
        }
        doneSem.signal()
    }
    consumerThread.start()

    guard server.waitForClient(timeoutSeconds: 5.0) else {
        throw FrameError.socketError("Timed out waiting for consumer connection")
    }
    try server.publish(frame: frame)
    _ = doneSem.wait(timeout: .now() + 5.0)

    if let err = clientError.get() {
        throw err
    }
    guard let received = consumer.take() else {
        throw FrameError.eof
    }

    try FileManager.default.createDirectory(
        at: outputURL.deletingLastPathComponent(),
        withIntermediateDirectories: true
    )
    try received.data.write(to: outputURL, options: .atomic)

    let identical = (received.data == inputData) && (received.sha256Hex == frame.sha256Hex)
    let report = TransportFileReport(
        status: identical ? "ok" : "mismatch",
        inputPath: inputURL.path,
        outputPath: outputURL.path,
        width: received.descriptor.width,
        height: received.descriptor.height,
        bytesPerRow: received.descriptor.bytesPerRow,
        bytes: received.data.count,
        seq: received.descriptor.seq,
        generation: received.descriptor.generation,
        ptsNs: received.descriptor.ptsNs,
        inputSha256: frame.sha256Hex,
        outputSha256: received.sha256Hex,
        identical: identical,
        peakResidentBytes: max(server.snapshotStats().peakResidentBytes, client.snapshotStats().peakResidentBytes)
    )
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    let json = try encoder.encode(report)
    if let text = String(data: json, encoding: .utf8) {
        print(text)
    }
    if !identical {
        exit(1)
    }
}

func runGenerateSample(options: [String: String]) throws {
    guard let outputPath = options["--output"] else {
        printUsage()
        exit(2)
    }
    let idx = Int(options["--frame-index"] ?? "0") ?? 0
    let data = ColorBarVideo.makeColorBarBGRA(frameIndex: idx)
    let url = URL(fileURLWithPath: outputPath)
    try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
    try data.write(to: url, options: .atomic)
    print("Wrote \(data.count) bytes (640x480 BGRA) to \(url.path)")
}

let args = Array(CommandLine.arguments.dropFirst())
guard let subcommand = args.first else {
    printUsage()
    exit(2)
}
let options = parseArgs(Array(args.dropFirst()))

do {
    switch subcommand {
    case "transport-file":
        try runTransportFile(options: options)
    case "generate-sample":
        try runGenerateSample(options: options)
    default:
        printUsage()
        exit(2)
    }
} catch {
    fputs("Error: \(error.localizedDescription)\n", stderr)
    exit(1)
}
