import CoreGraphics
import Foundation

@main
struct Probe {
    struct CheckFailed: Error {}

    static func check(_ condition: Bool) throws {
        if !condition { throw CheckFailed() }
    }

    static func main() async {
        let transport = PadTransport()
        defer { transport.close() }
        do {
            guard let line = readLine(), let link = PairingLink(line),
                  link.endpoint.host == "127.0.0.1" else { throw CheckFailed() }
            let deadline = ProcessInfo.processInfo.systemUptime + 60
            func send(_ command: PadCommand) async throws -> PadReply {
                try await transport.deliver(command, to: link, deadline: deadline)
            }
            func count(_ reply: PadReply) throws -> (Int, Int) {
                let r = reply.receipt
                guard r.canvasFound == true, let total = r.strokeCount,
                      let injected = r.injectedStrokeCount else { throw CheckFailed() }
                return (total, injected)
            }
            let baseline = try count(await send(PadCommand(.status)))
            let bounds = CGRect(x: 0, y: 0, width: 100, height: 100)
            func point(_ x: CGFloat, _ y: CGFloat, _ t: Double, _ phase: PadPoint.Phase) -> PadPoint {
                PadPoint(location: CGPoint(x: x, y: y), bounds: bounds, force: 0.7,
                         maximumForce: 1, altitude: 1.1, azimuth: 1.7, elapsed: t, phase: phase)
            }
            let stroke = PadCommand(.stroke, points: [
                point(25, 40, 0, .down), point(45, 50, 0.05, .move), point(65, 40, 0.1, .up)
            ])
            let first = try await send(stroke)
            let added = try count(first)
            try check(added.0 == baseline.0 + 1 && added.1 == baseline.1 + 1)
            try check(first.receipt.pointCount == 3 && first.receipt.sdkPosted == 3)
            let replay = try count(await send(stroke))
            try check(replay == added)
            let current = try count(await send(PadCommand(.status)))
            try check(current == added)
            let undone = try count(await send(PadCommand(.undo)))
            try check(undone == baseline)
            let final = try count(await send(PadCommand(.status)))
            try check(final == baseline)
            print("PASS: status, synthetic stroke, replay, undo; layer=pencilkit-document nativePencil=false")
        } catch {
            // Transport errors may include the pairing URL. Never print them.
            print("FAIL: probe did not confirm the expected receipts; inspect the disposable canvas before retrying.")
            exit(1)
        }
    }
}
