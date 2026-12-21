import CoreImage
import Foundation

let ctx = CIContext()
let bounds = CGRect(x: 0, y: 0, width: 640, height: 480)
let white = CIImage(color: .white).cropped(to: bounds)
let file = FileHandle.standardOutput
for value in CommandLine.arguments.dropFirst() {
    var image = white
    if value != "-" {
        let qr = CIFilter(name: "CIQRCodeGenerator", parameters: ["inputMessage": Data(value.utf8)])!.outputImage!
        let scale = floor(380 / qr.extent.width)
        let size = qr.extent.width * scale
        let t = CGAffineTransform(translationX: (640-size)/2, y: (480-size)/2).scaledBy(x: scale, y: scale)
        image = qr.transformed(by: t).composited(over: white)
    }
    var data = Data(count: 640*480*4)
    data.withUnsafeMutableBytes {
        ctx.render(image, toBitmap: $0.baseAddress!, rowBytes: 640*4, bounds: bounds,
                   format: .BGRA8, colorSpace: CGColorSpaceCreateDeviceRGB())
    }
    file.write(data)
}
