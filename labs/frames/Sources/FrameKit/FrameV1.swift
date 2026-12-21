import CryptoKit
import Foundation

public enum FramePixelFormat: UInt32, Sendable, Codable, Equatable {
    /// 32-bit BGRA, top-left origin, no mirror. FourCC 'BGRA' (0x42475241).
    case bgra = 0x42475241
}

public enum FrameOrientation: UInt8, Sendable, Codable, Equatable {
    case up = 0
}

public struct FrameDescriptor: Sendable, Codable, Equatable {
    public let streamId: UInt32
    public let generation: UInt32
    public let seq: UInt64
    public let ptsNs: UInt64
    public let width: UInt32
    public let height: UInt32
    public let bytesPerRow: UInt32
    public let pixelFormat: FramePixelFormat
    public let orientation: FrameOrientation
    public let mirrored: Bool
    public let payloadLength: UInt32

    public init(
        streamId: UInt32 = 1,
        generation: UInt32 = 1,
        seq: UInt64,
        ptsNs: UInt64,
        width: UInt32 = 640,
        height: UInt32 = 480,
        bytesPerRow: UInt32 = 2560,
        pixelFormat: FramePixelFormat = .bgra,
        orientation: FrameOrientation = .up,
        mirrored: Bool = false,
        payloadLength: UInt32
    ) {
        self.streamId = streamId
        self.generation = generation
        self.seq = seq
        self.ptsNs = ptsNs
        self.width = width
        self.height = height
        self.bytesPerRow = bytesPerRow
        self.pixelFormat = pixelFormat
        self.orientation = orientation
        self.mirrored = mirrored
        self.payloadLength = payloadLength
    }
}

/// Frame v1 value type. Consumers read frames by descriptor + immutable pixel buffer
/// without depending on transport serialization (socket / mmap).
public struct FrameV1: Sendable, Equatable {
    public let descriptor: FrameDescriptor
    public let data: Data

    public init(descriptor: FrameDescriptor, data: Data) throws {
        guard Int(descriptor.payloadLength) == data.count else {
            throw FrameError.payloadLengthMismatch(expected: Int(descriptor.payloadLength), actual: data.count)
        }
        guard Int(descriptor.bytesPerRow) * Int(descriptor.height) == data.count else {
            throw FrameError.invalidGeometry(
                width: descriptor.width,
                height: descriptor.height,
                bytesPerRow: descriptor.bytesPerRow,
                dataCount: data.count
            )
        }
        self.descriptor = descriptor
        self.data = data
    }

    public var sha256Hex: String {
        let digest = SHA256.hash(data: data)
        return digest.map { String(format: "%02x", $0) }.joined()
    }
}

public protocol FrameConsumer: Sendable {
    func receive(frame: FrameV1)
}

public enum FrameError: Error, LocalizedError, Equatable {
    case payloadLengthMismatch(expected: Int, actual: Int)
    case invalidGeometry(width: UInt32, height: UInt32, bytesPerRow: UInt32, dataCount: Int)
    case invalidHeaderMagic
    case unsupportedVersion(UInt16)
    case socketError(String)
    case eof
    case videoError(String)

    public var errorDescription: String? {
        switch self {
        case .payloadLengthMismatch(let expected, let actual):
            return "Payload length mismatch: expected \(expected), actual \(actual)"
        case .invalidGeometry(let w, let h, let stride, let count):
            return "Invalid frame geometry: \(w)x\(h) stride=\(stride) dataCount=\(count)"
        case .invalidHeaderMagic:
            return "Invalid Frame v1 wire magic"
        case .unsupportedVersion(let v):
            return "Unsupported Frame wire version: \(v)"
        case .socketError(let msg):
            return "Socket error: \(msg)"
        case .eof:
            return "Unexpected EOF on frame transport"
        case .videoError(let msg):
            return "Video error: \(msg)"
        }
    }
}
