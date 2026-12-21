import AVFoundation
import CoreMedia
import Foundation

let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
defer { try? FileManager.default.removeItem(at: directory) }

let file = directory.appendingPathComponent("test.wav")
let recorder = CaptureRecorder()
let first: [Int16] = [-16_000, -4_000, 0, 4_000, 16_000]
let discarded: [Int16] = [-24_000, 24_000]
let second: [Int16] = [500, 600, 700, 800]
var tapped: [Int16] = []
recorder.onRecordedBuffer = { pcm, pts in
    precondition(pcm.format.sampleRate == 16_000 && pcm.format.channelCount == 1 && pts.isValid)
    tapped += UnsafeBufferPointer(start: pcm.int16ChannelData![0], count: Int(pcm.frameLength))
}

func sample(_ frames: [Int16]) -> CMSampleBuffer {
    let bytes = frames.map(\.littleEndian).withUnsafeBytes { Data($0) }
    return ALAudioSampleFromPCM(bytes)!
}

try recorder.append(sample(discarded))
try recorder.record(to: file)
do {
    try recorder.record(to: directory.appendingPathComponent("other.wav"))
    preconditionFailure("A recording was replaced")
} catch CaptureRecorder.RecorderError.invalidTransition {}
let invalid = sample(discarded)
precondition(CMSampleBufferInvalidate(invalid) == noErr)
do {
    try recorder.append(invalid)
    preconditionFailure("An invalid sample was accepted")
} catch CaptureRecorder.RecorderError.unsupportedSample {}
try recorder.append(sample(first))
try recorder.interrupt()
try recorder.append(sample(discarded))
precondition(recorder.state == .interrupted && recorder.recordedFrames == first.count)
try recorder.resume()
try recorder.append(sample(second))
recorder.stop()
recorder.stop()
try recorder.append(sample(discarded))
precondition(recorder.state == .stopped)
let expected = first + second
precondition(tapped == expected && recorder.recordedFrames == expected.count)
precondition(recorder.recordedDuration == Double(expected.count) / 16_000)

let recording = try AVAudioFile(forReading: file, commonFormat: .pcmFormatInt16, interleaved: true)
precondition(recording.fileFormat.sampleRate == 16_000 && recording.fileFormat.channelCount == 1)
precondition(recording.length == expected.count)
let pcm = AVAudioPCMBuffer(pcmFormat: recording.processingFormat,
                           frameCapacity: AVAudioFrameCount(expected.count))!
try recording.read(into: pcm)
precondition(Array(UnsafeBufferPointer(start: pcm.int16ChannelData![0], count: Int(pcm.frameLength))) == expected)

try recorder.record(to: directory.appendingPathComponent("new.wav"))
precondition(recorder.recordedFrames == 0 && recorder.state == .recording)
recorder.stop()
print("CaptureKit WAV round trip and interruption passed")
