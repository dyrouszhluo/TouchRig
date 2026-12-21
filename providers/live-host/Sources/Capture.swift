import AVFoundation
import CoreImage
import CoreMedia
import CoreVideo
import Foundation

private final class PermissionResult {
    private let lock = NSLock()
    private var granted: Bool?

    var value: Bool? {
        lock.withLock { granted }
    }

    func resolve(_ value: Bool) {
        lock.withLock { granted = value }
    }
}

final class DeviceCapture: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate, AVCaptureAudioDataOutputSampleBufferDelegate {
    private let session = AVCaptureSession()
    private let sessionQueue = DispatchQueue(label: "dev.apploop.live-host.session")
    private let videoQueue = DispatchQueue(label: "dev.apploop.live-host.camera")
    private let audioQueue = DispatchQueue(label: "dev.apploop.live-host.microphone")
    private let videoPeriod: Double
    private let cameraSelected: Bool
    private let microphoneSelected: Bool

    // These properties are confined to their track's delegate queue.
    private var nextVideoTime = 0.0
    private lazy var imageContext = CIContext(options: [.cacheIntermediates: false])
    private let colorSpace = CGColorSpaceCreateDeviceRGB()
    private var resizedVideo: CVPixelBuffer?
    private let pcmFormat = AVAudioFormat(
        commonFormat: .pcmFormatInt16, sampleRate: Double(sampleRate), channels: 1, interleaved: true
    )
    private var pcmConverter: AVAudioConverter?
    private var pcmTail = Data()

    private let lock = NSLock()
    private var failure: HostFailure?
    private var lastVideo: Double?
    private var lastAudio: Double?
    private var pendingVideo: Record?
    private var pendingAudio: [Record] = []
    private var streamEnd: Double?
    private var droppedAudio = 0
    private var runtimeObserver: NSObjectProtocol?

    private init(options: Options) {
        videoPeriod = 1.0 / Double(options.fps)
        cameraSelected = options.camera == .device
        microphoneSelected = options.microphone == .device
    }

    static func authorize(options: Options, stop: StopSignal, timeout: Double,
                          checkConsumer: () throws -> Void) throws -> [AVCaptureDevice]? {
        let requested = [
            (AVMediaType.video, "camera", options.camera),
            (AVMediaType.audio, "microphone", options.microphone)
        ].filter { $0.2 == .device }
        guard !requested.isEmpty else { return nil }

        var devices: [AVCaptureDevice] = []
        for (media, name, _) in requested {
            let status = AVCaptureDevice.authorizationStatus(for: media)
            guard status == .authorized || status == .notDetermined else {
                throw HostFailure(code: "permission_denied", message: "Access to the selected \(name) is unavailable.", status: 3)
            }
            guard let device = AVCaptureDevice.default(for: media) else {
                throw HostFailure(code: "device_unavailable", message: "No Mac \(name) is available.", status: 3)
            }
            devices.append(device)
        }

        for (media, name, _) in requested where AVCaptureDevice.authorizationStatus(for: media) != .authorized {
            if stop.isCancelled { return nil }
            try checkConsumer()
            let result = PermissionResult()
            AVCaptureDevice.requestAccess(for: media) { result.resolve($0) }
            let deadline = now() + timeout
            while result.value == nil {
                if stop.isCancelled { return nil }
                try checkConsumer()
                guard now() < deadline else {
                    throw HostFailure(code: "permission_timeout", message: "Timed out waiting for \(name) permission.")
                }
                serviceMainRunLoop()
            }
            guard result.value == true else {
                throw HostFailure(code: "permission_denied", message: "Access to the selected \(name) was denied.", status: 3)
            }
        }

        if stop.isCancelled { return nil }
        try checkConsumer()
        return devices
    }

    static func prepare(options: Options, stop: StopSignal, checkConsumer: () throws -> Void) throws -> DeviceCapture? {
        guard let devices = try authorize(options: options, stop: stop, timeout: 30, checkConsumer: checkConsumer)
        else { return nil }
        let capture = DeviceCapture(options: options)
        capture.sessionQueue.async {
            guard !stop.isCancelled else { return }
            do {
                try capture.configure(devices)
                guard !stop.isCancelled else { return }
                capture.session.startRunning()
                if !capture.session.isRunning {
                    capture.fail("capture_start_failed", "The capture session could not start.")
                }
            } catch let error as HostFailure {
                capture.lock.withLock { capture.failure = error }
            } catch {
                capture.fail("capture_start_failed", "The capture session could not start.")
            }
        }
        return capture
    }

    private func configure(_ devices: [AVCaptureDevice]) throws {
        session.beginConfiguration()
        defer { session.commitConfiguration() }

        for device in devices {
            guard device.isConnected, let input = try? AVCaptureDeviceInput(device: device),
                  session.canAddInput(input) else {
                throw HostFailure(code: "device_unavailable", message: "A selected device could not be opened.", status: 3)
            }
            session.addInput(input)
        }

        if cameraSelected {
            if session.canSetSessionPreset(.vga640x480) { session.sessionPreset = .vga640x480 }
            let output = AVCaptureVideoDataOutput()
            output.alwaysDiscardsLateVideoFrames = true
            output.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
            guard session.canAddOutput(output) else {
                throw HostFailure(code: "capture_configuration_failed", message: "Could not configure camera output.")
            }
            session.addOutput(output)
            output.setSampleBufferDelegate(self, queue: videoQueue)
        }

        if microphoneSelected {
            let output = AVCaptureAudioDataOutput()
            guard session.canAddOutput(output) else {
                throw HostFailure(code: "capture_configuration_failed", message: "Could not configure microphone output.")
            }
            session.addOutput(output)
            output.setSampleBufferDelegate(self, queue: audioQueue)
        }

        runtimeObserver = NotificationCenter.default.addObserver(
            forName: AVCaptureSession.runtimeErrorNotification, object: session, queue: nil
        ) { [weak self] _ in
            self?.fail("capture_runtime_error", "The capture session reported an error.")
        }
    }

    func stop() {
        let stopped = DispatchSemaphore(value: 0)
        sessionQueue.async {
            if self.session.isRunning { self.session.stopRunning() }
            if let observer = self.runtimeObserver {
                NotificationCenter.default.removeObserver(observer)
                self.runtimeObserver = nil
            }
            stopped.signal()
        }
        let deadline = now() + 3
        while stopped.wait(timeout: .now()) == .timedOut, now() < deadline {
            serviceMainRunLoop()
        }
    }

    var isReady: Bool {
        lock.withLock {
            (!cameraSelected || lastVideo != nil) && (!microphoneSelected || lastAudio != nil)
        }
    }

    func checkFailure(at time: Double? = nil) throws {
        try lock.withLock {
            if let failure { throw failure }
            if let time,
               [lastVideo, lastAudio].compactMap({ $0 }).contains(where: { time - $0 > 4 }) {
                throw HostFailure(code: "capture_stalled", message: "A selected device stopped producing media.")
            }
        }
    }

    private func fail(_ code: String, _ message: String) {
        lock.withLock {
            if failure == nil { failure = HostFailure(code: code, message: message) }
        }
    }

    func beginStream(duration: Double) -> Double {
        lock.withLock {
            let start = now()
            streamEnd = start + duration
            pendingAudio.removeAll(keepingCapacity: true)
            return start
        }
    }

    var audioQueueDrops: Int {
        lock.withLock { droppedAudio }
    }

    func takeAudio() -> Record? {
        lock.withLock { pendingAudio.isEmpty ? nil : pendingAudio.removeFirst() }
    }

    func takeRecord() -> Record? {
        lock.withLock {
            if !pendingAudio.isEmpty { return pendingAudio.removeFirst() }
            let record = pendingVideo
            pendingVideo = nil
            return record
        }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard CMSampleBufferDataIsReady(sampleBuffer) else { return }
        if output is AVCaptureVideoDataOutput {
            captureVideo(sampleBuffer)
        } else {
            captureAudio(sampleBuffer)
        }
    }

    private func captureVideo(_ buffer: CMSampleBuffer) {
        let time = now()
        guard time >= nextVideoTime, let source = CMSampleBufferGetImageBuffer(buffer) else { return }
        nextVideoTime = time + videoPeriod

        guard let image = normalizedVideo(source),
              CVPixelBufferLockBaseAddress(image, .readOnly) == kCVReturnSuccess else {
            fail("camera_frame_failed", "Could not access a camera frame.")
            return
        }
        defer { CVPixelBufferUnlockBaseAddress(image, .readOnly) }
        let inputStride = CVPixelBufferGetBytesPerRow(image)
        guard let input = CVPixelBufferGetBaseAddress(image), inputStride >= stride else {
            fail("camera_frame_failed", "Could not access a camera frame.")
            return
        }
        var data = Data(count: height * stride)
        data.withUnsafeMutableBytes { output in
            guard let base = output.baseAddress else { return }
            for y in 0..<height {
                memcpy(base.advanced(by: y * stride), input.advanced(by: y * inputStride), stride)
            }
        }

        lock.withLock {
            lastVideo = time
            pendingVideo = Record(track: .video, payload: data)
        }
    }

    private func normalizedVideo(_ source: CVPixelBuffer) -> CVPixelBuffer? {
        if CVPixelBufferGetWidth(source) == width, CVPixelBufferGetHeight(source) == height,
           CVPixelBufferGetPixelFormatType(source) == kCVPixelFormatType_32BGRA {
            return source
        }
        if resizedVideo == nil {
            let attributes = [kCVPixelBufferIOSurfacePropertiesKey as String: [:]] as CFDictionary
            guard CVPixelBufferCreate(
                kCFAllocatorDefault, width, height, kCVPixelFormatType_32BGRA, attributes, &resizedVideo
            ) == kCVReturnSuccess else { return nil }
        }
        guard let resizedVideo else { return nil }
        let input = CIImage(cvPixelBuffer: source)
        let bounds = CGRect(x: 0, y: 0, width: width, height: height)
        let scale = max(bounds.width / input.extent.width, bounds.height / input.extent.height)
        let scaled = input.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        let positioned = scaled.transformed(by: CGAffineTransform(
            translationX: bounds.midX - scaled.extent.midX, y: bounds.midY - scaled.extent.midY
        ))
        imageContext.render(positioned, to: resizedVideo, bounds: bounds, colorSpace: colorSpace)
        return resizedVideo
    }

    private func captureAudio(_ buffer: CMSampleBuffer) {
        let frameCount = CMSampleBufferGetNumSamples(buffer)
        guard frameCount > 0,
              frameCount <= 65_536,
              let description = CMSampleBufferGetFormatDescription(buffer),
              let stream = CMAudioFormatDescriptionGetStreamBasicDescription(description),
              let inputFormat = AVAudioFormat(streamDescription: stream), inputFormat.sampleRate > 0,
              let pcm = AVAudioPCMBuffer(pcmFormat: inputFormat, frameCapacity: AVAudioFrameCount(frameCount)) else {
            fail("microphone_format_failed", "Could not read the microphone sample format.")
            return
        }
        pcm.frameLength = pcm.frameCapacity
        guard CMSampleBufferCopyPCMDataIntoAudioBufferList(buffer, at: 0, frameCount: Int32(frameCount), into: pcm.mutableAudioBufferList) == noErr else {
            fail("microphone_frame_failed", "Could not copy a microphone sample buffer.")
            return
        }

        guard let targetFormat = pcmFormat else {
            fail("microphone_conversion_failed", "Could not configure microphone conversion.")
            return
        }
        if pcmConverter?.inputFormat != inputFormat {
            pcmConverter = AVAudioConverter(from: inputFormat, to: targetFormat)
        }
        let convertedFrames = ceil(Double(frameCount) * Double(sampleRate) / inputFormat.sampleRate)
        guard convertedFrames <= 65_536,
              let converter = pcmConverter,
              let converted = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: AVAudioFrameCount(convertedFrames) + 64) else {
            fail("microphone_conversion_failed", "Could not configure microphone conversion.")
            return
        }

        var suppliedInput = false
        let status = converter.convert(to: converted, error: nil) { _, state in
            guard !suppliedInput else {
                state.pointee = .noDataNow
                return nil
            }
            suppliedInput = true
            state.pointee = .haveData
            return pcm
        }
        guard status != .error, let samples = converted.int16ChannelData else {
            fail("microphone_conversion_failed", "Could not convert microphone audio.")
            return
        }

        // All supported macOS architectures store Int16 samples in little-endian order.
        let byteCount = Int(converted.frameLength) * MemoryLayout<Int16>.size
        pcmTail.append(Data(bytes: samples[0], count: byteCount))
        let chunkSize = audioFrames * MemoryLayout<Int16>.size
        // Take the buffer's timestamp and publish its complete packets under the
        // same lock as the cutoff so normal shutdown can drain a closed queue.
        lock.withLock {
            let time = now()
            while pcmTail.count >= chunkSize {
                let record = Record(track: .audio, payload: Data(pcmTail.prefix(chunkSize)))
                pcmTail.removeFirst(chunkSize)
                lastAudio = time
                guard let streamEnd, time < streamEnd else { continue }
                if pendingAudio.count == maxPendingAudio {
                    pendingAudio.removeFirst()
                    droppedAudio += 1
                }
                pendingAudio.append(record)
            }
        }
    }
}
