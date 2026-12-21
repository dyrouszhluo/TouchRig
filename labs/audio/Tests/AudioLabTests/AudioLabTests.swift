import AudioLab
import Foundation
import XCTest

final class AudioLabTests: XCTestCase {
    private var tempDir: URL!

    override func setUpWithError() throws {
        tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("AudioLabTests-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        if let dir = tempDir {
            try? FileManager.default.removeItem(at: dir)
        }
    }

    func testRecorderKnownFrequencyWav() async throws {
        let wavURL = tempDir.appendingPathComponent("tone-440.wav")
        let outURL = tempDir.appendingPathComponent("recorded-440.wav")
        try WavCodec.write(
            WavCodec.generateSineTone(frequencyHz: 440, durationSeconds: 0.5, sampleRate: 44_100),
            to: wavURL
        )

        let recorder = RecorderAudioInput()
        let prepared = try await recorder.prepare(config: AudioInputConfig(
            sessionId: "rec-440",
            sourceWavURL: wavURL,
            inputSourceLabel: "synthetic:tone-440.wav",
            targetSampleRate: 16_000,
            targetChannels: 1,
            outputWavURL: outURL
        ))
        XCTAssertEqual(prepared.deliveryLayer, .inProcessRecorderAdapter)
        XCTAssertEqual(prepared.subscriptionStatus, .prepared)
        XCTAssertFalse(prepared.openedHardwareMic)

        let started = try await recorder.start()
        XCTAssertEqual(started.subscriptionStatus, .subscribed)
        XCTAssertGreaterThan(started.counters.framesDelivered, 0)

        let stopped = try await recorder.stop()
        XCTAssertEqual(stopped.subscriptionStatus, .stopped)
        XCTAssertEqual(stopped.inputSource, "synthetic:tone-440.wav")
        XCTAssertEqual(stopped.sampleRate, 16_000)
        XCTAssertEqual(stopped.durationSeconds, 0.5, accuracy: 0.01)
        XCTAssertFalse(stopped.interrupted)
        XCTAssertFalse(stopped.openedHardwareMic)
        XCTAssertTrue(FileManager.default.fileExists(atPath: outURL.path))

        let spectrum = try XCTUnwrap(stopped.spectrum)
        XCTAssertFalse(spectrum.isSilent)
        XCTAssertEqual(spectrum.dominantFrequencyHz, 440.0, accuracy: 5.0)
        XCTAssertGreaterThan(spectrum.rmsAmplitude, 0.2)
    }

    func testEngineTapKnownFrequencyWav() async throws {
        let wavURL = tempDir.appendingPathComponent("tone-880.wav")
        try WavCodec.write(
            WavCodec.generateSineTone(frequencyHz: 880, durationSeconds: 0.5, sampleRate: 44_100),
            to: wavURL
        )

        let tapCounter = TapCounter()
        let engine = EngineTapAudioInput { chunk in
            tapCounter.record(frames: chunk.frameCount)
        }

        let prepared = try await engine.prepare(config: AudioInputConfig(
            sessionId: "eng-880",
            sourceWavURL: wavURL,
            inputSourceLabel: "synthetic:tone-880.wav",
            targetSampleRate: 16_000,
            targetChannels: 1,
            bufferFrameCapacity: 512
        ))
        XCTAssertEqual(prepared.deliveryLayer, .inProcessEngineTapAdapter)
        XCTAssertEqual(prepared.subscriptionStatus, .prepared)

        _ = try await engine.start()
        let stopped = try await engine.stop()

        XCTAssertEqual(stopped.subscriptionStatus, .stopped)
        XCTAssertEqual(stopped.inputSource, "synthetic:tone-880.wav")
        XCTAssertEqual(stopped.durationSeconds, 0.5, accuracy: 0.01)
        XCTAssertGreaterThanOrEqual(stopped.counters.callbacksDelivered, 15)
        XCTAssertEqual(stopped.counters.framesDelivered, tapCounter.totalFrames)
        XCTAssertFalse(stopped.openedHardwareMic)

        let spectrum = try XCTUnwrap(stopped.spectrum)
        XCTAssertFalse(spectrum.isSilent)
        XCTAssertEqual(spectrum.dominantFrequencyHz, 880.0, accuracy: 5.0)
    }

    func testSilenceSampleRecorderAndEngine() async throws {
        let silenceURL = tempDir.appendingPathComponent("silence.wav")
        try WavCodec.write(
            WavCodec.generateSilence(durationSeconds: 0.4, sampleRate: 16_000),
            to: silenceURL
        )

        let recorder = RecorderAudioInput()
        _ = try await recorder.prepare(config: AudioInputConfig(
            sessionId: "rec-silence",
            sourceWavURL: silenceURL,
            inputSourceLabel: "synthetic:silence.wav",
            targetSampleRate: 16_000,
            targetChannels: 1,
            outputWavURL: tempDir.appendingPathComponent("out-silence.wav")
        ))
        _ = try await recorder.start()
        let recStop = try await recorder.stop()

        XCTAssertEqual(recStop.durationSeconds, 0.4, accuracy: 0.01)
        let recSpec = try XCTUnwrap(recStop.spectrum)
        XCTAssertTrue(recSpec.isSilent)
        XCTAssertEqual(recSpec.rmsAmplitude, 0, accuracy: 1e-5)

        let engine = EngineTapAudioInput()
        _ = try await engine.prepare(config: AudioInputConfig(
            sessionId: "eng-silence",
            sourceWavURL: silenceURL,
            inputSourceLabel: "synthetic:silence.wav",
            targetSampleRate: 16_000,
            targetChannels: 1,
            bufferFrameCapacity: 512
        ))
        _ = try await engine.start()
        let engStop = try await engine.stop()

        XCTAssertEqual(engStop.durationSeconds, 0.4, accuracy: 0.01)
        let engSpec = try XCTUnwrap(engStop.spectrum)
        XCTAssertTrue(engSpec.isSilent)
    }

    func testPermissionDeniedAndUndeterminedNeverOpenMic() async throws {
        let wavURL = tempDir.appendingPathComponent("tone-440.wav")
        try WavCodec.write(
            WavCodec.generateSineTone(frequencyHz: 440, durationSeconds: 0.2, sampleRate: 16_000),
            to: wavURL
        )

        for state in [MicPermissionState.denied, MicPermissionState.undetermined] {
            let recorder = RecorderAudioInput()
            do {
                _ = try await recorder.prepare(config: AudioInputConfig(
                    sessionId: "rec-\(state.rawValue)",
                    sourceWavURL: wavURL,
                    inputSourceLabel: "synthetic:tone-440.wav",
                    permission: state
                ))
                XCTFail("Expected permissionDenied for \(state)")
            } catch let error as AudioInputError {
                XCTAssertEqual(error, .permissionDenied(state))
            }

            let engine = EngineTapAudioInput()
            do {
                _ = try await engine.prepare(config: AudioInputConfig(
                    sessionId: "eng-\(state.rawValue)",
                    sourceWavURL: wavURL,
                    inputSourceLabel: "synthetic:tone-440.wav",
                    permission: state
                ))
                XCTFail("Expected permissionDenied for \(state)")
            } catch let error as AudioInputError {
                XCTAssertEqual(error, .permissionDenied(state))
            }
        }
    }

    func testInterruptionDoesNotFalseReportAndSupportsRecovery() async throws {
        let wavURL = tempDir.appendingPathComponent("tone-440.wav")
        try WavCodec.write(
            WavCodec.generateSineTone(frequencyHz: 440, durationSeconds: 0.5, sampleRate: 16_000),
            to: wavURL
        )

        // 1. Interrupted without recovery -> stop must report interrupted, not clean stopped.
        let interruptedEng = EngineTapAudioInput()
        _ = try await interruptedEng.prepare(config: AudioInputConfig(
            sessionId: "eng-int",
            sourceWavURL: wavURL,
            inputSourceLabel: "synthetic:tone-440.wav",
            targetSampleRate: 16_000,
            targetChannels: 1,
            bufferFrameCapacity: 512
        ))
        _ = try await interruptedEng.startPartial(frames: 2048)
        let intState = await interruptedEng.interrupt(reason: "audio_session_interrupted")
        XCTAssertEqual(intState.subscriptionStatus, .interrupted)
        XCTAssertTrue(intState.interrupted)
        XCTAssertEqual(intState.counters.interruptions, 1)
        XCTAssertGreaterThan(intState.counters.framesDropped, 0)

        let stoppedAfterInt = try await interruptedEng.stop()
        XCTAssertEqual(stoppedAfterInt.subscriptionStatus, .interrupted)
        XCTAssertTrue(stoppedAfterInt.interrupted)
        XCTAssertEqual(stoppedAfterInt.counters.framesDelivered, 2048)

        // 2. Interrupted with recovery -> delivers remaining frames and records interruption history.
        let recoveredRec = RecorderAudioInput()
        _ = try await recoveredRec.prepare(config: AudioInputConfig(
            sessionId: "rec-recover",
            sourceWavURL: wavURL,
            inputSourceLabel: "synthetic:tone-440.wav",
            targetSampleRate: 16_000,
            targetChannels: 1,
            outputWavURL: tempDir.appendingPathComponent("out-recover.wav")
        ))
        _ = try await recoveredRec.startPartial(frames: 2048)
        _ = await recoveredRec.interrupt(reason: "transient_interruption")
        _ = try await recoveredRec.resumeAfterInterruption()
        let recoveredStop = try await recoveredRec.stop()

        XCTAssertEqual(recoveredStop.subscriptionStatus, .stopped)
        XCTAssertTrue(recoveredStop.interrupted)
        XCTAssertEqual(recoveredStop.counters.interruptions, 1)
        XCTAssertEqual(recoveredStop.counters.framesDropped, 0)
        XCTAssertEqual(recoveredStop.durationSeconds, 0.5, accuracy: 0.01)
    }

    func testDualSyntheticWavDifferentTonesParallelIsolation() async throws {
        let wavA = tempDir.appendingPathComponent("tone-a-440.wav")
        let wavB = tempDir.appendingPathComponent("tone-b-1000.wav")
        let outA = tempDir.appendingPathComponent("rec-a-440.wav")
        let outB = tempDir.appendingPathComponent("rec-b-1000.wav")

        try WavCodec.write(
            WavCodec.generateSineTone(frequencyHz: 440, durationSeconds: 0.5, sampleRate: 44_100),
            to: wavA
        )
        try WavCodec.write(
            WavCodec.generateSineTone(frequencyHz: 1000, durationSeconds: 0.5, sampleRate: 44_100),
            to: wavB
        )

        let recA = RecorderAudioInput()
        let recB = RecorderAudioInput()
        let engA = EngineTapAudioInput()
        let engB = EngineTapAudioInput()

        async let recAResult: InputLifecycleResult = {
            _ = try await recA.prepare(config: AudioInputConfig(
                sessionId: "parallel-rec-a",
                sourceWavURL: wavA,
                inputSourceLabel: "synthetic:tone-a-440.wav",
                targetSampleRate: 16_000,
                targetChannels: 1,
                outputWavURL: outA
            ))
            _ = try await recA.start()
            return try await recA.stop()
        }()

        async let recBResult: InputLifecycleResult = {
            _ = try await recB.prepare(config: AudioInputConfig(
                sessionId: "parallel-rec-b",
                sourceWavURL: wavB,
                inputSourceLabel: "synthetic:tone-b-1000.wav",
                targetSampleRate: 16_000,
                targetChannels: 1,
                outputWavURL: outB
            ))
            _ = try await recB.start()
            return try await recB.stop()
        }()

        async let engAResult: (InputLifecycleResult, PCMBuffer?) = {
            _ = try await engA.prepare(config: AudioInputConfig(
                sessionId: "parallel-eng-a",
                sourceWavURL: wavA,
                inputSourceLabel: "synthetic:tone-a-440.wav",
                targetSampleRate: 16_000,
                targetChannels: 1,
                bufferFrameCapacity: 512
            ))
            _ = try await engA.start()
            return (try await engA.stop(), await engA.capturedBuffer())
        }()

        async let engBResult: (InputLifecycleResult, PCMBuffer?) = {
            _ = try await engB.prepare(config: AudioInputConfig(
                sessionId: "parallel-eng-b",
                sourceWavURL: wavB,
                inputSourceLabel: "synthetic:tone-b-1000.wav",
                targetSampleRate: 16_000,
                targetChannels: 1,
                bufferFrameCapacity: 512
            ))
            _ = try await engB.start()
            return (try await engB.stop(), await engB.capturedBuffer())
        }()

        let rA = try await recAResult
        let rB = try await recBResult
        let (eA, bufA) = try await engAResult
        let (eB, bufB) = try await engBResult

        // Verify Recorder isolation
        XCTAssertEqual(try XCTUnwrap(rA.spectrum).dominantFrequencyHz, 440.0, accuracy: 5.0)
        XCTAssertEqual(try XCTUnwrap(rB.spectrum).dominantFrequencyHz, 1000.0, accuracy: 5.0)

        // Verify Engine isolation & zero cross-talk
        XCTAssertEqual(try XCTUnwrap(eA.spectrum).dominantFrequencyHz, 440.0, accuracy: 5.0)
        XCTAssertEqual(try XCTUnwrap(eB.spectrum).dominantFrequencyHz, 1000.0, accuracy: 5.0)

        let capturedA = try XCTUnwrap(bufA)
        let capturedB = try XCTUnwrap(bufB)
        XCTAssertLessThan(SpectrumAnalyzer.magnitude(at: 1000, in: capturedA), 0.01)
        XCTAssertLessThan(SpectrumAnalyzer.magnitude(at: 440, in: capturedB), 0.01)
    }
}

private final class TapCounter: @unchecked Sendable {
    private let lock = NSLock()
    private var frames = 0

    var totalFrames: Int {
        lock.lock()
        defer { lock.unlock() }
        return frames
    }

    func record(frames count: Int) {
        lock.lock()
        frames += count
        lock.unlock()
    }
}
