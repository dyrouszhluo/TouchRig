import AVFoundation
import CoreImage
import UIKit

struct CaptureSnapshot {
    var videoFrames = 0
    var audioPackets = 0
    var width = 0
    var height = 0
    var sampleRate = 0
    var image: UIImage?
    var lastVideoFrame: TimeInterval = 0
    var lastAudioPacket: TimeInterval = 0
    var level: CGFloat = 0
}

final class MediaCapture: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate, AVCaptureAudioDataOutputSampleBufferDelegate {
    private let configurationQueue = DispatchQueue(label: "dev.apploop.inputlab.configure")
    private let sampleQueue = DispatchQueue(label: "dev.apploop.inputlab.samples", qos: .userInitiated)
    private let lock = NSLock()
    private var sessions: [AVCaptureSession] = []
    private var samples = CaptureSnapshot()
    private lazy var imageContext = CIContext(options: [.cacheIntermediates: false])

    func start() {
        #if targetEnvironment(simulator)
        let environment = ProcessInfo.processInfo.environment
        guard environment["APPLOOP_TARGET_BUNDLE"] == "dev.apploop.inputlab",
              environment["APPLOOP_TARGET_BUNDLE"] == Bundle.main.bundleIdentifier else { return }
        configurationQueue.async {
            if environment["APPLOOP_CAMERA"] == "1" {
                self.startSession(for: .video, replayDeviceID: "dev.apploop.camera.replay")
            }
            if environment["APPLOOP_AUDIO"] == "1" {
                self.startSession(for: .audio, replayDeviceID: "dev.apploop.audio.replay")
            }
        }
        #endif
    }

    private func startSession(for type: AVMediaType, replayDeviceID: String) {
        guard let device = AVCaptureDevice.default(for: type),
              device.uniqueID == replayDeviceID,
              let input = try? AVCaptureDeviceInput(device: device) else { return }

        let output: AVCaptureOutput
        if type == .video {
            let video = AVCaptureVideoDataOutput()
            video.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
            video.alwaysDiscardsLateVideoFrames = true
            video.setSampleBufferDelegate(self, queue: sampleQueue)
            output = video
        } else {
            let audio = AVCaptureAudioDataOutput()
            audio.setSampleBufferDelegate(self, queue: sampleQueue)
            output = audio
        }

        let session = AVCaptureSession()
        session.beginConfiguration()
        guard session.canAddInput(input) else {
            session.commitConfiguration()
            return
        }
        session.addInput(input)
        guard session.canAddOutput(output) else {
            session.commitConfiguration()
            return
        }
        session.addOutput(output)
        session.commitConfiguration()
        sessions.append(session)
        session.startRunning()
    }

    func snapshot(at now: TimeInterval) -> CaptureSnapshot {
        lock.lock()
        defer { lock.unlock() }
        if now - samples.lastVideoFrame > 0.35 { samples.image = nil }
        if now - samples.lastAudioPacket > 0.25 { samples.level = 0 }
        return samples
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        let now = ProcessInfo.processInfo.systemUptime
        if output is AVCaptureVideoDataOutput {
            receiveVideo(sampleBuffer, at: now)
        } else if output is AVCaptureAudioDataOutput {
            receiveAudio(sampleBuffer, at: now)
        }
    }

    private func receiveVideo(_ sampleBuffer: CMSampleBuffer, at now: TimeInterval) {
        guard let pixels = CMSampleBufferGetImageBuffer(sampleBuffer),
              CVPixelBufferGetPixelFormatType(pixels) == kCVPixelFormatType_32BGRA else { return }
        let frame = CIImage(cvPixelBuffer: pixels)
        let image = imageContext.createCGImage(frame, from: frame.extent).map { UIImage(cgImage: $0) }

        lock.lock()
        samples.videoFrames += 1
        samples.width = CVPixelBufferGetWidth(pixels)
        samples.height = CVPixelBufferGetHeight(pixels)
        samples.lastVideoFrame = now
        samples.image = image
        lock.unlock()
    }

    private func receiveAudio(_ sampleBuffer: CMSampleBuffer, at now: TimeInterval) {
        guard let format = CMSampleBufferGetFormatDescription(sampleBuffer),
              let spec = CMAudioFormatDescriptionGetStreamBasicDescription(format)?.pointee,
              spec.mFormatID == kAudioFormatLinearPCM,
              spec.mFormatFlags & kAudioFormatFlagIsSignedInteger != 0,
              spec.mFormatFlags & kAudioFormatFlagIsBigEndian == 0,
              spec.mBitsPerChannel == 16,
              let block = CMSampleBufferGetDataBuffer(sampleBuffer) else { return }
        let length = CMBlockBufferGetDataLength(block)
        guard length >= 2, length.isMultiple(of: 2) else { return }
        var pcm = [Int16](repeating: 0, count: length / 2)
        let status = pcm.withUnsafeMutableBytes { bytes in
            CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: length, destination: bytes.baseAddress!)
        }
        guard status == noErr else { return }

        let sumSquares = pcm.reduce(0.0) { sum, value in
            let amplitude = Double(value) / 32768
            return sum + amplitude * amplitude
        }
        let rms = sqrt(sumSquares / Double(pcm.count))
        lock.lock()
        samples.audioPackets += 1
        samples.sampleRate = Int(spec.mSampleRate.rounded())
        samples.lastAudioPacket = now
        samples.level = min(1, CGFloat(rms * 2.5))
        lock.unlock()
    }
}
