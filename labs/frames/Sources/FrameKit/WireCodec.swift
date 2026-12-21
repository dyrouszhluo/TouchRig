import Foundation

/// Internal wire serialization for Frame v1.
/// Transport owns serialization details; consumers only see FrameV1.
enum WireCodec {
    static let magic: UInt32 = 0x46524D31 // "FRM1"
    static let version: UInt16 = 1
    static let headerSize = 56

    static func encodeHeader(_ d: FrameDescriptor) -> Data {
        var buf = Data(capacity: headerSize)
        appendLE(&buf, magic)
        appendLE(&buf, version)
        let flags: UInt16 = (d.mirrored ? 1 : 0) | (UInt16(d.orientation.rawValue) << 1)
        appendLE(&buf, flags)
        appendLE(&buf, d.streamId)
        appendLE(&buf, d.generation)
        appendLE(&buf, d.seq)
        appendLE(&buf, d.ptsNs)
        appendLE(&buf, d.width)
        appendLE(&buf, d.height)
        appendLE(&buf, d.bytesPerRow)
        appendLE(&buf, d.pixelFormat.rawValue)
        appendLE(&buf, d.payloadLength)
        appendLE(&buf, UInt32(0)) // reserved
        return buf
    }

    static func decodeHeader(_ data: Data) throws -> FrameDescriptor {
        guard data.count == headerSize else {
            throw FrameError.invalidHeaderMagic
        }
        return try data.withUnsafeBytes { raw in
            var offset = 0
            let readMagic: UInt32 = readLE(raw, &offset)
            guard readMagic == magic else {
                throw FrameError.invalidHeaderMagic
            }
            let ver: UInt16 = readLE(raw, &offset)
            guard ver == version else {
                throw FrameError.unsupportedVersion(ver)
            }
            let flags: UInt16 = readLE(raw, &offset)
            let mirrored = (flags & 1) != 0
            let orientRaw = UInt8((flags >> 1) & 0x7F)
            let orientation = FrameOrientation(rawValue: orientRaw) ?? .up
            let streamId: UInt32 = readLE(raw, &offset)
            let generation: UInt32 = readLE(raw, &offset)
            let seq: UInt64 = readLE(raw, &offset)
            let ptsNs: UInt64 = readLE(raw, &offset)
            let width: UInt32 = readLE(raw, &offset)
            let height: UInt32 = readLE(raw, &offset)
            let bytesPerRow: UInt32 = readLE(raw, &offset)
            let pixelFormatRaw: UInt32 = readLE(raw, &offset)
            guard let pixelFormat = FramePixelFormat(rawValue: pixelFormatRaw) else {
                throw FrameError.invalidHeaderMagic
            }
            let payloadLength: UInt32 = readLE(raw, &offset)
            let _: UInt32 = readLE(raw, &offset) // reserved

            return FrameDescriptor(
                streamId: streamId,
                generation: generation,
                seq: seq,
                ptsNs: ptsNs,
                width: width,
                height: height,
                bytesPerRow: bytesPerRow,
                pixelFormat: pixelFormat,
                orientation: orientation,
                mirrored: mirrored,
                payloadLength: payloadLength
            )
        }
    }

    private static func appendLE<T: FixedWidthInteger>(_ data: inout Data, _ value: T) {
        var le = value.littleEndian
        withUnsafeBytes(of: &le) { data.append(contentsOf: $0) }
    }

    private static func readLE<T: FixedWidthInteger>(_ raw: UnsafeRawBufferPointer, _ offset: inout Int) -> T {
        let size = MemoryLayout<T>.size
        var value: T = 0
        withUnsafeMutableBytes(of: &value) { dst in
            dst.copyBytes(from: UnsafeRawBufferPointer(rebasing: raw[offset..<(offset + size)]))
        }
        offset += size
        return T(littleEndian: value)
    }
}
