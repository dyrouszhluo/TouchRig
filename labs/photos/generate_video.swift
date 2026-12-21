import AVFoundation
import CoreGraphics
import CoreVideo
import Foundation

// Usage: swift generate_video.swift <8-hex-marker> <output-mp4-path>
guard CommandLine.arguments.count == 3 else {
    fputs("Usage: swift generate_video.swift <8-hex-marker> <output-mp4-path>\n", stderr)
    exit(2)
}

let marker = CommandLine.arguments[1].uppercased()
let outputURL = URL(fileURLWithPath: CommandLine.arguments[2])

guard marker.count == 8, marker.allSatisfy({ "0123456789ABCDEF".contains($0) }) else {
    fputs("Marker must be 8 hex chars\n", stderr)
    exit(2)
}

let width = 320
let height = 240
let blockSize = 32
let fps: Int32 = 15
let frameCount = 15  // 1.0 second

func nibbleToRGB(_ nibble: Int) -> (UInt8, UInt8, UInt8) {
    var r: UInt8 = (nibble & 0b1000) != 0 ? 220 : 35
    var g: UInt8 = (nibble & 0b0100) != 0 ? 220 : 35
    var b: UInt8 = (nibble & 0b0010) != 0 ? 220 : 35
    if (nibble & 0b0001) != 0 {
        r = r == 220 ? 160 : 100
        g = g == 220 ? 160 : 100
        b = b == 220 ? 160 : 100
    }
    return (r, g, b)
}

let nibbles = marker.map { Int(String($0), radix: 16)! }

try? FileManager.default.removeItem(at: outputURL)
try FileManager.default.createDirectory(at: outputURL.deletingLastPathComponent(), withIntermediateDirectories: true)

let writer = try AVAssetWriter(outputURL: outputURL, fileType: .mp4)
let videoSettings: [String: Any] = [
    AVVideoCodecKey: AVVideoCodecType.h264,
    AVVideoWidthKey: width,
    AVVideoHeightKey: height,
]
let input = AVAssetWriterInput(mediaType: .video, outputSettings: videoSettings)
input.expectsMediaDataInRealTime = false

let adaptor = AVAssetWriterInputPixelBufferAdaptor(
    assetWriterInput: input,
    sourcePixelBufferAttributes: [
        kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
        kCVPixelBufferWidthKey as String: width,
        kCVPixelBufferHeightKey as String: height,
    ]
)

guard writer.canAdd(input) else {
    fputs("Cannot add writer input\n", stderr)
    exit(1)
}
writer.add(input)
guard writer.startWriting() else {
    fputs("startWriting failed: \(String(describing: writer.error))\n", stderr)
    exit(1)
}
writer.startSession(atSourceTime: .zero)

for frameIdx in 0..<frameCount {
    while !input.isReadyForMoreMediaData {
        Thread.sleep(forTimeInterval: 0.005)
    }
    var pixelBufferOut: CVPixelBuffer?
    let status: CVReturn
    if let pool = adaptor.pixelBufferPool {
        status = CVPixelBufferPoolCreatePixelBuffer(nil, pool, &pixelBufferOut)
    } else {
        status = CVPixelBufferCreate(
            kCFAllocatorDefault,
            width,
            height,
            kCVPixelFormatType_32BGRA,
            nil,
            &pixelBufferOut
        )
    }
    guard status == kCVReturnSuccess, let pb = pixelBufferOut else {
        fputs("Failed to allocate pixel buffer: \(status)\n", stderr)
        exit(1)
    }

    CVPixelBufferLockBaseAddress(pb, [])
    if let base = CVPixelBufferGetBaseAddress(pb) {
        let bytesPerRow = CVPixelBufferGetBytesPerRow(pb)
        let ptr = base.assumingMemoryBound(to: UInt8.self)
        for y in 0..<height {
            let row = ptr + y * bytesPerRow
            for x in 0..<width {
                let px = row + x * 4
                let (r, g, b): (UInt8, UInt8, UInt8)
                if y < blockSize && (x / blockSize) < 8 {
                    (r, g, b) = nibbleToRGB(nibbles[x / blockSize])
                } else {
                    (r, g, b) = (24, 28, 36)
                }
                px[0] = b
                px[1] = g
                px[2] = r
                px[3] = 255
            }
        }
    }
    CVPixelBufferUnlockBaseAddress(pb, [])

    let pts = CMTime(value: CMTimeValue(frameIdx), timescale: fps)
    adaptor.append(pb, withPresentationTime: pts)
}

input.markAsFinished()
let sem = DispatchSemaphore(value: 0)
writer.finishWriting { sem.signal() }
sem.wait()

if writer.status != .completed {
    fputs("AVAssetWriter failed: \(String(describing: writer.error))\n", stderr)
    exit(1)
}
