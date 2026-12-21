// Read the ephemeral link on stdin. Do not persist it or pass it as an argument.
import Foundation
import CoreImage

let input = FileHandle.standardInput.readDataToEndOfFile()
guard (1...256).contains(input.count), let generator = CIFilter(name: "CIQRCodeGenerator") else { exit(1) }
generator.setValue(input, forKey: "inputMessage")
generator.setValue("M", forKey: "inputCorrectionLevel")
guard let code = generator.outputImage else { exit(1) }

// Give scanners a quiet zone of at least four modules on every side.
let border = code.extent.insetBy(dx: -4, dy: -4)
let background = CIImage(color: .white).cropped(to: border)
let scale = CGAffineTransform(scaleX: 8, y: 8)
let image = code.composited(over: background).transformed(by: scale)
let context = CIContext(options: [.cacheIntermediates: false, .useSoftwareRenderer: true])
guard let data = context.pngRepresentation(of: image, format: .RGBA8, colorSpace: CGColorSpaceCreateDeviceRGB())
else { exit(1) }
try FileHandle.standardOutput.write(contentsOf: data)
