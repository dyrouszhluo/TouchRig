// stdin is a four-byte big-endian JSON length, JSON, then JPEG or PNG bytes.
// stdout is a freshly encoded PNG. The script has no caller-controlled paths.
import CoreGraphics
import Foundation
import ImageIO

private let maxInput = 8 * 1024 * 1024
private let maxOutput = 16 * 1024 * 1024
private let maxOptions = 8192

private struct Selection: Decodable {
    let kind: String
    let points: [[CGFloat]]
}

private func readInput() throws -> Data {
    let limit = 4 + maxOptions + maxInput
    var input = Data()
    while input.count <= limit {
        guard let chunk = try FileHandle.standardInput.read(upToCount: min(65536, limit + 1 - input.count)),
              !chunk.isEmpty else {
            break
        }
        input.append(chunk)
    }
    return input
}

private func makeOverlay(_ selection: Selection, width: Int, height: Int, stroke: CGFloat) -> CGPath? {
    guard selection.points.allSatisfy({ $0.count == 2 && $0.allSatisfy { (0...1).contains($0) } }) else {
        return nil
    }
    let points = selection.points.map { CGPoint(x: $0[0] * CGFloat(width), y: (1 - $0[1]) * CGFloat(height)) }
    let path = CGMutablePath()
    switch selection.kind {
    case "plain" where points.isEmpty:
        return path
    case "point" where points.count == 1:
        let center = points[0]
        let radius = stroke * 3
        path.addEllipse(in: CGRect(x: center.x - radius, y: center.y - radius,
                                   width: radius * 2, height: radius * 2))
        path.move(to: CGPoint(x: center.x - radius * 1.5, y: center.y))
        path.addLine(to: CGPoint(x: center.x + radius * 1.5, y: center.y))
        path.move(to: CGPoint(x: center.x, y: center.y - radius * 1.5))
        path.addLine(to: CGPoint(x: center.x, y: center.y + radius * 1.5))
    case "rect" where points.count == 2:
        path.addRect(CGRect(x: min(points[0].x, points[1].x), y: min(points[0].y, points[1].y),
                            width: abs(points[0].x - points[1].x), height: abs(points[0].y - points[1].y)))
    case "lasso" where (3...128).contains(points.count):
        path.addLines(between: points)
        path.closeSubpath()
    default:
        return nil
    }
    return path
}

private func render(_ input: Data) -> Data? {
    guard input.count >= 4 else { return nil }
    let length = input.prefix(4).reduce(0) { ($0 << 8) | Int($1) }
    guard (1...maxOptions).contains(length), (1...maxInput).contains(input.count - 4 - length),
          let selection = try? JSONDecoder().decode(Selection.self, from: input[4..<4 + length]) else {
        return nil
    }

    let bytes = input.dropFirst(4 + length)
    let options = [kCGImageSourceShouldCache: false] as CFDictionary
    guard let source = CGImageSourceCreateWithData(Data(bytes) as CFData, options),
          let type = CGImageSourceGetType(source) as String?, ["public.png", "public.jpeg"].contains(type),
          CGImageSourceGetCount(source) == 1,
          let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, options) as? [CFString: Any],
          let storedWidth = properties[kCGImagePropertyPixelWidth] as? Int,
          let storedHeight = properties[kCGImagePropertyPixelHeight] as? Int,
          (1...4320).contains(storedWidth), (1...4320).contains(storedHeight),
          storedWidth * storedHeight <= 12_000_000 else {
        return nil
    }

    let bitmapOptions = [
        kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true,
        kCGImageSourceThumbnailMaxPixelSize: max(storedWidth, storedHeight),
        kCGImageSourceShouldCacheImmediately: true,
    ] as CFDictionary
    guard let screenshot = CGImageSourceCreateThumbnailAtIndex(source, 0, bitmapOptions),
          CGImageSourceGetStatusAtIndex(source, 0) == .statusComplete else {
        return nil
    }
    let width = screenshot.width
    let height = screenshot.height
    let stroke = max(2, CGFloat(min(width, height)) / 170)
    guard let path = makeOverlay(selection, width: width, height: height, stroke: stroke),
          let canvas = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8,
                                 bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                 bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else {
        return nil
    }
    let bounds = CGRect(x: 0, y: 0, width: width, height: height)
    canvas.setFillColor(red: 0, green: 0, blue: 0, alpha: 1)
    canvas.fill(bounds)
    canvas.draw(screenshot, in: bounds)
    canvas.setLineCap(.round)
    canvas.setLineJoin(.round)
    canvas.setStrokeColor(red: 0.04, green: 0.04, blue: 0.04, alpha: 1)
    canvas.setLineWidth(stroke * 2)
    canvas.addPath(path)
    canvas.strokePath()
    canvas.setStrokeColor(red: 1, green: 0.80, blue: 0, alpha: 1)
    canvas.setLineWidth(stroke)
    canvas.addPath(path)
    canvas.strokePath()

    let output = NSMutableData()
    guard let image = canvas.makeImage(),
          let encoder = CGImageDestinationCreateWithData(output as CFMutableData, "public.png" as CFString, 1, nil) else {
        return nil
    }
    CGImageDestinationAddImage(encoder, image, nil)
    guard CGImageDestinationFinalize(encoder), output.length <= maxOutput else {
        return nil
    }
    return output as Data
}

guard let input = try? readInput(), let output = render(input) else {
    exit(1)
}
FileHandle.standardOutput.write(output)
