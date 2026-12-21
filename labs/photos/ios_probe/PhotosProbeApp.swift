import AVFoundation
import CoreGraphics
import Foundation
import Photos
import PhotosUI
import UIKit

private let blockSize = 32
private let markerNibbles = 8

private func nibbleToRGB(_ nibble: Int) -> (Int, Int, Int) {
    var r = (nibble & 0b1000) != 0 ? 220 : 35
    var g = (nibble & 0b0100) != 0 ? 220 : 35
    var b = (nibble & 0b0010) != 0 ? 220 : 35
    if (nibble & 0b0001) != 0 {
        r = r == 220 ? 160 : 100
        g = g == 220 ? 160 : 100
        b = b == 220 ? 160 : 100
    }
    return (r, g, b)
}

private let palette: [(Int, Int, Int)] = (0..<16).map { nibbleToRGB($0) }

private func rgbToNibble(_ r: Int, _ g: Int, _ b: Int) -> Int {
    var bestIdx = 0
    var bestDist = Int.max
    for (idx, color) in palette.enumerated() {
        let dr = r - color.0
        let dg = g - color.1
        let db = b - color.2
        let dist = dr * dr + dg * dg + db * db
        if dist < bestDist {
            bestDist = dist
            bestIdx = idx
        }
    }
    return bestIdx
}

func decodeMarker(from cgImage: CGImage) -> String? {
    let width = cgImage.width
    let height = cgImage.height
    guard width >= blockSize * markerNibbles, height >= blockSize else { return nil }

    let bytesPerPixel = 4
    let bytesPerRow = width * bytesPerPixel
    var raw = [UInt8](repeating: 0, count: height * bytesPerRow)
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    let bitmapInfo = CGImageAlphaInfo.premultipliedLast.rawValue | CGBitmapInfo.byteOrder32Big.rawValue

    guard let ctx = CGContext(
        data: &raw,
        width: width,
        height: height,
        bitsPerComponent: 8,
        bytesPerRow: bytesPerRow,
        space: colorSpace,
        bitmapInfo: bitmapInfo
    ) else {
        return nil
    }
    ctx.draw(cgImage, in: CGRect(x: 0, y: 0, width: width, height: height))

    let sampleY = blockSize / 2
    var chars = ""
    for idx in 0..<markerNibbles {
        let sampleX = idx * blockSize + blockSize / 2
        let offset = sampleY * bytesPerRow + sampleX * bytesPerPixel
        let r = Int(raw[offset])
        let g = Int(raw[offset + 1])
        let b = Int(raw[offset + 2])
        chars += String(format: "%X", rgbToNibble(r, g, b))
    }
    return chars
}

func authStatusString(_ status: PHAuthorizationStatus) -> String {
    switch status {
    case .notDetermined: return "notDetermined"
    case .restricted: return "restricted"
    case .denied: return "denied"
    case .authorized: return "authorized"
    case .limited: return "limited"
    @unknown default: return "unknown"
    }
}

final class ProbeViewController: UIViewController, PHPickerViewControllerDelegate {
    private var selectedMarkers: [String] = []
    private var cancelledCount = 0
    private var resultWritten = false
    private var pickerPresented = false
    private var probeCompleted = false

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground
    }

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        guard !probeCompleted else { return }
        probeCompleted = true
        runProbe()
    }

    private func runProbe() {
        let authStatus = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        let authString = authStatusString(authStatus)

        var directPhotoMarkers: [String] = []
        var directVideoMarkers: [String] = []
        var directAssetCount = 0

        if authStatus == .authorized || authStatus == .limited {
            let fetchOptions = PHFetchOptions()
            let assets = PHAsset.fetchAssets(with: fetchOptions)
            directAssetCount = assets.count
            let manager = PHImageManager.default()

            assets.enumerateObjects { asset, _, _ in
                if asset.mediaType == .image {
                    let opts = PHImageRequestOptions()
                    opts.isSynchronous = true
                    opts.deliveryMode = .highQualityFormat
                    manager.requestImage(
                        for: asset,
                        targetSize: CGSize(width: 320, height: 240),
                        contentMode: .aspectFit,
                        options: opts
                    ) { image, _ in
                        if let cg = image?.cgImage, let marker = decodeMarker(from: cg) {
                            directPhotoMarkers.append(marker)
                        }
                    }
                } else if asset.mediaType == .video {
                    let sem = DispatchSemaphore(value: 0)
                    let opts = PHVideoRequestOptions()
                    opts.deliveryMode = .highQualityFormat
                    manager.requestAVAsset(forVideo: asset, options: opts) { avAsset, _, _ in
                        defer { sem.signal() }
                        guard let avAsset = avAsset else { return }
                        let gen = AVAssetImageGenerator(asset: avAsset)
                        gen.appliesPreferredTrackTransform = true
                        if let cg = try? gen.copyCGImage(at: .zero, actualTime: nil),
                           let marker = decodeMarker(from: cg) {
                            directVideoMarkers.append(marker)
                        }
                    }
                    _ = sem.wait(timeout: .now() + 10)
                }
            }
        }

        // Present real PHPickerViewController (works without direct PhotoKit permission)
        var config = PHPickerConfiguration()
        config.selectionLimit = 1
        config.filter = .any(of: [.images, .videos])
        let picker = PHPickerViewController(configuration: config)
        picker.delegate = self

        present(picker, animated: false) { [weak self] in
            guard let self = self else { return }
            self.pickerPresented = (self.presentedViewController === picker)
            // Exercise cancel delegate contract: empty results must not write selection result
            self.picker(picker, didFinishPicking: [])

            let report: [String: Any] = [
                "directLibraryAuth": authString,
                "directAssetCount": directAssetCount,
                "directPhotoMarkers": directPhotoMarkers,
                "directVideoMarkers": directVideoMarkers,
                "pickerPresented": self.pickerPresented,
                "pickerCancelCount": self.cancelledCount,
                "pickerResultWrittenOnCancel": self.resultWritten,
                "pickerSelectedMarkers": self.selectedMarkers,
            ]
            self.writeReport(report)
        }
    }

    func picker(_ picker: PHPickerViewController, didFinishPicking results: [PHPickerResult]) {
        picker.dismiss(animated: false)
        if results.isEmpty {
            cancelledCount += 1
            // Cancel must not write any selection result
            return
        }
        resultWritten = true
    }

    private func writeReport(_ report: [String: Any]) {
        guard let docs = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask).first else {
            return
        }
        let url = docs.appendingPathComponent("probe_report.json")
        if let data = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: url, options: .atomic)
        }
    }
}

@main
final class AppDelegate: UIResponder, UIApplicationDelegate {
    func application(_ application: UIApplication, configurationForConnecting session: UISceneSession, options: UIScene.ConnectionOptions) -> UISceneConfiguration {
        let config = UISceneConfiguration(name: nil, sessionRole: session.role)
        config.delegateClass = PhotoScene.self
        return config
    }
}

final class PhotoScene: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?
    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options: UIScene.ConnectionOptions) {
        guard let scene = scene as? UIWindowScene else { return }
        let win = UIWindow(windowScene: scene)
        #if PICKER_UI
        win.rootViewController = PickerProbe()
        #else
        win.rootViewController = ProbeViewController()
        #endif
        win.makeKeyAndVisible()
        self.window = win
    }
}
