import AVFoundation
import CoreVideo
import Foundation

/// Generates deterministic 640x480 BGRA color-bar frames and encodes/decodes local .mov video via AVFoundation.
public enum ColorBarVideo {
    public static let defaultWidth: Int = 640
    public static let defaultHeight: Int = 480
    public static let defaultBytesPerRow: Int = 640 * 4

    /// 8-bar SMPTE-like BGRA palette (B, G, R, A).
    private static let palette: [(UInt8, UInt8, UInt8, UInt8)] = [
        (235, 235, 235, 255), // White
        (16, 235, 235, 255),  // Yellow
        (235, 235, 16, 255),  // Cyan
        (16, 235, 16, 255),   // Green
        (235, 16, 235, 255),  // Magenta
        (16, 16, 235, 255),   // Red
        (235, 16, 16, 255),   // Blue
        (16, 16, 16, 255)     // Black
    ]

    /// Generates a deterministic 640x480 BGRA frame with horizontally shifting color bars
    /// and a frame-index marker strip at the top so every frame has a distinct pixel digest.
    public static func makeColorBarBGRA(
        frameIndex: Int,
        width: Int = defaultWidth,
        height: Int = defaultHeight
    ) -> Data {
        let bytesPerRow = width * 4
        var data = Data(count: bytesPerRow * height)
        let barWidth = max(1, width / palette.count)
        let shift = (frameIndex * 16) % width

        data.withUnsafeMutableBytes { raw in
            guard let ptr = raw.bindMemory(to: UInt8.self).baseAddress else { return }
            for y in 0..<height {
                let rowOffset = y * bytesPerRow
                for x in 0..<width {
                    let px = rowOffset + x * 4
                    if y < 16 {
                        // Top 16px: deterministic binary marker of frameIndex
                        let bit = (x / 16) % 16
                        let isSet = ((frameIndex >> bit) & 1) == 1
                        let v: UInt8 = isSet ? 255 : 0
                        ptr[px] = v
                        ptr[px + 1] = v
                        ptr[px + 2] = v
                        ptr[px + 3] = 255
                    } else {
                        let barIdx = (((x + shift) % width) / barWidth) % palette.count
                        let c = palette[barIdx]
                        ptr[px] = c.0
                        ptr[px + 1] = c.1
                        ptr[px + 2] = c.2
                        ptr[px + 3] = c.3
                    }
                }
            }
        }
        return data
    }

    /// Writes a local color-bar `.mov` file (H.264) using AVAssetWriter.
    public static func writeColorBarVideo(
        to url: URL,
        frameCount: Int = 15,
        fps: Int32 = 30,
        width: Int = defaultWidth,
        height: Int = defaultHeight
    ) throws {
        try? FileManager.default.removeItem(at: url)

        let writer = try AVAssetWriter(outputURL: url, fileType: .mov)
        let settings: [String: Any] = [
            AVVideoCodecKey: AVVideoCodecType.h264,
            AVVideoWidthKey: width,
            AVVideoHeightKey: height
        ]
        let input = AVAssetWriterInput(mediaType: .video, outputSettings: settings)
        input.expectsMediaDataInRealTime = false

        let attrs: [String: Any] = [
            kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32BGRA),
            kCVPixelBufferWidthKey as String: width,
            kCVPixelBufferHeightKey as String: height
        ]
        let adaptor = AVAssetWriterInputPixelBufferAdaptor(
            assetWriterInput: input,
            sourcePixelBufferAttributes: attrs
        )

        guard writer.canAdd(input) else {
            throw FrameError.videoError("Cannot add AVAssetWriterInput")
        }
        writer.add(input)
        guard writer.startWriting() else {
            throw FrameError.videoError("AVAssetWriter failed to start: \(writer.error?.localizedDescription ?? "unknown")")
        }
        writer.startSession(atSourceTime: .zero)

        let bytesPerRow = width * 4
        for idx in 0..<frameCount {
            while !input.isReadyForMoreMediaData {
                Thread.sleep(forTimeInterval: 0.002)
            }
            var pixelBufferOpt: CVPixelBuffer?
            let status = CVPixelBufferCreate(
                kCFAllocatorDefault,
                width,
                height,
                kCVPixelFormatType_32BGRA,
                attrs as CFDictionary,
                &pixelBufferOpt
            )
            guard status == kCVReturnSuccess, let pixelBuffer = pixelBufferOpt else {
                throw FrameError.videoError("CVPixelBufferCreate failed: \(status)")
            }

            let bgra = makeColorBarBGRA(frameIndex: idx, width: width, height: height)
            CVPixelBufferLockBaseAddress(pixelBuffer, [])
            if let dstBase = CVPixelBufferGetBaseAddress(pixelBuffer) {
                let dstStride = CVPixelBufferGetBytesPerRow(pixelBuffer)
                bgra.withUnsafeBytes { srcRaw in
                    guard let srcBase = srcRaw.baseAddress else { return }
                    for y in 0..<height {
                        memcpy(
                            dstBase.advanced(by: y * dstStride),
                            srcBase.advanced(by: y * bytesPerRow),
                            bytesPerRow
                        )
                    }
                }
            }
            CVPixelBufferUnlockBaseAddress(pixelBuffer, [])

            let pts = CMTime(value: CMTimeValue(idx), timescale: fps)
            guard adaptor.append(pixelBuffer, withPresentationTime: pts) else {
                throw FrameError.videoError("Failed to append frame \(idx): \(writer.error?.localizedDescription ?? "unknown")")
            }
        }

        input.markAsFinished()
        let sem = DispatchSemaphore(value: 0)
        writer.finishWriting {
            sem.signal()
        }
        sem.wait()

        if writer.status != .completed {
            throw FrameError.videoError("AVAssetWriter status=\(writer.status.rawValue): \(writer.error?.localizedDescription ?? "unknown")")
        }
    }

    /// Decodes a local video file into FrameV1 frames (640x480 BGRA, stride 2560, top-left, no mirror).
    public static func decodeVideoToFrames(
        url: URL,
        streamId: UInt32 = 1,
        generation: UInt32 = 1,
        startSeq: UInt64 = 1
    ) throws -> [FrameV1] {
        let asset = AVURLAsset(url: url)
        guard let track = asset.tracks(withMediaType: .video).first else {
            throw FrameError.videoError("No video track in \(url.path)")
        }
        let reader = try AVAssetReader(asset: asset)
        let outputSettings: [String: Any] = [
            kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32BGRA)
        ]
        let output = AVAssetReaderTrackOutput(track: track, outputSettings: outputSettings)
        output.alwaysCopiesSampleData = false
        guard reader.canAdd(output) else {
            throw FrameError.videoError("Cannot add AVAssetReaderTrackOutput")
        }
        reader.add(output)
        guard reader.startReading() else {
            throw FrameError.videoError("AVAssetReader failed to start: \(reader.error?.localizedDescription ?? "unknown")")
        }

        var frames: [FrameV1] = []
        var seq = startSeq
        while let sampleBuffer = output.copyNextSampleBuffer() {
            guard let imageBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { continue }
            CVPixelBufferLockBaseAddress(imageBuffer, .readOnly)
            defer { CVPixelBufferUnlockBaseAddress(imageBuffer, .readOnly) }

            let width = CVPixelBufferGetWidth(imageBuffer)
            let height = CVPixelBufferGetHeight(imageBuffer)
            let srcStride = CVPixelBufferGetBytesPerRow(imageBuffer)
            let dstStride = width * 4
            var data = Data(count: dstStride * height)

            if let srcBase = CVPixelBufferGetBaseAddress(imageBuffer) {
                data.withUnsafeMutableBytes { dstRaw in
                    guard let dstBase = dstRaw.baseAddress else { return }
                    for y in 0..<height {
                        memcpy(
                            dstBase.advanced(by: y * dstStride),
                            srcBase.advanced(by: y * srcStride),
                            dstStride
                        )
                    }
                }
            }

            let ptsNs = MonotonicClock.nowNanoseconds()
            let desc = FrameDescriptor(
                streamId: streamId,
                generation: generation,
                seq: seq,
                ptsNs: ptsNs,
                width: UInt32(width),
                height: UInt32(height),
                bytesPerRow: UInt32(dstStride),
                pixelFormat: .bgra,
                orientation: .up,
                mirrored: false,
                payloadLength: UInt32(data.count)
            )
            frames.append(try FrameV1(descriptor: desc, data: data))
            seq += 1
        }

        if reader.status == .failed {
            throw FrameError.videoError("AVAssetReader failed: \(reader.error?.localizedDescription ?? "unknown")")
        }
        return frames
    }
}
