import Darwin
import Foundation

public enum DeliveryMode: Sendable {
    /// Blocks until the connected client receives the frame (for reproducible playback / file transport).
    case reliable
    /// Keeps only the latest unconsumed frame; overwrites and counts dropped frames when consumer is slow.
    case realtimeDropOld
}

public struct TransportStats: Sendable, Codable, Equatable {
    public var sentFrames: UInt64 = 0
    public var droppedFrames: UInt64 = 0
    public var disconnects: UInt64 = 0
    public var currentGeneration: UInt32 = 1
    public var peakResidentBytes: UInt64 = 0
}

public struct ConsumerStats: Sendable, Codable, Equatable {
    public var receivedFrames: UInt64 = 0
    public var rejectedStaleFrames: UInt64 = 0
    public var lastGeneration: UInt32 = 0
    public var peakResidentBytes: UInt64 = 0
}

private enum SocketIO {
    static func writeAll(fd: Int32, data: Data) throws {
        try data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            var written = 0
            while written < data.count {
                let n = Darwin.send(fd, base.advanced(by: written), data.count - written, 0)
                if n < 0 {
                    if errno == EINTR { continue }
                    throw FrameError.socketError("send failed: \(String(cString: strerror(errno)))")
                }
                if n == 0 {
                    throw FrameError.eof
                }
                written += n
            }
        }
    }

    static func readExact(fd: Int32, count: Int) throws -> Data {
        var buffer = Data(count: count)
        try buffer.withUnsafeMutableBytes { raw in
            guard let base = raw.baseAddress else { return }
            var total = 0
            while total < count {
                let n = Darwin.recv(fd, base.advanced(by: total), count - total, 0)
                if n < 0 {
                    if errno == EINTR { continue }
                    throw FrameError.socketError("recv failed: \(String(cString: strerror(errno)))")
                }
                if n == 0 {
                    throw FrameError.eof
                }
                total += n
            }
        }
        return buffer
    }

    static func disableSigPipe(fd: Int32) {
        var one: Int32 = 1
        _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
    }

    static func makeUnixAddr(path: String) throws -> sockaddr_un {
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8CString)
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard bytes.count <= maxLen else {
            throw FrameError.socketError("Unix socket path too long (\(bytes.count) > \(maxLen))")
        }
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: maxLen) { dst in
                for i in 0..<bytes.count {
                    dst[i] = bytes[i]
                }
            }
        }
        return addr
    }
}

/// Host-side Unix domain socket frame server (producer/broker).
/// Supports reliable delivery and realtime drop-old-frame delivery, plus generation bump on reconnect.
public final class UnixSocketFrameServer: @unchecked Sendable {
    public let socketPath: String
    public let mode: DeliveryMode
    public let bumpGenerationOnReconnect: Bool

    private let lock = NSLock()
    private let stateCond = NSCondition()
    private var listenFD: Int32 = -1
    private var clientFD: Int32 = -1
    private var running = false
    private var pendingFrame: FrameV1?
    private var stats = TransportStats()
    private var acceptThread: Thread?
    private var writerThread: Thread?
    private var hasAcceptedOnce = false

    public init(socketPath: String, mode: DeliveryMode = .reliable, bumpGenerationOnReconnect: Bool = true) {
        self.socketPath = socketPath
        self.mode = mode
        self.bumpGenerationOnReconnect = bumpGenerationOnReconnect
    }

    deinit {
        stop()
    }

    public func start() throws {
        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else {
            throw FrameError.socketError("socket() failed: \(String(cString: strerror(errno)))")
        }
        SocketIO.disableSigPipe(fd: fd)

        var addr = try SocketIO.makeUnixAddr(path: socketPath)
        let bindResult = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                Darwin.bind(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bindResult == 0 else {
            Darwin.close(fd)
            throw FrameError.socketError("bind(\(socketPath)) failed: \(String(cString: strerror(errno)))")
        }
        guard Darwin.listen(fd, 4) == 0 else {
            Darwin.close(fd)
            throw FrameError.socketError("listen() failed: \(String(cString: strerror(errno)))")
        }

        stateCond.lock()
        self.listenFD = fd
        self.running = true
        self.stats.peakResidentBytes = max(self.stats.peakResidentBytes, MemoryMetrics.residentBytes())
        stateCond.unlock()

        let acc = Thread { [weak self] in self?.acceptLoop() }
        acc.name = "FrameServer.accept"
        acc.start()
        self.acceptThread = acc

        if mode == .realtimeDropOld {
            let wr = Thread { [weak self] in self?.writerLoop() }
            wr.name = "FrameServer.writer"
            wr.start()
            self.writerThread = wr
        }
    }

    public func stop() {
        stateCond.lock()
        running = false
        let lfd = listenFD
        let cfd = clientFD
        listenFD = -1
        clientFD = -1
        pendingFrame = nil
        stateCond.broadcast()
        stateCond.unlock()

        if cfd >= 0 {
            Darwin.shutdown(cfd, SHUT_RDWR)
            Darwin.close(cfd)
        }
        if lfd >= 0 {
            Darwin.shutdown(lfd, SHUT_RDWR)
            Darwin.close(lfd)
        }
        if lfd >= 0 { unlink(socketPath) }
    }

    public func waitForClient(timeoutSeconds: TimeInterval = 5.0) -> Bool {
        let deadline = Date().addingTimeInterval(timeoutSeconds)
        stateCond.lock()
        defer { stateCond.unlock() }
        while running && clientFD < 0 {
            if !stateCond.wait(until: deadline) {
                return clientFD >= 0
            }
        }
        return clientFD >= 0
    }

    /// Increment generation and discard any queued stale frame.
    @discardableResult
    public func advanceGeneration() -> UInt32 {
        stateCond.lock()
        defer { stateCond.unlock() }
        stats.currentGeneration &+= 1
        if pendingFrame != nil {
            pendingFrame = nil
            stats.droppedFrames += 1
        }
        return stats.currentGeneration
    }

    public func currentGeneration() -> UInt32 {
        stateCond.lock()
        defer { stateCond.unlock() }
        return stats.currentGeneration
    }

    public func snapshotStats() -> TransportStats {
        stateCond.lock()
        defer { stateCond.unlock() }
        var copy = stats
        copy.peakResidentBytes = max(copy.peakResidentBytes, MemoryMetrics.residentBytes())
        return copy
    }

    /// Publish a frame. In `.reliable` mode, writes synchronously to the connected client.
    /// In `.realtimeDropOld` mode, replaces any unconsumed pending frame and counts it as dropped.
    public func publish(frame: FrameV1) throws {
        let mem = MemoryMetrics.residentBytes()
        switch mode {
        case .reliable:
            stateCond.lock()
            let fd = clientFD
            stats.peakResidentBytes = max(stats.peakResidentBytes, mem)
            stateCond.unlock()
            guard fd >= 0 else {
                stateCond.lock()
                stats.droppedFrames += 1
                stateCond.unlock()
                throw FrameError.socketError("No client connected")
            }
            try sendFrame(fd: fd, frame: frame)
            stateCond.lock()
            stats.sentFrames += 1
            stateCond.unlock()

        case .realtimeDropOld:
            stateCond.lock()
            stats.peakResidentBytes = max(stats.peakResidentBytes, mem)
            if clientFD < 0 {
                stats.droppedFrames += 1
                stateCond.unlock()
                return
            }
            if pendingFrame != nil {
                stats.droppedFrames += 1
            }
            pendingFrame = frame
            stateCond.signal()
            stateCond.unlock()
        }
    }

    private func sendFrame(fd: Int32, frame: FrameV1) throws {
        let header = WireCodec.encodeHeader(frame.descriptor)
        do {
            try SocketIO.writeAll(fd: fd, data: header)
            try SocketIO.writeAll(fd: fd, data: frame.data)
        } catch {
            handleClientDisconnect(fd: fd)
            throw error
        }
    }

    private func handleClientDisconnect(fd: Int32) {
        stateCond.lock()
        if clientFD == fd {
            clientFD = -1
            pendingFrame = nil
            stats.disconnects += 1
            stateCond.broadcast()
        }
        stateCond.unlock()
        Darwin.close(fd)
    }

    private func acceptLoop() {
        while true {
            stateCond.lock()
            let lfd = listenFD
            let isRunning = running
            stateCond.unlock()
            guard isRunning, lfd >= 0 else { break }

            let cfd = Darwin.accept(lfd, nil, nil)
            if cfd < 0 {
                if errno == EINTR { continue }
                break
            }
            SocketIO.disableSigPipe(fd: cfd)

            var oldFD: Int32 = -1
            stateCond.lock()
            if clientFD >= 0 {
                oldFD = clientFD
                stats.disconnects += 1
            }
            if hasAcceptedOnce && bumpGenerationOnReconnect {
                stats.currentGeneration &+= 1
                pendingFrame = nil
            }
            hasAcceptedOnce = true
            clientFD = cfd
            stateCond.broadcast()
            stateCond.unlock()

            if oldFD >= 0 {
                Darwin.close(oldFD)
            }
        }
    }

    private func writerLoop() {
        while true {
            stateCond.lock()
            while running && (pendingFrame == nil || clientFD < 0) {
                stateCond.wait()
            }
            guard running else {
                stateCond.unlock()
                break
            }
            let frame = pendingFrame
            pendingFrame = nil
            let fd = clientFD
            stateCond.unlock()

            guard let frame, fd >= 0 else { continue }
            do {
                try sendFrame(fd: fd, frame: frame)
                stateCond.lock()
                stats.sentFrames += 1
                stats.peakResidentBytes = max(stats.peakResidentBytes, MemoryMetrics.residentBytes())
                stateCond.unlock()
            } catch {
                // Client disconnected; writer loop continues waiting for reconnect.
            }
        }
    }
}

/// Consumer-side Unix domain socket client.
/// Delivers FrameV1 values to a FrameConsumer and rejects stale generations.
public final class UnixSocketFrameClient: @unchecked Sendable {
    public let socketPath: String
    private let lock = NSLock()
    private var fd: Int32 = -1
    private var stats = ConsumerStats()
    private var minAcceptedGeneration: UInt32 = 0

    public init(socketPath: String, minAcceptedGeneration: UInt32 = 0) {
        self.socketPath = socketPath
        self.minAcceptedGeneration = minAcceptedGeneration
    }

    deinit {
        disconnect()
    }

    public func connect() throws {
        let sock = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard sock >= 0 else {
            throw FrameError.socketError("socket() failed: \(String(cString: strerror(errno)))")
        }
        SocketIO.disableSigPipe(fd: sock)
        var addr = try SocketIO.makeUnixAddr(path: socketPath)
        let rc = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                Darwin.connect(sock, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard rc == 0 else {
            Darwin.close(sock)
            throw FrameError.socketError("connect(\(socketPath)) failed: \(String(cString: strerror(errno)))")
        }
        lock.lock()
        self.fd = sock
        self.stats.peakResidentBytes = max(self.stats.peakResidentBytes, MemoryMetrics.residentBytes())
        lock.unlock()
    }

    public func disconnect() {
        lock.lock()
        let current = fd
        fd = -1
        lock.unlock()
        if current >= 0 {
            Darwin.shutdown(current, SHUT_RDWR)
            Darwin.close(current)
        }
    }

    /// Reads the next valid frame (rejecting stale generations).
    public func readNextFrame() throws -> FrameV1 {
        while true {
            lock.lock()
            let currentFD = fd
            lock.unlock()
            guard currentFD >= 0 else {
                throw FrameError.socketError("Client not connected")
            }
            let headerData = try SocketIO.readExact(fd: currentFD, count: WireCodec.headerSize)
            let descriptor = try WireCodec.decodeHeader(headerData)
            let payload = try SocketIO.readExact(fd: currentFD, count: Int(descriptor.payloadLength))
            let frame = try FrameV1(descriptor: descriptor, data: payload)

            lock.lock()
            stats.peakResidentBytes = max(stats.peakResidentBytes, MemoryMetrics.residentBytes())
            let minGen = max(minAcceptedGeneration, stats.lastGeneration)
            if descriptor.generation < minGen {
                stats.rejectedStaleFrames += 1
                lock.unlock()
                continue
            }
            stats.lastGeneration = descriptor.generation
            stats.receivedFrames += 1
            lock.unlock()
            return frame
        }
    }

    /// Reads frames until EOF or error and delivers each to `consumer`.
    public func pump(to consumer: FrameConsumer, maxFrames: Int? = nil) throws {
        var count = 0
        while true {
            if let maxFrames, count >= maxFrames { break }
            do {
                let frame = try readNextFrame()
                consumer.receive(frame: frame)
                count += 1
            } catch FrameError.eof {
                break
            }
        }
    }

    public func snapshotStats() -> ConsumerStats {
        lock.lock()
        defer { lock.unlock() }
        var copy = stats
        copy.peakResidentBytes = max(copy.peakResidentBytes, MemoryMetrics.residentBytes())
        return copy
    }
}
