import Foundation

/// Input v1 delivery layer declaration.
public enum DeliveryLayer: String, Codable, Sendable, Equatable {
    case inProcessRecorderAdapter = "in_process_recorder_adapter"
    case inProcessEngineTapAdapter = "in_process_engine_tap_adapter"
    case none = "none"
}

/// Input v1 subscription status.
public enum SubscriptionStatus: String, Codable, Sendable, Equatable {
    case idle
    case prepared
    case subscribed
    case interrupted
    case stopped
    case failed
}

/// Simulated or evaluated microphone authorization state.
public enum MicPermissionState: String, Codable, Sendable, Equatable {
    case authorized
    case denied
    case undetermined
}

/// Structured errors for Input v1 audio operations.
public enum AudioInputError: Error, LocalizedError, Equatable, Sendable {
    case permissionDenied(MicPermissionState)
    case notPrepared
    case alreadyRunning
    case interrupted(reason: String)
    case invalidSource(String)
    case ioFailure(String)

    public var errorDescription: String? {
        switch self {
        case .permissionDenied(let state):
            return "Microphone permission not granted (\(state.rawValue)); hardware mic was not opened."
        case .notPrepared:
            return "Audio input must be prepared before starting."
        case .alreadyRunning:
            return "Audio input is already running."
        case .interrupted(let reason):
            return "Audio input interrupted: \(reason)"
        case .invalidSource(let detail):
            return "Invalid audio source: \(detail)"
        case .ioFailure(let detail):
            return "Audio I/O failure: \(detail)"
        }
    }
}

/// Spectral summary recorded for a captured audio stream.
public struct SpectrumSummary: Codable, Sendable, Equatable {
    public let dominantFrequencyHz: Double
    public let dominantMagnitude: Double
    public let rmsAmplitude: Double
    public let peakAmplitude: Double
    public let isSilent: Bool

    public init(
        dominantFrequencyHz: Double,
        dominantMagnitude: Double,
        rmsAmplitude: Double,
        peakAmplitude: Double,
        isSilent: Bool
    ) {
        self.dominantFrequencyHz = dominantFrequencyHz
        self.dominantMagnitude = dominantMagnitude
        self.rmsAmplitude = rmsAmplitude
        self.peakAmplitude = peakAmplitude
        self.isSilent = isSilent
    }
}

/// Input v1 counters and audio delivery metrics.
public struct InputCounters: Codable, Sendable, Equatable {
    public let callbacksDelivered: Int
    public let framesDelivered: Int
    public let framesDropped: Int
    public let interruptions: Int

    public init(
        callbacksDelivered: Int = 0,
        framesDelivered: Int = 0,
        framesDropped: Int = 0,
        interruptions: Int = 0
    ) {
        self.callbacksDelivered = callbacksDelivered
        self.framesDelivered = framesDelivered
        self.framesDropped = framesDropped
        self.interruptions = interruptions
    }
}

/// Result returned by Input v1 lifecycle operations (`prepare`, `start`, `stop`).
public struct InputLifecycleResult: Codable, Sendable, Equatable {
    public let sessionId: String
    public let deliveryLayer: DeliveryLayer
    public let subscriptionStatus: SubscriptionStatus
    public let counters: InputCounters
    public let inputSource: String
    public let sampleRate: Int
    public let channelCount: Int
    public let durationSeconds: Double
    public let spectrum: SpectrumSummary?
    public let openedHardwareMic: Bool
    public let interrupted: Bool
    public let outputFilePath: String?

    public init(
        sessionId: String,
        deliveryLayer: DeliveryLayer,
        subscriptionStatus: SubscriptionStatus,
        counters: InputCounters,
        inputSource: String,
        sampleRate: Int,
        channelCount: Int,
        durationSeconds: Double,
        spectrum: SpectrumSummary? = nil,
        openedHardwareMic: Bool = false,
        interrupted: Bool = false,
        outputFilePath: String? = nil
    ) {
        self.sessionId = sessionId
        self.deliveryLayer = deliveryLayer
        self.subscriptionStatus = subscriptionStatus
        self.counters = counters
        self.inputSource = inputSource
        self.sampleRate = sampleRate
        self.channelCount = channelCount
        self.durationSeconds = durationSeconds
        self.spectrum = spectrum
        self.openedHardwareMic = openedHardwareMic
        self.interrupted = interrupted
        self.outputFilePath = outputFilePath
    }
}

/// Configuration for preparing an Input v1 audio session.
public struct AudioInputConfig: Sendable, Equatable {
    public let sessionId: String
    public let sourceWavURL: URL
    public let inputSourceLabel: String
    public let targetSampleRate: Int
    public let targetChannels: Int
    public let bufferFrameCapacity: Int
    public let permission: MicPermissionState
    public let outputWavURL: URL?

    public init(
        sessionId: String,
        sourceWavURL: URL,
        inputSourceLabel: String,
        targetSampleRate: Int = 16_000,
        targetChannels: Int = 1,
        bufferFrameCapacity: Int = 1024,
        permission: MicPermissionState = .authorized,
        outputWavURL: URL? = nil
    ) {
        self.sessionId = sessionId
        self.sourceWavURL = sourceWavURL
        self.inputSourceLabel = inputSourceLabel
        self.targetSampleRate = targetSampleRate
        self.targetChannels = targetChannels
        self.bufferFrameCapacity = bufferFrameCapacity
        self.permission = permission
        self.outputWavURL = outputWavURL
    }
}

/// Input v1 protocol for audio capture adapters.
public protocol AudioInputV1: Sendable {
    func prepare(config: AudioInputConfig) async throws -> InputLifecycleResult
    func start() async throws -> InputLifecycleResult
    func stop() async throws -> InputLifecycleResult
}
