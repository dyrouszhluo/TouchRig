import AVFoundation
import Foundation

public enum CaptureStartResult: Int32 {
    case started = 0
    case compiledOut = 1
    case runtimeNoDevice = 2
}

#if targetEnvironment(simulator) && !APPLOOP_SIMULATOR_BRIDGE
public func captureStatusOnSimulator() -> CaptureStartResult {
    return .compiledOut
}
#else
@_cdecl("apploop_target_start_capture")
public func startCameraCapture() -> Int32 {
    #if APPLOOP_SIMULATOR_BRIDGE
    return apploop_probe_capture_restored()
    #else
    guard AVCaptureDevice.default(for: .video) != nil else {
        return CaptureStartResult.runtimeNoDevice.rawValue
    }
    return CaptureStartResult.started.rawValue
    #endif
}
#endif
