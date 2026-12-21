import AVFoundation
import Darwin
import Foundation

struct HostFailure: Error {
    let code: String
    let message: String
    var status: Int32 = 4
}

enum Source: String {
    case off, synthetic, device
}

struct Options {
    let camera: Source
    let microphone: Source
    let seconds: Double
    let fps: Int
    let tone: Double
    let seed: Int64

    init(_ arguments: ArraySlice<String>) throws {
        var arguments = arguments
        var values: [String: String] = [:]
        var allowDevice = false

        while let flag = arguments.popFirst() {
            if flag == "--allow-device", !allowDevice {
                allowDevice = true
                continue
            }
            guard ["--camera", "--microphone", "--seconds", "--fps", "--tone", "--seed"].contains(flag),
                  values[flag] == nil, let value = arguments.popFirst() else {
                throw HostFailure(code: "invalid_arguments", message: "Unknown, duplicate, or incomplete stream option.")
            }
            values[flag] = value
        }

        guard let camera = Source(rawValue: values["--camera"] ?? "off"),
              let microphone = Source(rawValue: values["--microphone"] ?? "off"),
              let seconds = values["--seconds"].flatMap(Double.init), seconds > 0, seconds <= 300,
              let fps = Int(values["--fps"] ?? "15"), (1...60).contains(fps),
              let tone = Double(values["--tone"] ?? "440"), tone > 0, tone < 8_000,
              let seed = Int64(values["--seed"] ?? "0"),
              camera != .off || microphone != .off else {
            throw HostFailure(code: "invalid_arguments", message: "Select a camera or microphone source and supply stream options within their allowed ranges.")
        }
        guard allowDevice || (camera != .device && microphone != .device) else {
            throw HostFailure(code: "device_opt_in_required", message: "Device mode requires --allow-device.", status: 3)
        }
        self.camera = camera
        self.microphone = microphone
        self.seconds = seconds
        self.fps = fps
        self.tone = tone
        self.seed = seed
    }
}

func authorizationName(_ authorization: AVAuthorizationStatus) -> String {
    switch authorization {
    case .authorized: return "authorized"
    case .notDetermined: return "notDetermined"
    case .denied: return "denied"
    case .restricted: return "restricted"
    @unknown default: return "unknown"
    }
}

func probe(camera: Bool = true, microphone: Bool = true) throws {
    func state(_ media: AVMediaType) -> [String: Any] {
        [
            "available": AVCaptureDevice.default(for: media) != nil,
            "authorization": authorizationName(AVCaptureDevice.authorizationStatus(for: media))
        ]
    }
    var report: [String: Any] = [:]
    if camera { report["camera"] = state(.video) }
    if microphone { report["microphone"] = state(.audio) }
    var data = try JSONSerialization.data(withJSONObject: report, options: .sortedKeys)
    data.append(10)
    try FileHandle.standardOutput.write(contentsOf: data)
}

signal(SIGPIPE, SIG_IGN)
do {
    let arguments = CommandLine.arguments.dropFirst()
    switch arguments.first {
    case "devices" where arguments.count == 1:
        try probe()
    case "authorize":
        let flags = Array(arguments.dropFirst())
        guard flags.contains("--allow-device"), !flags.contains("--seconds"),
              Set(flags).isSubset(of: ["--camera", "--microphone", "device", "--allow-device"]) else {
            throw HostFailure(code: "invalid_arguments", message: "Select devices and pass --allow-device.")
        }
        let options = try Options((flags + ["--seconds", "1"])[...])
        if try DeviceCapture.authorize(options: options, stop: StopSignal(), timeout: 180, checkConsumer: {}) != nil {
            try probe(camera: options.camera == .device, microphone: options.microphone == .device)
        }
    case "stream":
        try runStream(Options(arguments.dropFirst()))
    default:
        throw HostFailure(code: "invalid_arguments", message: "Use devices, authorize or stream.")
    }
} catch {
    let failure = error as? HostFailure ?? HostFailure(code: "host_failure", message: "The live host failed.")
    let line = ["code": failure.code, "message": failure.message]
    if var data = try? JSONSerialization.data(withJSONObject: line, options: .sortedKeys) {
        data.append(10)
        try? FileHandle.standardError.write(contentsOf: data)
    }
    exit(failure.status)
}
