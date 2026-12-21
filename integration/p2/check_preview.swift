import CoreGraphics
import Foundation
import ImageIO

// The integration fixture renders dark and light elements. A valid, all-black
// JPEG also has correct framing, so exercise the decoder and test contrast.
let input = FileHandle.standardInput.readDataToEndOfFile()
guard input.count <= 2 * 1024 * 1024,
      let source = CGImageSourceCreateWithData(input as CFData, nil),
      let image = CGImageSourceCreateImageAtIndex(source, 0, nil),
      image.width > 100, image.width <= 1200, image.height > 100, image.height <= 850 else {
    exit(1)
}
// Only the Input Lab fixture uses blue ink in this part of its canvas.
// Decode one preview in memory. A retry would conceal a stale first frame.
if CommandLine.arguments.dropFirst().first == "--ink" {
    let width = image.width, height = image.height
    var rgba = [UInt8](repeating: 0, count: width * height * 4)
    rgba.withUnsafeMutableBytes { bytes in
        guard let context = CGContext(
            data: bytes.baseAddress, width: width, height: height,
            bitsPerComponent: 8, bytesPerRow: width * 4, space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else { exit(1) }
        context.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
    }
    var ink = 0
    for y in (height * 55 / 100)..<(height * 93 / 100) {
        for x in (width / 10)..<(width * 9 / 10) {
            let i = 4 * (y * width + x)
            let blue = Int(rgba[i + 2])
            if blue >= 150 && blue - Int(rgba[i]) > 55 && blue - Int(rgba[i + 1]) > 20 {
                ink += 1
            }
        }
    }
    print(ink)
    exit(0)
}
let side = 64
var pixels = [UInt8](repeating: 0, count: side * side)
pixels.withUnsafeMutableBytes { bytes in
    guard let context = CGContext(data: bytes.baseAddress, width: side, height: side,
                                  bitsPerComponent: 8, bytesPerRow: side,
                                  space: CGColorSpaceCreateDeviceGray(), bitmapInfo: 0) else { exit(1) }
    context.interpolationQuality = .medium
    context.draw(image, in: CGRect(x: 0, y: 0, width: side, height: side))
}
guard pixels.filter({ $0 < 90 }).count > 50, pixels.filter({ $0 > 180 }).count > 50 else { exit(2) }
print("\(image.width)x\(image.height)")
