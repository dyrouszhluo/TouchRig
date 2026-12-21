import Foundation

/// Decoded PCM audio buffer normalized to [-1.0, 1.0] interleaved Float samples.
public struct PCMBuffer: Sendable, Equatable {
    public let sampleRate: Int
    public let channelCount: Int
    public let samples: [Float]

    public var frameCount: Int {
        channelCount > 0 ? samples.count / channelCount : 0
    }

    public var durationSeconds: Double {
        sampleRate > 0 ? Double(frameCount) / Double(sampleRate) : 0
    }

    public init(sampleRate: Int, channelCount: Int, samples: [Float]) {
        self.sampleRate = sampleRate
        self.channelCount = channelCount
        self.samples = samples
    }

    /// Extract mono samples by averaging channels per frame.
    public func monoSamples() -> [Float] {
        guard channelCount > 1 else { return samples }
        let frames = frameCount
        var mono = [Float](repeating: 0, count: frames)
        let inv = 1.0 / Float(channelCount)
        for f in 0..<frames {
            var sum: Float = 0
            let base = f * channelCount
            for c in 0..<channelCount {
                sum += samples[base + c]
            }
            mono[f] = sum * inv
        }
        return mono
    }

    /// Resample and convert channel count to match consumer requirements.
    public func converted(toSampleRate targetRate: Int, channels targetChannels: Int) -> PCMBuffer {
        let monoSource = monoSamples()
        let srcFrames = monoSource.count
        guard srcFrames > 0, sampleRate > 0, targetRate > 0, targetChannels > 0 else {
            return PCMBuffer(sampleRate: targetRate, channelCount: targetChannels, samples: [])
        }

        let resampledMono: [Float]
        if sampleRate == targetRate {
            resampledMono = monoSource
        } else {
            let ratio = Double(sampleRate) / Double(targetRate)
            let outFrames = max(1, Int((Double(srcFrames) / ratio).rounded()))
            var out = [Float](repeating: 0, count: outFrames)
            for i in 0..<outFrames {
                let srcPos = Double(i) * ratio
                let idx0 = min(Int(srcPos), srcFrames - 1)
                let idx1 = min(idx0 + 1, srcFrames - 1)
                let frac = Float(srcPos - Double(idx0))
                out[i] = monoSource[idx0] * (1.0 - frac) + monoSource[idx1] * frac
            }
            resampledMono = out
        }

        if targetChannels == 1 {
            return PCMBuffer(sampleRate: targetRate, channelCount: 1, samples: resampledMono)
        }

        var interleaved = [Float](repeating: 0, count: resampledMono.count * targetChannels)
        for (i, sample) in resampledMono.enumerated() {
            let base = i * targetChannels
            for c in 0..<targetChannels {
                interleaved[base + c] = sample
            }
        }
        return PCMBuffer(sampleRate: targetRate, channelCount: targetChannels, samples: interleaved)
    }
}

/// Pure Swift 16-bit PCM WAV generator, reader, and writer.
public enum WavCodec {
    public static func generateSineTone(
        frequencyHz: Double,
        durationSeconds: Double,
        sampleRate: Int = 44_100,
        channelCount: Int = 1,
        amplitude: Float = 0.6
    ) -> PCMBuffer {
        let frames = max(0, Int((durationSeconds * Double(sampleRate)).rounded()))
        var samples = [Float](repeating: 0, count: frames * channelCount)
        let angular = 2.0 * Double.pi * frequencyHz / Double(sampleRate)
        for f in 0..<frames {
            let value = Float(sin(angular * Double(f))) * amplitude
            let base = f * channelCount
            for c in 0..<channelCount {
                samples[base + c] = value
            }
        }
        return PCMBuffer(sampleRate: sampleRate, channelCount: channelCount, samples: samples)
    }

    public static func generateSilence(
        durationSeconds: Double,
        sampleRate: Int = 44_100,
        channelCount: Int = 1
    ) -> PCMBuffer {
        let frames = max(0, Int((durationSeconds * Double(sampleRate)).rounded()))
        return PCMBuffer(
            sampleRate: sampleRate,
            channelCount: channelCount,
            samples: [Float](repeating: 0, count: frames * channelCount)
        )
    }

    public static func write(_ buffer: PCMBuffer, to url: URL) throws {
        let bitsPerSample: UInt16 = 16
        let bytesPerSample = Int(bitsPerSample / 8)
        let dataSize = UInt32(buffer.samples.count * bytesPerSample)
        let riffChunkSize = UInt32(36) + dataSize
        let byteRate = UInt32(buffer.sampleRate * buffer.channelCount * bytesPerSample)
        let blockAlign = UInt16(buffer.channelCount * bytesPerSample)

        var data = Data(capacity: 44 + Int(dataSize))
        data.append(contentsOf: "RIFF".utf8)
        appendLE(&data, riffChunkSize)
        data.append(contentsOf: "WAVE".utf8)

        data.append(contentsOf: "fmt ".utf8)
        appendLE(&data, UInt32(16)) // PCM fmt chunk size
        appendLE(&data, UInt16(1))  // PCM format
        appendLE(&data, UInt16(buffer.channelCount))
        appendLE(&data, UInt32(buffer.sampleRate))
        appendLE(&data, byteRate)
        appendLE(&data, blockAlign)
        appendLE(&data, bitsPerSample)

        data.append(contentsOf: "data".utf8)
        appendLE(&data, dataSize)

        for sample in buffer.samples {
            let clamped = max(-1.0, min(1.0, sample))
            let scaled = Int16((clamped * Float(Int16.max)).rounded())
            appendLE(&data, scaled)
        }

        do {
            try FileManager.default.createDirectory(
                at: url.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            try data.write(to: url, options: .atomic)
        } catch {
            throw AudioInputError.ioFailure("Failed to write WAV at \(url.path): \(error.localizedDescription)")
        }
    }

    public static func read(from url: URL) throws -> PCMBuffer {
        let data: Data
        do {
            data = try Data(contentsOf: url)
        } catch {
            throw AudioInputError.invalidSource("Unable to read WAV at \(url.path): \(error.localizedDescription)")
        }

        guard data.count >= 44 else {
            throw AudioInputError.invalidSource("WAV file too small (\(data.count) bytes).")
        }
        guard String(decoding: data[0..<4], as: UTF8.self) == "RIFF",
              String(decoding: data[8..<12], as: UTF8.self) == "WAVE" else {
            throw AudioInputError.invalidSource("Invalid RIFF/WAVE header.")
        }

        var offset = 12
        var sampleRate = 0
        var channelCount = 0
        var bitsPerSample = 0
        var pcmDataRange: Range<Int>?

        while offset + 8 <= data.count {
            let chunkID = String(decoding: data[offset..<(offset + 4)], as: UTF8.self)
            let chunkSize = Int(readUInt32LE(data, at: offset + 4))
            let bodyStart = offset + 8
            let bodyEnd = bodyStart + chunkSize
            guard bodyEnd <= data.count else {
                throw AudioInputError.invalidSource("Truncated WAV chunk '\(chunkID)'.")
            }

            if chunkID == "fmt " {
                guard chunkSize >= 16 else {
                    throw AudioInputError.invalidSource("Invalid fmt chunk size \(chunkSize).")
                }
                let audioFormat = readUInt16LE(data, at: bodyStart)
                guard audioFormat == 1 else {
                    throw AudioInputError.invalidSource("Unsupported WAV audio format \(audioFormat); expected PCM (1).")
                }
                channelCount = Int(readUInt16LE(data, at: bodyStart + 2))
                sampleRate = Int(readUInt32LE(data, at: bodyStart + 4))
                bitsPerSample = Int(readUInt16LE(data, at: bodyStart + 14))
            } else if chunkID == "data" {
                pcmDataRange = bodyStart..<bodyEnd
            }

            offset = bodyEnd + (chunkSize % 2)
        }

        guard sampleRate > 0, channelCount > 0, bitsPerSample == 16, let range = pcmDataRange else {
            throw AudioInputError.invalidSource("Missing valid 16-bit PCM fmt/data chunks.")
        }

        let sampleCount = (range.upperBound - range.lowerBound) / 2
        var samples = [Float](repeating: 0, count: sampleCount)
        let inv = 1.0 / Float(Int16.max)
        for i in 0..<sampleCount {
            let raw = readInt16LE(data, at: range.lowerBound + i * 2)
            samples[i] = Float(raw) * inv
        }
        return PCMBuffer(sampleRate: sampleRate, channelCount: channelCount, samples: samples)
    }

    private static func appendLE<T: FixedWidthInteger>(_ data: inout Data, _ value: T) {
        var le = value.littleEndian
        withUnsafeBytes(of: &le) { data.append(contentsOf: $0) }
    }

    private static func readUInt16LE(_ data: Data, at offset: Int) -> UInt16 {
        UInt16(data[offset]) | (UInt16(data[offset + 1]) << 8)
    }

    private static func readInt16LE(_ data: Data, at offset: Int) -> Int16 {
        Int16(bitPattern: readUInt16LE(data, at: offset))
    }

    private static func readUInt32LE(_ data: Data, at offset: Int) -> UInt32 {
        UInt32(data[offset])
            | (UInt32(data[offset + 1]) << 8)
            | (UInt32(data[offset + 2]) << 16)
            | (UInt32(data[offset + 3]) << 24)
    }
}
