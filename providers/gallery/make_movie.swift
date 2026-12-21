import AVFoundation
import CoreGraphics
import CoreMedia
import CoreVideo
import Foundation

// Offline synthetic short movie generator for AppLoop gallery testing.
// Usage: make_movie <output_path>

guard CommandLine.arguments.count == 2 else {
    fputs("Usage: make_movie <output_path>\n", stderr)
    exit(2)
}

let outputURL = URL(fileURLWithPath: CommandLine.arguments[1])
let fileManager = FileManager.default
if fileManager.fileExists(atPath: outputURL.path) {
    try? fileManager.removeItem(at: outputURL)
}

let width = 160
let height = 120
let fps: Int32 = 10
let frameCount = 10

let fileType: AVFileType = outputURL.pathExtension.lowercased() == "mp4" ? .mp4 : .mov

do {
    let writer = try AVAssetWriter(outputURL: outputURL, fileType: fileType)
    let settings: [String: Any] = [
        AVVideoCodecKey: AVVideoCodecType.h264,
        AVVideoWidthKey: width,
        AVVideoHeightKey: height,
        AVVideoCompressionPropertiesKey: [
            AVVideoAverageBitRateKey: 200_000,
            AVVideoMaxKeyFrameIntervalKey: 10,
        ],
    ]
    let input = AVAssetWriterInput(mediaType: .video, outputSettings: settings)
    input.expectsMediaDataInRealTime = false

    let sourceAttributes: [String: Any] = [
        kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32BGRA),
        kCVPixelBufferWidthKey as String: width,
        kCVPixelBufferHeightKey as String: height,
    ]
    let adaptor = AVAssetWriterInputPixelBufferAdaptor(
        assetWriterInput: input,
        sourcePixelBufferAttributes: sourceAttributes
    )

    guard writer.canAdd(input) else {
        fputs("Cannot add video input\n", stderr)
        exit(1)
    }
    writer.add(input)

    guard writer.startWriting() else {
        fputs("Failed to start writing\n", stderr)
        exit(1)
    }
    writer.startSession(atSourceTime: .zero)

    let colorSpace = CGColorSpaceCreateDeviceRGB()
    let bitmapInfo = CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.premultipliedFirst.rawValue

    for frameIndex in 0..<frameCount {
        while !input.isReadyForMoreMediaData {
            Thread.sleep(forTimeInterval: 0.005)
        }
        var pixelBufferOpt: CVPixelBuffer?
        guard let pool = adaptor.pixelBufferPool else {
            fputs("Missing pixel buffer pool\n", stderr)
            exit(1)
        }
        let status = CVPixelBufferPoolCreatePixelBuffer(kCFAllocatorDefault, pool, &pixelBufferOpt)
        guard status == kCVReturnSuccess, let pixelBuffer = pixelBufferOpt else {
            fputs("Failed to allocate pixel buffer\n", stderr)
            exit(1)
        }

        CVPixelBufferLockBaseAddress(pixelBuffer, [])
        if let base = CVPixelBufferGetBaseAddress(pixelBuffer),
           let ctx = CGContext(
               data: base,
               width: width,
               height: height,
               bitsPerComponent: 8,
               bytesPerRow: CVPixelBufferGetBytesPerRow(pixelBuffer),
               space: colorSpace,
               bitmapInfo: bitmapInfo
           ) {
            // Deterministic color background + moving marker square
            ctx.setFillColor(red: 0.12, green: 0.16, blue: 0.24, alpha: 1.0)
            ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))

            let barWidth = CGFloat(width) / 4.0
            let colors: [(CGFloat, CGFloat, CGFloat)] = [
                (0.90, 0.28, 0.25),
                (0.20, 0.72, 0.45),
                (0.20, 0.52, 0.90),
                (0.95, 0.78, 0.20),
            ]
            for (i, c) in colors.enumerated() {
                ctx.setFillColor(red: c.0, green: c.1, blue: c.2, alpha: 1.0)
                ctx.fill(CGRect(x: CGFloat(i) * barWidth, y: 0, width: barWidth, height: 24))
            }

            let x = CGFloat(12 + frameIndex * 12)
            ctx.setFillColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 1.0)
            ctx.fill(CGRect(x: x, y: 48, width: 24, height: 24))
        }
        CVPixelBufferUnlockBaseAddress(pixelBuffer, [])

        let time = CMTime(value: CMTimeValue(frameIndex), timescale: fps)
        if !adaptor.append(pixelBuffer, withPresentationTime: time) {
            fputs("Failed to append frame\n", stderr)
            exit(1)
        }
    }

    input.markAsFinished()
    let semaphore = DispatchSemaphore(value: 0)
    writer.finishWriting {
        semaphore.signal()
    }
    semaphore.wait()

    if writer.status != .completed {
        fputs("Writer did not complete\n", stderr)
        exit(1)
    }
} catch {
    fputs("Movie generation failed\n", stderr)
    exit(1)
}
