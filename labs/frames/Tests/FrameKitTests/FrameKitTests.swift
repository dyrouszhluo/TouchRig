import Foundation
import XCTest
@testable import FrameKit

private final class RecordingConsumer: FrameConsumer, @unchecked Sendable {
    private let lock = NSLock()
    private let delaySeconds: TimeInterval
    private var frames: [FrameV1] = []

    init(delaySeconds: TimeInterval = 0) {
        self.delaySeconds = delaySeconds
    }

    func receive(frame: FrameV1) {
        if delaySeconds > 0 {
            Thread.sleep(forTimeInterval: delaySeconds)
        }
        lock.lock()
        frames.append(frame)
        lock.unlock()
    }

    func snapshot() -> [FrameV1] {
        lock.lock()
        defer { lock.unlock() }
        return frames
    }
}

final class FrameKitTests: XCTestCase {
    private func tempSocketPath(_ name: String) -> String {
        "/tmp/p03-\(name)-\(getpid())-\(UUID().uuidString.prefix(8)).sock"
    }

    func testColorBarVideoToFastConsumer() throws {
        let videoURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("p03-colorbar-\(UUID().uuidString.prefix(8)).mov")
        defer { try? FileManager.default.removeItem(at: videoURL) }

        try ColorBarVideo.writeColorBarVideo(to: videoURL, frameCount: 12, fps: 30)
        let sourceFrames = try ColorBarVideo.decodeVideoToFrames(url: videoURL, streamId: 1, generation: 1, startSeq: 1)
        XCTAssertEqual(sourceFrames.count, 12)

        let sock = tempSocketPath("fast")
        let server = UnixSocketFrameServer(socketPath: sock, mode: .reliable)
        try server.start()
        defer { server.stop() }

        let client = UnixSocketFrameClient(socketPath: sock)
        let consumer = RecordingConsumer(delaySeconds: 0)
        let done = expectation(description: "consumer finished")

        DispatchQueue.global().async {
            do {
                try client.connect()
                try client.pump(to: consumer, maxFrames: sourceFrames.count)
                client.disconnect()
            } catch {
                XCTFail("Client error: \(error)")
            }
            done.fulfill()
        }

        XCTAssertTrue(server.waitForClient(timeoutSeconds: 5.0))
        for frame in sourceFrames {
            try server.publish(frame: frame)
        }
        wait(for: [done], timeout: 10.0)

        let received = consumer.snapshot()
        XCTAssertEqual(received.count, sourceFrames.count)

        var prevPts: UInt64 = 0
        for (sent, got) in zip(sourceFrames, received) {
            XCTAssertEqual(got.descriptor.seq, sent.descriptor.seq)
            XCTAssertEqual(got.descriptor.ptsNs, sent.descriptor.ptsNs)
            XCTAssertGreaterThanOrEqual(got.descriptor.ptsNs, prevPts)
            prevPts = got.descriptor.ptsNs
            XCTAssertEqual(got.descriptor.width, 640)
            XCTAssertEqual(got.descriptor.height, 480)
            XCTAssertEqual(got.descriptor.bytesPerRow, 2560)
            XCTAssertEqual(got.descriptor.pixelFormat, .bgra)
            XCTAssertEqual(got.descriptor.orientation, .up)
            XCTAssertFalse(got.descriptor.mirrored)
            XCTAssertEqual(got.sha256Hex, sent.sha256Hex)
        }

        let sStats = server.snapshotStats()
        let cStats = client.snapshotStats()
        XCTAssertEqual(sStats.sentFrames, UInt64(sourceFrames.count))
        XCTAssertEqual(sStats.droppedFrames, 0)
        XCTAssertEqual(cStats.receivedFrames, UInt64(sourceFrames.count))
        XCTAssertGreaterThan(sStats.peakResidentBytes, 0)
    }

    func testSlowConsumerDropsOldFramesAndRecordsMemory() throws {
        let sock = tempSocketPath("slow")
        let server = UnixSocketFrameServer(socketPath: sock, mode: .realtimeDropOld)
        try server.start()
        defer { server.stop() }

        let client = UnixSocketFrameClient(socketPath: sock)
        let slowConsumer = RecordingConsumer(delaySeconds: 0.05)
        let done = expectation(description: "slow consumer finished")

        DispatchQueue.global().async {
            do {
                try client.connect()
                try client.pump(to: slowConsumer)
            } catch {
                // Expected when server stops
            }
            done.fulfill()
        }

        XCTAssertTrue(server.waitForClient(timeoutSeconds: 5.0))

        var burst: [FrameV1] = []
        var sentDigests: [UInt64: String] = [:]
        for i in 1...20 {
            let data = ColorBarVideo.makeColorBarBGRA(frameIndex: i)
            let desc = FrameDescriptor(
                streamId: 1,
                generation: 1,
                seq: UInt64(i),
                ptsNs: MonotonicClock.nowNanoseconds(),
                width: 640,
                height: 480,
                bytesPerRow: 2560,
                pixelFormat: .bgra,
                orientation: .up,
                mirrored: false,
                payloadLength: UInt32(data.count)
            )
            let frame = try FrameV1(descriptor: desc, data: data)
            sentDigests[frame.descriptor.seq] = frame.sha256Hex
            burst.append(frame)
        }
        for frame in burst {
            try server.publish(frame: frame)
        }

        // Allow last frame to flush, then close server to end pump.
        Thread.sleep(forTimeInterval: 0.5)
        server.stop()
        wait(for: [done], timeout: 5.0)

        let received = slowConsumer.snapshot()
        let sStats = server.snapshotStats()
        let cStats = client.snapshotStats()

        XCTAssertGreaterThan(received.count, 0)
        XCTAssertLessThan(received.count, 20)
        XCTAssertGreaterThan(sStats.droppedFrames, 0)
        XCTAssertGreaterThan(sStats.peakResidentBytes, 0)
        XCTAssertGreaterThan(cStats.peakResidentBytes, 0)

        var prevSeq: UInt64 = 0
        var prevPts: UInt64 = 0
        for f in received {
            XCTAssertGreaterThan(f.descriptor.seq, prevSeq)
            XCTAssertGreaterThanOrEqual(f.descriptor.ptsNs, prevPts)
            XCTAssertEqual(f.sha256Hex, sentDigests[f.descriptor.seq])
            prevSeq = f.descriptor.seq
            prevPts = f.descriptor.ptsNs
        }
    }

    func testDisconnectReconnectDoesNotReadOldFrames() throws {
        let sock = tempSocketPath("reconnect")
        let server = UnixSocketFrameServer(socketPath: sock, mode: .reliable, bumpGenerationOnReconnect: true)
        try server.start()
        defer { server.stop() }

        // Session 1: receive gen=1 frame, then disconnect.
        let client1 = UnixSocketFrameClient(socketPath: sock)
        try client1.connect()
        XCTAssertTrue(server.waitForClient(timeoutSeconds: 5.0))
        let gen1 = server.currentGeneration()
        XCTAssertEqual(gen1, 1)

        let f1Data = ColorBarVideo.makeColorBarBGRA(frameIndex: 1)
        let f1 = try FrameV1(
            descriptor: FrameDescriptor(
                streamId: 1,
                generation: gen1,
                seq: 1,
                ptsNs: MonotonicClock.nowNanoseconds(),
                payloadLength: UInt32(f1Data.count)
            ),
            data: f1Data
        )
        let consumer1 = RecordingConsumer()
        let done1 = expectation(description: "client1 received")
        DispatchQueue.global().async {
            do {
                try client1.pump(to: consumer1, maxFrames: 1)
                client1.disconnect()
            } catch {
                XCTFail("client1 error: \(error)")
            }
            done1.fulfill()
        }
        DispatchQueue.global().async {
            do {
                try server.publish(frame: f1)
            } catch { XCTFail(String(describing: error)); server.stop() }
        }
        wait(for: [done1], timeout: 5.0)
        let got1 = try XCTUnwrap(consumer1.snapshot().first)
        XCTAssertEqual(got1.descriptor.generation, 1)
        XCTAssertEqual(got1.descriptor.seq, 1)

        // Session 2: reconnect -> server bumps generation to 2.
        // Client requires generation >= 2; even if a stale gen=1 frame were injected, it must be rejected.
        let client2 = UnixSocketFrameClient(socketPath: sock, minAcceptedGeneration: 2)
        try client2.connect()
        // Wait briefly for server acceptLoop to swap clientFD and bump generation.
        let deadline = Date().addingTimeInterval(2.0)
        while server.currentGeneration() < 2 && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.01)
        }
        XCTAssertEqual(server.currentGeneration(), 2)

        let staleFrame = try FrameV1(
            descriptor: FrameDescriptor(
                streamId: 1,
                generation: 1,
                seq: 99,
                ptsNs: MonotonicClock.nowNanoseconds(),
                payloadLength: UInt32(f1Data.count)
            ),
            data: f1Data
        )
        let f2Data = ColorBarVideo.makeColorBarBGRA(frameIndex: 2)
        let freshFrame = try FrameV1(
            descriptor: FrameDescriptor(
                streamId: 1,
                generation: server.currentGeneration(),
                seq: 2,
                ptsNs: MonotonicClock.nowNanoseconds(),
                payloadLength: UInt32(f2Data.count)
            ),
            data: f2Data
        )

        let consumer2 = RecordingConsumer()
        let done2 = expectation(description: "client2 received fresh frame")
        DispatchQueue.global().async {
            do {
                try client2.pump(to: consumer2, maxFrames: 1)
                client2.disconnect()
            } catch {
                XCTFail("client2 error: \(error)")
            }
            done2.fulfill()
        }

        DispatchQueue.global().async {
            do {
                try server.publish(frame: staleFrame)
                try server.publish(frame: freshFrame)
            } catch { XCTFail(String(describing: error)); server.stop() }
        }
        wait(for: [done2], timeout: 5.0)

        let got2 = try XCTUnwrap(consumer2.snapshot().first)
        XCTAssertEqual(got2.descriptor.generation, 2)
        XCTAssertEqual(got2.descriptor.seq, 2)
        XCTAssertEqual(got2.sha256Hex, freshFrame.sha256Hex)
        XCTAssertEqual(client2.snapshotStats().rejectedStaleFrames, 1)
    }

    func testArbitraryBGRAFileTransportRoundtrip() throws {
        let tmpDir = FileManager.default.temporaryDirectory
        let inURL = tmpDir.appendingPathComponent("p03-in-\(UUID().uuidString.prefix(8)).bgra")
        let outURL = tmpDir.appendingPathComponent("p03-out-\(UUID().uuidString.prefix(8)).bgra")
        defer {
            try? FileManager.default.removeItem(at: inURL)
            try? FileManager.default.removeItem(at: outURL)
        }

        let payload = ColorBarVideo.makeColorBarBGRA(frameIndex: 7)
        XCTAssertEqual(payload.count, 640 * 480 * 4)
        try payload.write(to: inURL)

        let sock = tempSocketPath("file")
        let server = UnixSocketFrameServer(socketPath: sock, mode: .reliable)
        try server.start()
        defer { server.stop() }

        let client = UnixSocketFrameClient(socketPath: sock)
        let consumer = RecordingConsumer()
        let done = expectation(description: "file frame received")
        DispatchQueue.global().async {
            do {
                try client.connect()
                try client.pump(to: consumer, maxFrames: 1)
                client.disconnect()
            } catch {
                XCTFail("Client error: \(error)")
            }
            done.fulfill()
        }

        XCTAssertTrue(server.waitForClient(timeoutSeconds: 5.0))
        let inData = try Data(contentsOf: inURL)
        let frame = try FrameV1(
            descriptor: FrameDescriptor(
                streamId: 1,
                generation: 1,
                seq: 1,
                ptsNs: MonotonicClock.nowNanoseconds(),
                payloadLength: UInt32(inData.count)
            ),
            data: inData
        )
        try server.publish(frame: frame)
        wait(for: [done], timeout: 5.0)

        let got = try XCTUnwrap(consumer.snapshot().first)
        try got.data.write(to: outURL)
        let outData = try Data(contentsOf: outURL)
        XCTAssertEqual(outData, inData)
    }
}
