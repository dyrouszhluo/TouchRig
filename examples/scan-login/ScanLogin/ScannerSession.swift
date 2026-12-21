import AVFoundation
import CoreVideo
import Foundation
import Vision

enum ScannerError: LocalizedError {
    case permissionDenied
    case cameraUnavailable

    var errorDescription: String? {
        switch self {
        case .permissionDenied:
            return "Camera access is required to scan."
        case .cameraUnavailable:
            return "Camera input is unavailable."
        }
    }
}

final class ScannerSession: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    private let session = AVCaptureSession()
    private let output = AVCaptureVideoDataOutput()
    private let sessionQueue = DispatchQueue(label: "dev.apploop.scanlogin.session")
    private let sampleQueue = DispatchQueue(label: "dev.apploop.scanlogin.sample")

    private var isConfigured = false
    private var isDelivering = false
    private var onDecode: ((String) -> Void)?

    func start(
        onDecode: @escaping (String) -> Void,
        onFailure: @escaping (ScannerError) -> Void
    ) {
        #if !targetEnvironment(simulator)
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            startSession(onDecode: onDecode, onFailure: onFailure)
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .video) { [weak self] granted in
                if granted {
                    self?.startSession(onDecode: onDecode, onFailure: onFailure)
                } else {
                    DispatchQueue.main.async { onFailure(.permissionDenied) }
                }
            }
        default:
            DispatchQueue.main.async { onFailure(.permissionDenied) }
        }
        #else
        startSession(onDecode: onDecode, onFailure: onFailure)
        #endif
    }

    private func startSession(
        onDecode: @escaping (String) -> Void,
        onFailure: @escaping (ScannerError) -> Void
    ) {
        sessionQueue.async { [weak self] in
            guard let self else { return }
            guard self.configureIfNeeded() else {
                DispatchQueue.main.async { onFailure(.cameraUnavailable) }
                return
            }
            self.onDecode = onDecode
            self.isDelivering = true
            if !self.session.isRunning {
                self.session.startRunning()
            }
        }
    }

    func stop() {
        sessionQueue.async { [weak self] in
            guard let self else { return }
            self.isDelivering = false
            self.onDecode = nil
            if self.session.isRunning {
                self.session.stopRunning()
            }
        }
    }

    private func configureIfNeeded() -> Bool {
        if isConfigured { return true }

        guard let device = AVCaptureDevice.default(for: .video),
              let input = try? AVCaptureDeviceInput(device: device) else {
            return false
        }

        session.beginConfiguration()
        guard session.canAddInput(input) else {
            session.commitConfiguration()
            return false
        }
        session.addInput(input)

        output.videoSettings = [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA
        ]
        output.alwaysDiscardsLateVideoFrames = true
        output.setSampleBufferDelegate(self, queue: sampleQueue)
        guard session.canAddOutput(output) else {
            session.removeInput(input)
            session.commitConfiguration()
            return false
        }
        session.addOutput(output)
        session.commitConfiguration()

        isConfigured = true
        return true
    }

    func captureOutput(
        _ output: AVCaptureOutput,
        didOutput sampleBuffer: CMSampleBuffer,
        from connection: AVCaptureConnection
    ) {
        guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else {
            return
        }

        let request = VNDetectBarcodesRequest()
        request.revision = VNDetectBarcodesRequestRevision1
        request.usesCPUOnly = true
        request.symbologies = [.qr]

        let handler = VNImageRequestHandler(
            cvPixelBuffer: pixelBuffer,
            orientation: .up,
            options: [:]
        )

        do {
            try handler.perform([request])
        } catch {
            return
        }

        guard let payload = request.results?
            .compactMap({ $0.payloadStringValue })
            .first(where: { !$0.isEmpty }) else {
            return
        }

        sessionQueue.async { [weak self] in
            guard let self, self.isDelivering else { return }
            self.isDelivering = false
            let callback = self.onDecode
            self.onDecode = nil
            if self.session.isRunning {
                self.session.stopRunning()
            }
            DispatchQueue.main.async {
                callback?(payload)
            }
        }
    }
}
