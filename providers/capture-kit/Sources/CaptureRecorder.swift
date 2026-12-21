// Compile this source into the app's Simulator Debug target. The host-only flag
// is reserved for the offline tests, which generate their own PCM buffers.
#if DEBUG && (targetEnvironment(simulator) || (os(macOS) && APPLOOP_CAPTUREKIT_HOST_TEST))
import AVFoundation
import CoreMedia
import Foundation

/// Writes AppLoop's 16 kHz mono PCM samples from an existing capture delegate.
/// Confine this instance, including state reads, to the delegate's serial queue.
public final class CaptureRecorder {
    public enum State: String {
        case stopped, recording, interrupted
    }

    public enum RecorderError: Error, Equatable {
        case invalidTransition
        case invalidFileURL
        case unsupportedSample
        case bufferAllocationFailed
        case sampleCopyFailed(OSStatus)
    }

    /// Receives a copy of each successfully recorded buffer and its source PTS.
    /// Runs synchronously on the capture delegate queue.
    public var onRecordedBuffer: ((AVAudioPCMBuffer, CMTime) -> Void)?
    public private(set) var state: State = .stopped
    public private(set) var recordedFrames: AVAudioFramePosition = 0
    public var recordedDuration: TimeInterval { Double(recordedFrames) / format.sampleRate }

    private let format = AVAudioFormat(commonFormat: .pcmFormatInt16,
                                       sampleRate: 16_000, channels: 1, interleaved: true)!
    private var file: AVAudioFile?

    public init() {}

    /// Starts a new WAV recording at the app-chosen URL, replacing an existing file there.
    public func record(to url: URL) throws {
        guard state == .stopped else { throw RecorderError.invalidTransition }
        guard url.isFileURL, url.pathExtension.lowercased() == "wav" else {
            throw RecorderError.invalidFileURL
        }
        file = try AVAudioFile(forWriting: url, settings: format.settings,
                               commonFormat: .pcmFormatInt16, interleaved: true)
        recordedFrames = 0
        state = .recording
    }

    /// Pauses writes and tap delivery until the app explicitly resumes.
    public func interrupt() throws {
        guard state == .recording else { throw RecorderError.invalidTransition }
        state = .interrupted
    }

    public func resume() throws {
        guard state == .interrupted else { throw RecorderError.invalidTransition }
        state = .recording
    }

    /// Finalizes the WAV header. Calling stop again is safe.
    public func stop() {
        if #available(iOS 18.0, macOS 15.0, *) {
            file?.close()
        }
        file = nil
        state = .stopped
    }

    /// Use with samples from the app's selected AppLoop audio output.
    /// Stopped and interrupted recordings ignore incoming samples.
    public func append(_ sample: CMSampleBuffer) throws {
        guard state == .recording, let file else { return }
        let frameCount = CMSampleBufferGetNumSamples(sample)
        guard CMSampleBufferDataIsReady(sample), (1...16_000).contains(frameCount),
              let description = CMSampleBufferGetFormatDescription(sample),
              let source = CMAudioFormatDescriptionGetStreamBasicDescription(description)?.pointee,
              source.mFormatID == kAudioFormatLinearPCM,
              source.mFormatFlags == kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked,
              source.mSampleRate == format.sampleRate,
              source.mChannelsPerFrame == format.channelCount,
              source.mBitsPerChannel == 16,
              source.mBytesPerFrame == 2,
              source.mFramesPerPacket == 1,
              source.mBytesPerPacket == 2 else {
            throw RecorderError.unsupportedSample
        }
        let frames = AVAudioFrameCount(frameCount)
        guard let pcm = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames) else {
            throw RecorderError.bufferAllocationFailed
        }
        pcm.frameLength = frames
        let status = CMSampleBufferCopyPCMDataIntoAudioBufferList(
            sample, at: 0, frameCount: Int32(frames), into: pcm.mutableAudioBufferList
        )
        guard status == noErr else { throw RecorderError.sampleCopyFailed(status) }
        do {
            try file.write(from: pcm)
        } catch {
            stop()
            throw error
        }
        recordedFrames += AVAudioFramePosition(frames)
        onRecordedBuffer?(pcm, CMSampleBufferGetPresentationTimeStamp(sample))
    }
}
#endif
