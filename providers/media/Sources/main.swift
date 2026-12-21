import AVFoundation
import CoreGraphics
import CoreImage
import CoreMedia
import CoreVideo
import Foundation
import ImageIO
import Vision

// MARK: - Atomic file I/O

func writeAtomic(data: Data, to path: String) throws {
    let url = URL(fileURLWithPath: path)
    let dir = url.deletingLastPathComponent()
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    let tmp = dir.appendingPathComponent(".\(url.lastPathComponent).tmp.\(ProcessInfo.processInfo.processIdentifier).\(UUID().uuidString)")
    try data.write(to: tmp, options: [])
    if rename(tmp.path, url.path) != 0 {
        let err = errno
        try? FileManager.default.removeItem(at: tmp)
        throw NSError(domain: NSPOSIXErrorDomain, code: Int(err), userInfo: [
            NSLocalizedDescriptionKey: "rename failed (\(err)) for \(path)"
        ])
    }
}

// MARK: - BGRA Canvas & Rendering

let defaultWidth = 640
let defaultHeight = 480

func makeBlankBGRA(width: Int, height: Int, gray: UInt8 = 240) -> Data {
    let count = width * height * 4
    var bytes = [UInt8](repeating: gray, count: count)
    var i = 3
    while i < count {
        bytes[i] = 255
        i += 4
    }
    return Data(bytes)
}

func makeBGRAContext(width: Int, height: Int, buffer: UnsafeMutableRawPointer) -> CGContext? {
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    let bitmapInfo = CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.premultipliedFirst.rawValue
    return CGContext(
        data: buffer,
        width: width,
        height: height,
        bitsPerComponent: 8,
        bytesPerRow: width * 4,
        space: colorSpace,
        bitmapInfo: bitmapInfo
    )
}

func renderQRBGRA(text: String, width: Int, height: Int) throws -> Data {
    if text == "-" {
        return makeBlankBGRA(width: width, height: height)
    }

    guard let filter = CIFilter(name: "CIQRCodeGenerator") else {
        throw NSError(domain: "AppLoopMedia", code: 1, userInfo: [
            NSLocalizedDescriptionKey: "CIQRCodeGenerator unavailable"
        ])
    }
    filter.setValue(Data(text.utf8), forKey: "inputMessage")
    filter.setValue("M", forKey: "inputCorrectionLevel")

    guard let outputImage = filter.outputImage else {
        throw NSError(domain: "AppLoopMedia", code: 2, userInfo: [
            NSLocalizedDescriptionKey: "Failed to generate QR image"
        ])
    }

    let ciContext = CIContext(options: [.cacheIntermediates: false])
    var qrCG = ciContext.createCGImage(outputImage, from: outputImage.extent)
    if qrCG == nil {
        let swContext = CIContext(options: [.useSoftwareRenderer: true, .cacheIntermediates: false])
        qrCG = swContext.createCGImage(outputImage, from: outputImage.extent)
    }
    guard let qrCG else {
        throw NSError(domain: "AppLoopMedia", code: 3, userInfo: [
            NSLocalizedDescriptionKey: "Failed to rasterize QR image"
        ])
    }

    var data = Data(count: width * height * 4)
    try data.withUnsafeMutableBytes { rawBuf in
        guard let base = rawBuf.baseAddress,
              let ctx = makeBGRAContext(width: width, height: height, buffer: base) else {
            throw NSError(domain: "AppLoopMedia", code: 4, userInfo: [
                NSLocalizedDescriptionKey: "Failed to create BGRA CGContext"
            ])
        }
        // White background with generous quiet zone
        ctx.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
        ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))

        let qrSide = floor(Double(min(width, height)) * 0.65)
        let x = floor((Double(width) - qrSide) / 2.0)
        let y = floor((Double(height) - qrSide) / 2.0)
        ctx.interpolationQuality = .none
        ctx.draw(qrCG, in: CGRect(x: x, y: y, width: qrSide, height: qrSide))
    }
    return data
}

func renderCGImageToBGRA(_ image: CGImage, width: Int, height: Int) throws -> Data {
    var data = Data(count: width * height * 4)
    try data.withUnsafeMutableBytes { rawBuf in
        guard let base = rawBuf.baseAddress,
              let ctx = makeBGRAContext(width: width, height: height, buffer: base) else {
            throw NSError(domain: "AppLoopMedia", code: 5, userInfo: [
                NSLocalizedDescriptionKey: "Failed to create BGRA CGContext"
            ])
        }
        ctx.setFillColor(CGColor(red: 0, green: 0, blue: 0, alpha: 1))
        ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))

        let imgW = Double(image.width)
        let imgH = Double(image.height)
        let scale = min(Double(width) / max(imgW, 1), Double(height) / max(imgH, 1))
        let drawW = imgW * scale
        let drawH = imgH * scale
        let x = (Double(width) - drawW) / 2.0
        let y = (Double(height) - drawH) / 2.0
        ctx.interpolationQuality = .high
        ctx.draw(image, in: CGRect(x: x, y: y, width: drawW, height: drawH))
    }
    return data
}

func loadCGImage(from path: String, videoTime: Double = 0.0) throws -> CGImage {
    let url = URL(fileURLWithPath: path)
    if let src = CGImageSourceCreateWithURL(url as CFURL, nil),
       let img = CGImageSourceCreateImageAtIndex(src, 0, nil) {
        return img
    }
    let asset = AVURLAsset(url: url)
    let generator = AVAssetImageGenerator(asset: asset)
    generator.appliesPreferredTrackTransform = true
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    let cmTime = CMTime(seconds: max(0.0, videoTime), preferredTimescale: 600)
    let sem = DispatchSemaphore(value: 0)
    final class Box: @unchecked Sendable {
        var image: CGImage?
        var error: Error?
    }
    let box = Box()
    generator.generateCGImageAsynchronously(for: cmTime) { img, _, err in
        box.image = img
        box.error = err
        sem.signal()
    }
    sem.wait()
    if let img = box.image {
        return img
    }
    throw box.error ?? NSError(domain: "AppLoopMedia", code: 8, userInfo: [
        NSLocalizedDescriptionKey: "Failed to extract video frame at \(videoTime)s"
    ])
}

// MARK: - Synthetic PCM16 LE & WAV

func generatePCM16LE(sampleCount: Int, sampleRate: Int, freq: Double, phase: inout Double, amplitude: Double = 0.25) -> Data {
    var data = Data(capacity: sampleCount * 2)
    let step = 2.0 * Double.pi * freq / Double(sampleRate)
    for _ in 0..<sampleCount {
        let s = sin(phase) * amplitude * Double(Int16.max)
        let clamped = max(Double(Int16.min), min(Double(Int16.max), s))
        var sample = Int16(clamped).littleEndian
        withUnsafeBytes(of: &sample) { data.append(contentsOf: $0) }
        phase += step
        if phase >= 2.0 * Double.pi {
            phase -= 2.0 * Double.pi
        }
    }
    return data
}

func wrapWAV(pcm16LE: Data, sampleRate: Int, channels: UInt16 = 1) -> Data {
    let bitsPerSample: UInt16 = 16
    let byteRate = UInt32(sampleRate) * UInt32(channels) * UInt32(bitsPerSample / 8)
    let blockAlign = channels * (bitsPerSample / 8)
    let dataSize = UInt32(pcm16LE.count)
    let chunkSize = UInt32(36) + dataSize

    var wav = Data(capacity: 44 + pcm16LE.count)
    func appendLE<T: FixedWidthInteger>(_ v: T) {
        var le = v.littleEndian
        withUnsafeBytes(of: &le) { wav.append(contentsOf: $0) }
    }

    wav.append(contentsOf: "RIFF".utf8)
    appendLE(chunkSize)
    wav.append(contentsOf: "WAVE".utf8)
    wav.append(contentsOf: "fmt ".utf8)
    appendLE(UInt32(16))          // PCM subchunk size
    appendLE(UInt16(1))           // AudioFormat = 1 (PCM)
    appendLE(channels)
    appendLE(UInt32(sampleRate))
    appendLE(byteRate)
    appendLE(blockAlign)
    appendLE(bitsPerSample)
    wav.append(contentsOf: "data".utf8)
    appendLE(dataSize)
    wav.append(pcm16LE)
    return wav
}

// MARK: - Decode BGRA QR (Vision CPU)

func decodeQRFromBGRA(path: String, width: Int, height: Int) throws -> [String] {
    let data = try Data(contentsOf: URL(fileURLWithPath: path))
    let expected = width * height * 4
    guard data.count == expected else {
        throw NSError(domain: "AppLoopMedia", code: 6, userInfo: [
            NSLocalizedDescriptionKey: "Expected \(expected) bytes for \(width)x\(height) BGRA, got \(data.count)"
        ])
    }

    var pixelBuffer: CVPixelBuffer?
    let attrs: [String: Any] = [
        kCVPixelBufferCGImageCompatibilityKey as String: true,
        kCVPixelBufferCGBitmapContextCompatibilityKey as String: true
    ]
    let status = CVPixelBufferCreate(
        kCFAllocatorDefault,
        width,
        height,
        kCVPixelFormatType_32BGRA,
        attrs as CFDictionary,
        &pixelBuffer
    )
    guard status == kCVReturnSuccess, let pb = pixelBuffer else {
        throw NSError(domain: "AppLoopMedia", code: 7, userInfo: [
            NSLocalizedDescriptionKey: "Failed to allocate CVPixelBuffer (\(status))"
        ])
    }

    CVPixelBufferLockBaseAddress(pb, [])
    if let dst = CVPixelBufferGetBaseAddress(pb) {
        let dstStride = CVPixelBufferGetBytesPerRow(pb)
        let srcStride = width * 4
        data.withUnsafeBytes { srcRaw in
            guard let srcBase = srcRaw.baseAddress else { return }
            for row in 0..<height {
                memcpy(dst.advanced(by: row * dstStride), srcBase.advanced(by: row * srcStride), srcStride)
            }
        }
    }
    CVPixelBufferUnlockBaseAddress(pb, [])

    let request = VNDetectBarcodesRequest()
    request.symbologies = [.qr]

    let handler = VNImageRequestHandler(cvPixelBuffer: pb, orientation: .up, options: [:])
    if (try? handler.perform([request])) != nil {
        let results = request.results ?? []
        return results.compactMap { $0.payloadStringValue }
    }

    // Fallback to CoreImage CIDetector if Vision fails (e.g. restricted headless sandbox)
    let ciImage = CIImage(cvPixelBuffer: pb)
    let ciCtx = CIContext(options: [.useSoftwareRenderer: true, .cacheIntermediates: false])
    if let detector = CIDetector(ofType: CIDetectorTypeQRCode, context: ciCtx, options: [CIDetectorAccuracy: CIDetectorAccuracyHigh]) {
        let features = detector.features(in: ciImage)
        return features.compactMap { ($0 as? CIQRCodeFeature)?.messageString }
    }
    return []
}

// MARK: - Real Device Capture (explicit opt-in only)

final class DeviceLiveCapture: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate, AVCaptureAudioDataOutputSampleBufferDelegate, @unchecked Sendable {
    let videoOutputPath: String
    let audioOutputPath: String?
    let width: Int
    let height: Int
    private let ciContext = CIContext(options: nil)
    private let queue = DispatchQueue(label: "dev.apploop.media.capture")
    private let session = AVCaptureSession()

    init(videoOutputPath: String, audioOutputPath: String?, width: Int, height: Int) {
        self.videoOutputPath = videoOutputPath
        self.audioOutputPath = audioOutputPath
        self.width = width
        self.height = height
    }

    func run(seconds: Double) throws {
        // Check/request video permission
        let videoStatus = AVCaptureDevice.authorizationStatus(for: .video)
        if videoStatus == .denied || videoStatus == .restricted {
            throw NSError(domain: "AppLoopMedia", code: 10, userInfo: [
                NSLocalizedDescriptionKey: "Camera permission denied or restricted"
            ])
        }
        if videoStatus == .notDetermined {
            let sem = DispatchSemaphore(value: 0)
            var granted = false
            AVCaptureDevice.requestAccess(for: .video) { ok in
                granted = ok
                sem.signal()
            }
            sem.wait()
            if !granted {
                throw NSError(domain: "AppLoopMedia", code: 11, userInfo: [
                    NSLocalizedDescriptionKey: "Camera permission not granted"
                ])
            }
        }

        if audioOutputPath != nil {
            let audioStatus = AVCaptureDevice.authorizationStatus(for: .audio)
            if audioStatus == .denied || audioStatus == .restricted {
                throw NSError(domain: "AppLoopMedia", code: 12, userInfo: [
                    NSLocalizedDescriptionKey: "Microphone permission denied or restricted"
                ])
            }
            if audioStatus == .notDetermined {
                let sem = DispatchSemaphore(value: 0)
                var granted = false
                AVCaptureDevice.requestAccess(for: .audio) { ok in
                    granted = ok
                    sem.signal()
                }
                sem.wait()
                if !granted {
                    throw NSError(domain: "AppLoopMedia", code: 13, userInfo: [
                        NSLocalizedDescriptionKey: "Microphone permission not granted"
                    ])
                }
            }
        }

        session.beginConfiguration()
        session.sessionPreset = .vga640x480

        guard let videoDevice = AVCaptureDevice.default(for: .video) else {
            throw NSError(domain: "AppLoopMedia", code: 14, userInfo: [
                NSLocalizedDescriptionKey: "No camera device available"
            ])
        }
        let videoInput = try AVCaptureDeviceInput(device: videoDevice)
        if session.canAddInput(videoInput) {
            session.addInput(videoInput)
        }
        let videoOut = AVCaptureVideoDataOutput()
        videoOut.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
        videoOut.alwaysDiscardsLateVideoFrames = true
        videoOut.setSampleBufferDelegate(self, queue: queue)
        if session.canAddOutput(videoOut) {
            session.addOutput(videoOut)
        }

        if audioOutputPath != nil, let audioDevice = AVCaptureDevice.default(for: .audio) {
            let audioInput = try AVCaptureDeviceInput(device: audioDevice)
            if session.canAddInput(audioInput) {
                session.addInput(audioInput)
            }
            let audioOut = AVCaptureAudioDataOutput()
            audioOut.audioSettings = [
                AVFormatIDKey: kAudioFormatLinearPCM,
                AVSampleRateKey: 16000,
                AVNumberOfChannelsKey: 1,
                AVLinearPCMBitDepthKey: 16,
                AVLinearPCMIsFloatKey: false,
                AVLinearPCMIsBigEndianKey: false,
                AVLinearPCMIsNonInterleaved: false
            ]
            audioOut.setSampleBufferDelegate(self, queue: queue)
            if session.canAddOutput(audioOut) {
                session.addOutput(audioOut)
            }
        }

        session.commitConfiguration()
        session.startRunning()
        defer { session.stopRunning() }

        let deadline = seconds > 0 ? Date().addingTimeInterval(seconds) : Date.distantFuture
        while !StopFlag.isStopped && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.05)
        }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        if output is AVCaptureVideoDataOutput {
            guard let pb = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
            let ci = CIImage(cvPixelBuffer: pb)
            if let cg = ciContext.createCGImage(ci, from: ci.extent),
               let bgra = try? renderCGImageToBGRA(cg, width: width, height: height) {
                try? writeAtomic(data: bgra, to: videoOutputPath)
            }
        } else if output is AVCaptureAudioDataOutput, let audioPath = audioOutputPath {
            guard let block = CMSampleBufferGetDataBuffer(sampleBuffer) else { return }
            var length = 0
            var pointer: UnsafeMutablePointer<Int8>?
            if CMBlockBufferGetDataPointer(block, atOffset: 0, lengthAtOffsetOut: nil, totalLengthOut: &length, dataPointerOut: &pointer) == kCMBlockBufferNoErr,
               let ptr = pointer, length > 0 {
                let pcm = Data(bytes: ptr, count: length)
                try? writeAtomic(data: pcm, to: audioPath)
            }
        }
    }
}

// MARK: - Signal Handling

enum StopFlag {
    nonisolated(unsafe) static var stopped: sig_atomic_t = 0
    static var isStopped: Bool { stopped != 0 }
}

func installSignalHandlers() {
    signal(SIGINT) { _ in StopFlag.stopped = 1 }
    signal(SIGTERM) { _ in StopFlag.stopped = 1 }
}

// MARK: - CLI Argument Parsing

struct CLIArgs {
    let flags: Set<String>
    let values: [String: String]

    static func parse(_ args: [String]) -> CLIArgs {
        var flags = Set<String>()
        var values = [String: String]()
        var i = 0
        while i < args.count {
            let a = args[i]
            if a.hasPrefix("--") {
                if i + 1 < args.count && !args[i + 1].hasPrefix("--") {
                    values[a] = args[i + 1]
                    i += 2
                } else {
                    flags.insert(a)
                    i += 1
                }
            } else {
                i += 1
            }
        }
        return CLIArgs(flags: flags, values: values)
    }

    func required(_ key: String) throws -> String {
        guard let v = values[key] else {
            throw NSError(domain: "AppLoopMedia", code: 2, userInfo: [
                NSLocalizedDescriptionKey: "Missing required option \(key)"
            ])
        }
        return v
    }

    func int(_ key: String, default def: Int) -> Int {
        guard let v = values[key], let n = Int(v), n > 0 else { return def }
        return n
    }

    func double(_ key: String, default def: Double) -> Double {
        guard let v = values[key], let n = Double(v) else { return def }
        return n
    }
}

func printUsage() {
    let msg = """
    Usage: apploop-media <command> [options]

    Commands:
      generate --code TEXT --output PATH [--width 640] [--height 480]
               Write one raw 640x480 BGRA frame. TEXT "-" writes a blank frame.
      audio    --output PATH [--seconds 1.0] [--freq 440] [--sample-rate 16000] [--format wav|pcm]
               Write synthetic mono 16-bit LE PCM (or WAV) audio.
      convert  --input PATH --output PATH [--time 0.0] [--width 640] [--height 480]
               Convert a still image or video frame to raw 640x480 BGRA.
      decode   --input PATH [--width 640] [--height 480]
               Decode QR codes from a raw BGRA frame (JSON output).
      live     --output PATH [--audio-output PATH] [--no-audio] [--seconds 2.0] [--fps 5]
               [--mode synthetic|file|device] [--prefix apploop-live] [--input PATH] [--allow-device]
               Stream atomically replaced single-frame BGRA + mono 16kHz PCM16 LE packets.
    """
    fputs(msg + "\n", stderr)
}

// MARK: - Main

@main
struct AppLoopMediaCLI {
    static func main() {
        installSignalHandlers()
        let rawArgs = Array(CommandLine.arguments.dropFirst())
        guard let cmd = rawArgs.first else {
            printUsage()
            exit(2)
        }
        let parsed = CLIArgs.parse(Array(rawArgs.dropFirst()))

        do {
            switch cmd {
            case "generate":
                let code = try parsed.required("--code")
                let output = try parsed.required("--output")
                let width = parsed.int("--width", default: defaultWidth)
                let height = parsed.int("--height", default: defaultHeight)
                let bgra = try renderQRBGRA(text: code, width: width, height: height)
                try writeAtomic(data: bgra, to: output)

            case "audio":
                let output = try parsed.required("--output")
                let seconds = max(0.01, parsed.double("--seconds", default: 1.0))
                let freq = parsed.double("--freq", default: 440.0)
                let sampleRate = parsed.int("--sample-rate", default: 16000)
                let fmt = parsed.values["--format"]?.lowercased()
                    ?? (output.lowercased().hasSuffix(".wav") ? "wav" : "pcm")
                var phase = 0.0
                let samples = max(1, Int(Double(sampleRate) * seconds))
                let pcm = generatePCM16LE(sampleCount: samples, sampleRate: sampleRate, freq: freq, phase: &phase)
                let outData = (fmt == "wav") ? wrapWAV(pcm16LE: pcm, sampleRate: sampleRate) : pcm
                try writeAtomic(data: outData, to: output)

            case "convert":
                let input = try parsed.required("--input")
                let output = try parsed.required("--output")
                let time = parsed.double("--time", default: 0.0)
                let width = parsed.int("--width", default: defaultWidth)
                let height = parsed.int("--height", default: defaultHeight)
                let cg = try loadCGImage(from: input, videoTime: time)
                let bgra = try renderCGImageToBGRA(cg, width: width, height: height)
                try writeAtomic(data: bgra, to: output)

            case "decode":
                let input = try parsed.required("--input")
                let width = parsed.int("--width", default: defaultWidth)
                let height = parsed.int("--height", default: defaultHeight)
                // Reserve the JSON channel before Vision or Core Image starts.
                // Some headless graphics drivers write diagnostics to stdout.
                let channel = dup(STDOUT_FILENO)
                guard channel >= 0 else { throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno)) }
                let output = FileHandle(fileDescriptor: channel, closeOnDealloc: true)
                guard dup2(STDERR_FILENO, STDOUT_FILENO) >= 0 else {
                    throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
                }
                let codes = try decodeQRFromBGRA(path: input, width: width, height: height)
                var payload = try JSONSerialization.data(withJSONObject: ["codes": codes], options: [])
                payload.append(0x0a)
                try output.write(contentsOf: payload)

            case "live":
                let output = try parsed.required("--output")
                let noAudio = parsed.flags.contains("--no-audio")
                let audioOutput: String?
                if noAudio {
                    audioOutput = nil
                } else if let explicit = parsed.values["--audio-output"] {
                    audioOutput = explicit
                } else {
                    let outURL = URL(fileURLWithPath: output)
                    audioOutput = outURL.deletingLastPathComponent().appendingPathComponent("apploop-live.pcm").path
                }
                let seconds = parsed.double("--seconds", default: 2.0)
                let fps = max(0.5, parsed.double("--fps", default: 5.0))
                let mode = parsed.values["--mode"]?.lowercased() ?? "synthetic"
                let prefix = parsed.values["--prefix"] ?? "apploop-live"
                let width = parsed.int("--width", default: defaultWidth)
                let height = parsed.int("--height", default: defaultHeight)

                switch mode {
                case "synthetic":
                    let interval = 1.0 / fps
                    let sampleRate = 16000
                    let samplesPerPacket = max(160, Int(Double(sampleRate) * interval))
                    var phase = 0.0
                    var seq = 0
                    let start = Date()
                    let deadline = seconds > 0 ? start.addingTimeInterval(seconds) : Date.distantFuture

                    while !StopFlag.isStopped {
                        let nowMs = Int64(Date().timeIntervalSince1970 * 1000.0)
                        let code = "\(prefix):\(nowMs):\(seq)"
                        let bgra = try renderQRBGRA(text: code, width: width, height: height)
                        try writeAtomic(data: bgra, to: output)

                        if let audioPath = audioOutput {
                            let pcm = generatePCM16LE(sampleCount: samplesPerPacket, sampleRate: sampleRate, freq: 440.0, phase: &phase)
                            try writeAtomic(data: pcm, to: audioPath)
                        }
                        seq += 1
                        if Date() >= deadline { break }
                        let sleepFor = min(interval, max(0.0, deadline.timeIntervalSinceNow))
                        if sleepFor > 0 {
                            Thread.sleep(forTimeInterval: sleepFor)
                        }
                    }

                case "file":
                    let input = try parsed.required("--input")
                    let interval = 1.0 / fps
                    let sampleRate = 16000
                    let samplesPerPacket = max(160, Int(Double(sampleRate) * interval))
                    var phase = 0.0
                    let start = Date()
                    let deadline = seconds > 0 ? start.addingTimeInterval(seconds) : Date.distantFuture
                    var elapsed = 0.0

                    while !StopFlag.isStopped {
                        let cg = try loadCGImage(from: input, videoTime: elapsed)
                        let bgra = try renderCGImageToBGRA(cg, width: width, height: height)
                        try writeAtomic(data: bgra, to: output)
                        if let audioPath = audioOutput {
                            let pcm = generatePCM16LE(sampleCount: samplesPerPacket, sampleRate: sampleRate, freq: 440.0, phase: &phase)
                            try writeAtomic(data: pcm, to: audioPath)
                        }
                        if Date() >= deadline { break }
                        let sleepFor = min(interval, max(0.0, deadline.timeIntervalSinceNow))
                        if sleepFor > 0 {
                            Thread.sleep(forTimeInterval: sleepFor)
                        }
                        elapsed = Date().timeIntervalSince(start)
                    }

                case "device":
                    guard parsed.flags.contains("--allow-device") else {
                        fputs("Error: --mode device requires explicit --allow-device flag for local camera/mic access.\n", stderr)
                        exit(2)
                    }
                    let capture = DeviceLiveCapture(
                        videoOutputPath: output,
                        audioOutputPath: audioOutput,
                        width: width,
                        height: height
                    )
                    try capture.run(seconds: seconds)

                default:
                    fputs("Error: unknown live mode '\(mode)' (expected synthetic|file|device)\n", stderr)
                    exit(2)
                }

            case "-h", "--help", "help":
                printUsage()
                exit(0)

            default:
                fputs("Error: unknown command '\(cmd)'\n", stderr)
                printUsage()
                exit(2)
            }
        } catch {
            fputs("Error: \(error.localizedDescription)\n", stderr)
            exit(1)
        }
    }
}
