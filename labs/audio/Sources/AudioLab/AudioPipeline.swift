import Foundation

/// In-process AVAudioRecorder-equivalent Input v1 adapter.
/// Captures from a prepared synthetic WAV source, converts to requested format,
/// writes an output WAV file, and reports source, duration, and spectrum.
public actor RecorderAudioInput: AudioInputV1 {
    private var config: AudioInputConfig?
    private var preparedBuffer: PCMBuffer?
    private var status: SubscriptionStatus = .idle
    private var deliveredFrames: Int = 0
    private var droppedFrames: Int = 0
    private var callbacks: Int = 0
    private var interruptions: Int = 0
    private var wasInterrupted: Bool = false
    private var outputURL: URL?
    private var recordedSamples: [Float] = []
    private var cursorFrame: Int = 0

    public init() {}

    public func prepare(config: AudioInputConfig) async throws -> InputLifecycleResult {
        guard config.permission == .authorized else {
            status = .failed
            throw AudioInputError.permissionDenied(config.permission)
        }

        let source = try WavCodec.read(from: config.sourceWavURL)
        let converted = source.converted(
            toSampleRate: config.targetSampleRate,
            channels: config.targetChannels
        )
        guard converted.frameCount > 0 else {
            status = .failed
            throw AudioInputError.invalidSource("Source WAV has zero frames.")
        }

        self.config = config
        self.preparedBuffer = converted
        self.status = .prepared
        self.deliveredFrames = 0
        self.droppedFrames = 0
        self.callbacks = 0
        self.interruptions = 0
        self.wasInterrupted = false
        self.recordedSamples = []
        self.cursorFrame = 0
        self.outputURL = config.outputWavURL ?? FileManager.default.temporaryDirectory
            .appendingPathComponent("audiolab-recorder-\(config.sessionId)-\(UUID().uuidString).wav")

        return makeResult(spectrum: nil)
    }

    public func start() async throws -> InputLifecycleResult {
        guard let cfg = config, let buffer = preparedBuffer else {
            throw AudioInputError.notPrepared
        }
        guard cfg.permission == .authorized else {
            status = .failed
            throw AudioInputError.permissionDenied(cfg.permission)
        }
        guard status != .subscribed else {
            throw AudioInputError.alreadyRunning
        }

        status = .subscribed
        deliverChunk(from: buffer, maxFrames: buffer.frameCount - cursorFrame)
        return makeResult(spectrum: nil)
    }

    /// Start recording only a prefix of frames so callers can deterministically test mid-stream interruption.
    public func startPartial(frames: Int) async throws -> InputLifecycleResult {
        guard let cfg = config, let buffer = preparedBuffer else {
            throw AudioInputError.notPrepared
        }
        guard cfg.permission == .authorized else {
            status = .failed
            throw AudioInputError.permissionDenied(cfg.permission)
        }
        status = .subscribed
        deliverChunk(from: buffer, maxFrames: max(0, min(frames, buffer.frameCount - cursorFrame)))
        return makeResult(spectrum: nil)
    }

    /// Simulate an audio session interruption (e.g., phone call / route loss).
    public func interrupt(reason: String) -> InputLifecycleResult {
        interruptions += 1
        wasInterrupted = true
        if let buffer = preparedBuffer {
            droppedFrames += max(0, buffer.frameCount - cursorFrame)
        }
        status = .interrupted
        return makeResult(spectrum: nil)
    }

    /// Resume after an interruption and deliver remaining frames.
    public func resumeAfterInterruption() async throws -> InputLifecycleResult {
        guard status == .interrupted, let buffer = preparedBuffer else {
            throw AudioInputError.notPrepared
        }
        status = .subscribed
        let remaining = max(0, buffer.frameCount - cursorFrame)
        droppedFrames = max(0, droppedFrames - remaining)
        deliverChunk(from: buffer, maxFrames: remaining)
        return makeResult(spectrum: nil)
    }

    public func stop() async throws -> InputLifecycleResult {
        guard let cfg = config, let outURL = outputURL else {
            throw AudioInputError.notPrepared
        }

        let captured = PCMBuffer(
            sampleRate: cfg.targetSampleRate,
            channelCount: cfg.targetChannels,
            samples: recordedSamples
        )
        try WavCodec.write(captured, to: outURL)

        // Read back the persisted WAV file to validate file integrity and compute spectrum.
        let persisted = try WavCodec.read(from: outURL)
        let spectrum = SpectrumAnalyzer.analyze(buffer: persisted)

        if status != .interrupted {
            status = .stopped
        }
        return makeResult(spectrum: spectrum)
    }

    private func deliverChunk(from buffer: PCMBuffer, maxFrames: Int) {
        guard maxFrames > 0 else { return }
        let startSample = cursorFrame * buffer.channelCount
        let endFrame = min(buffer.frameCount, cursorFrame + maxFrames)
        let endSample = endFrame * buffer.channelCount
        recordedSamples.append(contentsOf: buffer.samples[startSample..<endSample])
        let deltaFrames = endFrame - cursorFrame
        cursorFrame = endFrame
        deliveredFrames += deltaFrames
        callbacks += 1
    }

    private func makeResult(spectrum: SpectrumSummary?) -> InputLifecycleResult {
        let cfg = config
        let rate = cfg?.targetSampleRate ?? 0
        let duration = rate > 0 ? Double(deliveredFrames) / Double(rate) : 0
        return InputLifecycleResult(
            sessionId: cfg?.sessionId ?? "unprepared",
            deliveryLayer: .inProcessRecorderAdapter,
            subscriptionStatus: status,
            counters: InputCounters(
                callbacksDelivered: callbacks,
                framesDelivered: deliveredFrames,
                framesDropped: droppedFrames,
                interruptions: interruptions
            ),
            inputSource: cfg?.inputSourceLabel ?? "none",
            sampleRate: rate,
            channelCount: cfg?.targetChannels ?? 0,
            durationSeconds: duration,
            spectrum: spectrum,
            openedHardwareMic: false,
            interrupted: wasInterrupted,
            outputFilePath: outputURL?.path
        )
    }
}

/// In-process AVAudioEngine input-tap-equivalent Input v1 adapter.
/// Streams PCM buffers in `bufferFrameCapacity` chunks to an optional tap callback,
/// and reports source, duration, callback counts, and spectrum.
public actor EngineTapAudioInput: AudioInputV1 {
    public typealias TapHandler = @Sendable (PCMBuffer) -> Void

    private let tapHandler: TapHandler?
    private var config: AudioInputConfig?
    private var preparedBuffer: PCMBuffer?
    private var status: SubscriptionStatus = .idle
    private var deliveredFrames: Int = 0
    private var droppedFrames: Int = 0
    private var callbacks: Int = 0
    private var interruptions: Int = 0
    private var wasInterrupted: Bool = false
    private var capturedSamples: [Float] = []
    private var cursorFrame: Int = 0

    public init(tapHandler: TapHandler? = nil) {
        self.tapHandler = tapHandler
    }

    public func prepare(config: AudioInputConfig) async throws -> InputLifecycleResult {
        guard config.permission == .authorized else {
            status = .failed
            throw AudioInputError.permissionDenied(config.permission)
        }

        let source = try WavCodec.read(from: config.sourceWavURL)
        let converted = source.converted(
            toSampleRate: config.targetSampleRate,
            channels: config.targetChannels
        )
        guard converted.frameCount > 0 else {
            status = .failed
            throw AudioInputError.invalidSource("Source WAV has zero frames.")
        }

        self.config = config
        self.preparedBuffer = converted
        self.status = .prepared
        self.deliveredFrames = 0
        self.droppedFrames = 0
        self.callbacks = 0
        self.interruptions = 0
        self.wasInterrupted = false
        self.capturedSamples = []
        self.cursorFrame = 0

        return makeResult(spectrum: nil)
    }

    public func start() async throws -> InputLifecycleResult {
        guard let cfg = config, let buffer = preparedBuffer else {
            throw AudioInputError.notPrepared
        }
        guard cfg.permission == .authorized else {
            status = .failed
            throw AudioInputError.permissionDenied(cfg.permission)
        }
        guard status != .subscribed else {
            throw AudioInputError.alreadyRunning
        }

        status = .subscribed
        deliverChunks(from: buffer, maxFrames: buffer.frameCount - cursorFrame, chunkSize: max(1, cfg.bufferFrameCapacity))
        return makeResult(spectrum: nil)
    }

    /// Start delivering only a prefix of frames so callers can deterministically test mid-stream interruption.
    public func startPartial(frames: Int) async throws -> InputLifecycleResult {
        guard let cfg = config, let buffer = preparedBuffer else {
            throw AudioInputError.notPrepared
        }
        guard cfg.permission == .authorized else {
            status = .failed
            throw AudioInputError.permissionDenied(cfg.permission)
        }
        status = .subscribed
        deliverChunks(
            from: buffer,
            maxFrames: max(0, min(frames, buffer.frameCount - cursorFrame)),
            chunkSize: max(1, cfg.bufferFrameCapacity)
        )
        return makeResult(spectrum: nil)
    }

    public func interrupt(reason: String) -> InputLifecycleResult {
        interruptions += 1
        wasInterrupted = true
        if let buffer = preparedBuffer {
            droppedFrames += max(0, buffer.frameCount - cursorFrame)
        }
        status = .interrupted
        return makeResult(spectrum: nil)
    }

    public func resumeAfterInterruption() async throws -> InputLifecycleResult {
        guard status == .interrupted, let cfg = config, let buffer = preparedBuffer else {
            throw AudioInputError.notPrepared
        }
        status = .subscribed
        let remaining = max(0, buffer.frameCount - cursorFrame)
        droppedFrames = max(0, droppedFrames - remaining)
        deliverChunks(from: buffer, maxFrames: remaining, chunkSize: max(1, cfg.bufferFrameCapacity))
        return makeResult(spectrum: nil)
    }

    public func stop() async throws -> InputLifecycleResult {
        guard let cfg = config else {
            throw AudioInputError.notPrepared
        }
        let captured = PCMBuffer(
            sampleRate: cfg.targetSampleRate,
            channelCount: cfg.targetChannels,
            samples: capturedSamples
        )
        let spectrum = SpectrumAnalyzer.analyze(buffer: captured)
        if status != .interrupted {
            status = .stopped
        }
        return makeResult(spectrum: spectrum)
    }

    public func capturedBuffer() -> PCMBuffer? {
        guard let cfg = config else { return nil }
        return PCMBuffer(
            sampleRate: cfg.targetSampleRate,
            channelCount: cfg.targetChannels,
            samples: capturedSamples
        )
    }

    private func deliverChunks(from buffer: PCMBuffer, maxFrames: Int, chunkSize: Int) {
        let targetEnd = min(buffer.frameCount, cursorFrame + maxFrames)
        while cursorFrame < targetEnd {
            let nextEnd = min(targetEnd, cursorFrame + chunkSize)
            let startSample = cursorFrame * buffer.channelCount
            let endSample = nextEnd * buffer.channelCount
            let slice = Array(buffer.samples[startSample..<endSample])
            capturedSamples.append(contentsOf: slice)
            let chunk = PCMBuffer(
                sampleRate: buffer.sampleRate,
                channelCount: buffer.channelCount,
                samples: slice
            )
            tapHandler?(chunk)
            deliveredFrames += (nextEnd - cursorFrame)
            callbacks += 1
            cursorFrame = nextEnd
        }
    }

    private func makeResult(spectrum: SpectrumSummary?) -> InputLifecycleResult {
        let cfg = config
        let rate = cfg?.targetSampleRate ?? 0
        let duration = rate > 0 ? Double(deliveredFrames) / Double(rate) : 0
        return InputLifecycleResult(
            sessionId: cfg?.sessionId ?? "unprepared",
            deliveryLayer: .inProcessEngineTapAdapter,
            subscriptionStatus: status,
            counters: InputCounters(
                callbacksDelivered: callbacks,
                framesDelivered: deliveredFrames,
                framesDropped: droppedFrames,
                interruptions: interruptions
            ),
            inputSource: cfg?.inputSourceLabel ?? "none",
            sampleRate: rate,
            channelCount: cfg?.targetChannels ?? 0,
            durationSeconds: duration,
            spectrum: spectrum,
            openedHardwareMic: false,
            interrupted: wasInterrupted,
            outputFilePath: nil
        )
    }
}
