import Darwin
import Foundation

let width = 640
let height = 480
let stride = width * 4
let sampleRate = 16_000
let audioFrames = 320
let maxPendingAudio = sampleRate / audioFrames

func now() -> Double {
    ProcessInfo.processInfo.systemUptime
}

func serviceMainRunLoop() {
    let deadline = now() + 0.005
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.005))
    let remaining = deadline - now()
    if remaining > 0 { Thread.sleep(forTimeInterval: remaining) }
}

final class StopSignal {
    private let lock = NSLock()
    private var cancelled = false
    private let sources: [DispatchSourceSignal]

    init() {
        sources = [SIGTERM, SIGINT].map { number in
            signal(number, SIG_IGN)
            return DispatchSource.makeSignalSource(signal: number, queue: .global())
        }
        for source in sources {
            source.setEventHandler { [weak self] in
                guard let self else { return }
                self.lock.withLock { self.cancelled = true }
            }
            source.resume()
        }
    }

    var isCancelled: Bool {
        lock.withLock { cancelled }
    }

    deinit {
        for source in sources { source.cancel() }
    }
}

enum Track: UInt8 {
    case video = 86
    case audio = 65
}

struct Record {
    let track: Track
    let payload: Data
}

final class RecordWriter {
    private let previousFlags: Int32
    private let stop: StopSignal

    init(stop: StopSignal) throws {
        self.stop = stop
        previousFlags = fcntl(STDOUT_FILENO, F_GETFL)
        guard previousFlags >= 0,
              fcntl(STDOUT_FILENO, F_SETFL, previousFlags | O_NONBLOCK) >= 0 else {
            throw HostFailure(code: "stdout_failed", message: "Could not configure the stream output.")
        }
    }

    deinit {
        _ = fcntl(STDOUT_FILENO, F_SETFL, previousFlags)
    }

    func checkConsumer() throws {
        // On macOS a pipe writer reports its peer's closure when polling for write readiness.
        var descriptor = pollfd(fd: STDOUT_FILENO, events: Int16(POLLOUT), revents: 0)
        let result = poll(&descriptor, 1, 0)
        if (result < 0 && errno != EINTR)
            || (descriptor.revents & Int16(POLLERR | POLLHUP | POLLNVAL)) != 0 {
            throw HostFailure(code: "stdout_failed", message: "The stream consumer closed the output.")
        }
    }

    func write(_ record: Record, finishBy: Double = .infinity) throws {
        // A single writer emits the complete header and payload before taking another record.
        var length = UInt32(record.payload.count).bigEndian
        var bytes = Data(capacity: 5 + record.payload.count)
        bytes.append(record.track.rawValue)
        withUnsafeBytes(of: &length) { bytes.append(contentsOf: $0) }
        bytes.append(record.payload)

        try bytes.withUnsafeBytes { buffer in
            guard let base = buffer.baseAddress else { return }
            let deadline = min(now() + 2, finishBy)
            var offset = 0
            var cancellationDeadline: Double?
            while offset < buffer.count {
                if stop.isCancelled {
                    if offset == 0 { return }
                    let deadline = cancellationDeadline ?? (now() + 0.25)
                    cancellationDeadline = deadline
                    if now() >= deadline { return }
                }
                guard now() < deadline else {
                    throw HostFailure(code: "stdout_stalled", message: "The stream consumer stopped reading.")
                }

                let written = Darwin.write(STDOUT_FILENO, base.advanced(by: offset), buffer.count - offset)
                if written > 0 {
                    offset += written
                    continue
                }
                if written < 0, errno == EINTR { continue }
                if written < 0, errno == EAGAIN || errno == EWOULDBLOCK {
                    var descriptor = pollfd(fd: STDOUT_FILENO, events: Int16(POLLOUT), revents: 0)
                    if poll(&descriptor, 1, 25) >= 0 || errno == EINTR { continue }
                }
                if stop.isCancelled { return }
                throw HostFailure(code: "stdout_failed", message: "Could not write to the stream consumer.")
            }
        }
    }
}

struct SyntheticVideo {
    let colors: [UInt32]

    init(seed: Int64) {
        let palette: [UInt32] = [0xE9DFD6, 0xDAC044, 0x68D6C5, 0x46AE63, 0xCC6BAC, 0xB74B56, 0x4462A2]
        let bits = UInt64(bitPattern: seed)
        colors = palette.enumerated().map { index, _ in
            let base = palette[(index + Int(bits % UInt64(palette.count))) % palette.count]
            let mask = UInt32(truncatingIfNeeded: bits &* 0x9E3779B97F4A7C15) & 0x3F3F3F
            return (0xFF000000 | (base ^ mask)).littleEndian
        }
    }

    func frame(_ index: Int) -> Data {
        let shift = (index * 7) % width
        var data = Data(count: height * stride)
        data.withUnsafeMutableBytes { raw in
            let pixels = raw.bindMemory(to: UInt32.self)
            for x in 0..<width {
                let bar = ((x + shift) % width) * colors.count / width
                pixels[x] = colors[bar]
            }
            guard let base = raw.baseAddress else { return }
            for y in 1..<height {
                memcpy(base.advanced(by: y * stride), base, stride)
            }
        }
        return data
    }
}

func syntheticAudio(_ chunk: Int, tone: Double) -> Data {
    let start = chunk * audioFrames
    let radiansPerFrame = 2 * Double.pi * tone / Double(sampleRate)
    var data = Data(count: audioFrames * MemoryLayout<Int16>.size)
    data.withUnsafeMutableBytes { raw in
        let samples = raw.bindMemory(to: Int16.self)
        for index in samples.indices {
            samples[index] = Int16(8_191 * sin(Double(start + index) * radiansPerFrame)).littleEndian
        }
    }
    return data
}

func runStream(_ options: Options) throws {
    let stop = StopSignal()
    let writer = try RecordWriter(stop: stop)
    try writer.checkConsumer()
    let capture = try DeviceCapture.prepare(options: options, stop: stop, checkConsumer: writer.checkConsumer)
    defer { capture?.stop() }

    let startDeadline = now() + 8
    while let capture, !capture.isReady {
        if stop.isCancelled { return }
        try writer.checkConsumer()
        try capture.checkFailure()
        guard now() < startDeadline else {
            throw HostFailure(code: "capture_start_timeout", message: "A selected device did not start producing media.")
        }
        serviceMainRunLoop()
    }

    let start = capture?.beginStream(duration: options.seconds) ?? now()
    let end = start + options.seconds
    let video = SyntheticVideo(seed: options.seed)
    var videoIndex = -1
    var audioIndex = 0
    var syntheticSkipped = 0
    let audioCadence = Double(sampleRate) / Double(audioFrames)
    let audioCount = Int(ceil(options.seconds * audioCadence))

    func writeSyntheticAudio(through last: Int, finishBy: Double = .infinity) throws {
        let skipped = max(0, last - audioIndex + 1 - maxPendingAudio)
        syntheticSkipped += skipped
        audioIndex += skipped
        while audioIndex <= last, !stop.isCancelled {
            let record = Record(track: .audio, payload: syntheticAudio(audioIndex, tone: options.tone))
            try writer.write(record, finishBy: finishBy)
            audioIndex += 1
        }
    }

    while !stop.isCancelled {
        let time = now()
        guard time < end else { break }
        try writer.checkConsumer()
        try capture?.checkFailure(at: time)

        let elapsed = time - start
        let nextVideo = Int(elapsed * Double(options.fps))
        if options.microphone == .synthetic {
            try writeSyntheticAudio(through: min(Int(elapsed * audioCadence), audioCount - 1))
        }
        if options.camera == .synthetic, nextVideo > videoIndex {
            videoIndex = nextVideo
            try writer.write(Record(track: .video, payload: video.frame(videoIndex)))
        }
        if let record = capture?.takeRecord() {
            try writer.write(record)
        } else {
            serviceMainRunLoop()
        }
    }

    guard !stop.isCancelled else { return }
    let drainDeadline = now() + 2
    if options.microphone == .synthetic {
        try writeSyntheticAudio(through: audioCount - 1, finishBy: drainDeadline)
    }
    // Capture closes its audio queue at the deadline. Flush the packets already
    // accepted while keeping cancellation and the writer's stall limit in force.
    if let capture {
        try capture.checkFailure()
        while !stop.isCancelled, let record = capture.takeAudio() {
            try writer.write(record, finishBy: drainDeadline)
        }
    }
    let dropped = syntheticSkipped + (capture?.audioQueueDrops ?? 0)
    if dropped > 0, !stop.isCancelled {
        let line = "{\"audioHostDropped\":\(dropped)}\n"
        try FileHandle.standardError.write(contentsOf: Data(line.utf8))
    }
}
