import AVFoundation
import CoreMedia
import UIKit

@main
final class CaptureApp: UIResponder, UIApplicationDelegate {}

@objc(CaptureRecorderProbe)
final class CaptureRecorderProbe: UIResponder, UIWindowSceneDelegate, AVCaptureAudioDataOutputSampleBufferDelegate {
    var window: UIWindow?
    private let documents = URL.documentsDirectory
    private let session = AVCaptureSession()
    private let audio = AVCaptureAudioDataOutput()
    private let recorder = CaptureRecorder()
    private var audioConnection: AVCaptureConnection?
    private var timer: Timer?
    private var callbackCount = 0
    private var tapFrames = 0
    private var interruptedFrames = 0
    private var firstSegmentFrames: Int64 = 0

    func scene(_ scene: UIScene, willConnectTo sessionInfo: UISceneSession, options: UIScene.ConnectionOptions) {
        guard let scene = scene as? UIWindowScene else { return }
        let window = UIWindow(windowScene: scene)
        window.rootViewController = UIViewController()
        window.makeKeyAndVisible()
        self.window = window

        let environment = ProcessInfo.processInfo.environment
        guard environment["APPLOOP_CAPTURE_RECORDING"] == "1",
              environment["APPLOOP_AUDIO"] == "1",
              environment["APPLOOP_TARGET_BUNDLE"] == Bundle.main.bundleIdentifier,
              let microphone = AVCaptureDevice.default(for: .audio),
              microphone.uniqueID == "dev.apploop.audio.replay" else {
            fail("The app requires an explicitly enabled AppLoop virtual microphone")
            return
        }
        do {
            let input = try AVCaptureDeviceInput(device: microphone)
            guard session.canAddInput(input) else {
                fail("Could not add virtual microphone input")
                return
            }
            session.addInput(input)
            audio.setSampleBufferDelegate(self, queue: .main)
            guard session.canAddOutput(audio) else {
                fail("Could not add audio output")
                return
            }
            session.addOutput(audio)
            guard let connection = audio.connection(with: .audio) else {
                fail("Could not find the audio output connection")
                return
            }
            audioConnection = connection
            recorder.onRecordedBuffer = { [weak self] buffer, _ in
                self?.tapFrames += Int(buffer.frameLength)
            }
            try recorder.record(to: documents.appendingPathComponent("recording.wav"))
            session.startRunning()
            timer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
                MainActor.assumeIsolated { self?.tick() }
            }
            publish()
        } catch {
            fail(String(describing: error))
        }
    }

    private func tick() {
        let commandURL = documents.appendingPathComponent("recorder-command.txt")
        let command = try? String(contentsOf: commandURL, encoding: .utf8)
        do {
            switch (command, recorder.state) {
            case ("interrupt", .recording):
                try recorder.interrupt()
                firstSegmentFrames = recorder.recordedFrames
            case ("resume", .interrupted):
                try recorder.resume()
            case ("stop", .recording):
                session.stopRunning()
                recorder.stop()
                timer?.invalidate()
            default:
                break
            }
            publish()
        } catch {
            fail(String(describing: error))
        }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sample: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        dispatchPrecondition(condition: .onQueue(.main))
        guard output === audio, connection === audioConnection, connection.output === audio else {
            fail("Unexpected audio callback output or connection")
            return
        }
        callbackCount += 1
        if recorder.state == .interrupted {
            interruptedFrames += CMSampleBufferGetNumSamples(sample)
        }
        do {
            try recorder.append(sample)
        } catch {
            fail(String(describing: error))
        }
    }

    private func publish() {
        report([
            "state": recorder.state.rawValue,
            "running": session.isRunning,
            "callbacks": callbackCount,
            "recordedFrames": recorder.recordedFrames,
            "tapFrames": tapFrames,
            "interruptedFrames": interruptedFrames,
            "firstSegmentFrames": firstSegmentFrames,
        ])
    }

    private func fail(_ reason: String) {
        timer?.invalidate()
        session.stopRunning()
        recorder.stop()
        report(["error": reason])
    }

    private func report(_ values: [String: Any]) {
        let url = documents.appendingPathComponent("recorder-probe.json")
        do {
            try JSONSerialization.data(withJSONObject: values).write(to: url, options: .atomic)
        } catch {
            NSLog("Could not write recorder probe report: %@", String(describing: error))
        }
    }
}
