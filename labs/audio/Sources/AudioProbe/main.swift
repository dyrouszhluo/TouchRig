import AudioLab
import Foundation

struct ProbeReport: Codable {
    let recorder440Hz: InputLifecycleResult
    let engine880Hz: InputLifecycleResult
    let silenceRecorder: InputLifecycleResult
    let permissionDeniedObserved: Bool
    let interruptionObserved: Bool
    let parallelSessionA440Hz: InputLifecycleResult
    let parallelSessionB1000Hz: InputLifecycleResult
    let crossTalkAat1000Hz: Double
    let crossTalkBat440Hz: Double
}

@main
struct AudioProbeMain {
    static func main() async throws {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("audiolab-probe-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let wav440 = tempDir.appendingPathComponent("tone-440hz.wav")
        let wav880 = tempDir.appendingPathComponent("tone-880hz.wav")
        let wav1000 = tempDir.appendingPathComponent("tone-1000hz.wav")
        let wavSilence = tempDir.appendingPathComponent("silence.wav")

        try WavCodec.write(WavCodec.generateSineTone(frequencyHz: 440, durationSeconds: 0.5, sampleRate: 44_100), to: wav440)
        try WavCodec.write(WavCodec.generateSineTone(frequencyHz: 880, durationSeconds: 0.5, sampleRate: 44_100), to: wav880)
        try WavCodec.write(WavCodec.generateSineTone(frequencyHz: 1000, durationSeconds: 0.5, sampleRate: 44_100), to: wav1000)
        try WavCodec.write(WavCodec.generateSilence(durationSeconds: 0.5, sampleRate: 44_100), to: wavSilence)

        // 1. Recorder 440 Hz
        let recorder = RecorderAudioInput()
        _ = try await recorder.prepare(config: AudioInputConfig(
            sessionId: "rec-440",
            sourceWavURL: wav440,
            inputSourceLabel: "synthetic:tone-440hz.wav",
            targetSampleRate: 16_000,
            targetChannels: 1,
            outputWavURL: tempDir.appendingPathComponent("out-rec-440.wav")
        ))
        _ = try await recorder.start()
        let recResult = try await recorder.stop()

        // 2. Engine 880 Hz
        let engine = EngineTapAudioInput()
        _ = try await engine.prepare(config: AudioInputConfig(
            sessionId: "eng-880",
            sourceWavURL: wav880,
            inputSourceLabel: "synthetic:tone-880hz.wav",
            targetSampleRate: 16_000,
            targetChannels: 1,
            bufferFrameCapacity: 512
        ))
        _ = try await engine.start()
        let engResult = try await engine.stop()

        // 3. Silence
        let silenceRec = RecorderAudioInput()
        _ = try await silenceRec.prepare(config: AudioInputConfig(
            sessionId: "rec-silence",
            sourceWavURL: wavSilence,
            inputSourceLabel: "synthetic:silence.wav",
            targetSampleRate: 16_000,
            targetChannels: 1,
            outputWavURL: tempDir.appendingPathComponent("out-silence.wav")
        ))
        _ = try await silenceRec.start()
        let silenceResult = try await silenceRec.stop()

        // 4. Permission Denied
        let deniedRec = RecorderAudioInput()
        var deniedObserved = false
        do {
            _ = try await deniedRec.prepare(config: AudioInputConfig(
                sessionId: "rec-denied",
                sourceWavURL: wav440,
                inputSourceLabel: "synthetic:tone-440hz.wav",
                permission: .denied
            ))
        } catch AudioInputError.permissionDenied(.denied) {
            deniedObserved = true
        }

        // 5. Interruption
        let intEng = EngineTapAudioInput()
        _ = try await intEng.prepare(config: AudioInputConfig(
            sessionId: "eng-interrupted",
            sourceWavURL: wav440,
            inputSourceLabel: "synthetic:tone-440hz.wav",
            targetSampleRate: 16_000,
            targetChannels: 1,
            bufferFrameCapacity: 512
        ))
        _ = try await intEng.startPartial(frames: 2048)
        _ = await intEng.interrupt(reason: "simulated_route_loss")
        let intStop = try await intEng.stop()
        let interruptionObserved = intStop.interrupted && intStop.subscriptionStatus == .interrupted

        // 6. Dual Parallel Isolation (440 Hz vs 1000 Hz)
        let engA = EngineTapAudioInput()
        let engB = EngineTapAudioInput()
        async let runA: (InputLifecycleResult, PCMBuffer?) = {
            _ = try await engA.prepare(config: AudioInputConfig(
                sessionId: "parallel-a-440",
                sourceWavURL: wav440,
                inputSourceLabel: "synthetic:tone-440hz.wav",
                targetSampleRate: 16_000,
                targetChannels: 1,
                bufferFrameCapacity: 512
            ))
            _ = try await engA.start()
            let res = try await engA.stop()
            return (res, await engA.capturedBuffer())
        }()
        async let runB: (InputLifecycleResult, PCMBuffer?) = {
            _ = try await engB.prepare(config: AudioInputConfig(
                sessionId: "parallel-b-1000",
                sourceWavURL: wav1000,
                inputSourceLabel: "synthetic:tone-1000hz.wav",
                targetSampleRate: 16_000,
                targetChannels: 1,
                bufferFrameCapacity: 512
            ))
            _ = try await engB.start()
            let res = try await engB.stop()
            return (res, await engB.capturedBuffer())
        }()

        let (resA, bufA) = try await runA
        let (resB, bufB) = try await runB
        let crossA = bufA.map { SpectrumAnalyzer.magnitude(at: 1000, in: $0) } ?? -1
        let crossB = bufB.map { SpectrumAnalyzer.magnitude(at: 440, in: $0) } ?? -1

        // Sanitize outputFilePath before printing
        func sanitize(_ r: InputLifecycleResult) -> InputLifecycleResult {
            InputLifecycleResult(
                sessionId: r.sessionId,
                deliveryLayer: r.deliveryLayer,
                subscriptionStatus: r.subscriptionStatus,
                counters: r.counters,
                inputSource: r.inputSource,
                sampleRate: r.sampleRate,
                channelCount: r.channelCount,
                durationSeconds: r.durationSeconds,
                spectrum: r.spectrum,
                openedHardwareMic: r.openedHardwareMic,
                interrupted: r.interrupted,
                outputFilePath: r.outputFilePath.map { URL(fileURLWithPath: $0).lastPathComponent }
            )
        }

        let report = ProbeReport(
            recorder440Hz: sanitize(recResult),
            engine880Hz: sanitize(engResult),
            silenceRecorder: sanitize(silenceResult),
            permissionDeniedObserved: deniedObserved,
            interruptionObserved: interruptionObserved,
            parallelSessionA440Hz: sanitize(resA),
            parallelSessionB1000Hz: sanitize(resB),
            crossTalkAat1000Hz: crossA,
            crossTalkBat440Hz: crossB
        )

        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        let data = try encoder.encode(report)
        print(String(decoding: data, as: UTF8.self))
    }
}
