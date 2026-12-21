import AVFoundation
import Foundation

public enum CaptureStartResult: Int32 {
    case started = 0
    case runtimeNoDevice = 2
}

@_cdecl("apploop_target_start_capture")
public func startCameraCapture() -> Int32 {
    guard AVCaptureDevice.default(for: .video) != nil else {
        return CaptureStartResult.runtimeNoDevice.rawValue
    }
    return CaptureStartResult.started.rawValue
}
