#if DEBUG
import CryptoKit
import Foundation
import Network

@MainActor
final class RuntimeBridge {
    private let request: URL
    private let response: URL
    private weak var runtime: RuntimeKit?
    private var completed = Set<String>()
    private var pendingResponse: (id: String, data: Data)?
    private var timer: Timer?

    init(directory: URL, runtime: RuntimeKit) throws {
        self.runtime = runtime
        request = directory.appendingPathComponent("request.json")
        response = directory.appendingPathComponent("response.json")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        if let data = try? Data(contentsOf: response), let receipt = Self.decode(data),
           let id = Self.requestID(receipt["id"]) {
            completed.insert(id)
        }
        try Self.encode(["version": 1]).write(
            to: directory.appendingPathComponent("ready.json"), options: .atomic
        )
    }

    func start() {
        let timer = Timer(timeInterval: 0.1, repeats: true) { [weak self] timer in
            guard let self else {
                timer.invalidate()
                return
            }
            MainActor.assumeIsolated { self.poll() }
        }
        timer.tolerance = 0.02
        self.timer = timer
        RunLoop.main.add(timer, forMode: .common)
        poll()
    }

    func stop() {
        timer?.invalidate()
        timer = nil
    }

    func poll() {
        flushResponse()
        guard let runtime, let object = Self.readObject(request), let id = Self.requestID(object["id"]),
              pendingResponse == nil, !completed.contains(id) else { return }

        var result: [String: Any]
        if Set(object.keys) == ["id", "action", "params"], let action = object["action"] as? String,
           let params = object["params"] as? [String: Any] {
            result = runtime.handle(action: action, params: params)
        } else {
            result = ["ok": false, "error": ["code": "INVALID_REQUEST", "message": "Use an action and a params object."]]
        }
        result["id"] = id
        // Only JSON values produced by RuntimeKit reach the encoder.
        if let data = try? Self.encode(result) {
            pendingResponse = (id, data)
            flushResponse()
        }
    }

    private func flushResponse() {
        guard let pendingResponse else { return }
        do {
            try pendingResponse.data.write(to: response, options: .atomic)
            completed.insert(pendingResponse.id)
            self.pendingResponse = nil
        } catch {
            // Retry writing the reply without re-running the app action.
        }
    }

    private static func requestID(_ raw: Any?) -> String? {
        RuntimeWire.lowerHex(raw, length: 32)
    }

    private static func readObject(_ url: URL) -> [String: Any]? {
        guard let file = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? file.close() }
        guard let data = try? file.read(upToCount: RuntimeWire.requestLimit + 1),
              data.count <= RuntimeWire.requestLimit else { return nil }
        return decode(data)
    }

    private static func decode(_ data: Data) -> [String: Any]? {
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }

    private static func encode(_ object: [String: Any]) throws -> Data {
        try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    }
}

enum RuntimeWire {
    static let lineLimit = 262_144
    static let requestLimit = 16_384
    private static let digits = Array("0123456789abcdef".utf8)

    static func lowerHex(_ value: Any?, length: Int) -> String? {
        guard let text = value as? String, text.utf8.count == length,
              text.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else {
            return nil
        }
        return text
    }

    static func hex(_ bytes: some Sequence<UInt8>) -> String {
        String(decoding: bytes.flatMap { [digits[Int($0 >> 4)], digits[Int($0 & 0xf)]] }, as: UTF8.self)
    }

    static func unhex(_ text: String) -> Data {
        var bytes = text.utf8.makeIterator()
        var result = Data()
        func digit(_ byte: UInt8) -> UInt8 { byte < 97 ? byte - 48 : byte - 87 }
        while let high = bytes.next(), let low = bytes.next() {
            result.append(digit(high) << 4 | digit(low))
        }
        return result
    }

    static func randomID() -> String {
        var generator = SystemRandomNumberGenerator()
        return hex((0..<16).map { _ in UInt8.random(in: .min ... .max, using: &generator) })
    }

    static func object(_ bytes: Data) -> [String: Any]? {
        guard !bytes.contains(0), !bytes.contains(13), String(data: bytes, encoding: .utf8) != nil else {
            return nil
        }
        return (try? JSONSerialization.jsonObject(with: bytes)) as? [String: Any]
    }

    static func frame(_ object: [String: Any]) -> Data? {
        guard var bytes = try? JSONSerialization.data(withJSONObject: object), bytes.count <= lineLimit else {
            return nil
        }
        bytes.append(10)
        return bytes
    }

    static func errorReply(_ id: String, code: String) -> Data? {
        frame(["type": "reply", "id": id, "ok": false, "error": ["code": code]])
    }
}

// Main-actor producers hand already encoded snapshots to the transport. A short lock
// protects the bounded buffer and wake flag. No socket calls are made under the lock.
private final class StateOutbox: @unchecked Sendable {
    private let lock = NSLock()
    private var stopped = false
    private var generation: UUID?
    private var publishing = false
    private var frames: [Data] = []
    private var wakePending = false

    var isStopped: Bool { lock.withLock { stopped } }

    func prepare(_ generation: UUID) {
        lock.withLock {
            guard !stopped else { return }
            self.generation = generation
        }
    }

    func activate(_ generation: UUID) -> Bool {
        lock.withLock {
            guard self.generation == generation else { return false }
            publishing = true
            return true
        }
    }

    func publishingGeneration() -> UUID? {
        lock.withLock { publishing ? generation : nil }
    }

    func permits(_ generation: UUID) -> Bool {
        lock.withLock { self.generation == generation }
    }

    func append(_ frame: Data, generation: UUID) -> Bool {
        lock.withLock {
            guard publishing, self.generation == generation else { return false }
            if frames.count == 16 { frames.removeFirst() }
            frames.append(frame)
            guard !wakePending else { return false }
            wakePending = true
            return true
        }
    }

    func wakeHandled() {
        lock.withLock { wakePending = false }
    }

    func pop() -> Data? {
        lock.withLock { frames.isEmpty ? nil : frames.removeFirst() }
    }

    func clear() {
        lock.withLock { discardFrames() }
    }

    func stop() {
        lock.withLock {
            stopped = true
            discardFrames()
        }
    }

    private func discardFrames() {
        generation = nil
        publishing = false
        frames.removeAll()
    }
}

final class RuntimeStream: @unchecked Sendable {
    enum ConfigurationError: Error { case invalid }

    struct Configuration {
        fileprivate let port: NWEndpoint.Port
        fileprivate let key: SymmetricKey

        init?(port: String?, key: String?) throws {
            if port == nil && key == nil { return nil }
            guard let port, !port.isEmpty, port.utf8.allSatisfy({ (48...57).contains($0) }),
                  let rawPort = UInt16(port), rawPort != 0, let endpoint = NWEndpoint.Port(rawValue: rawPort),
                  let key = RuntimeWire.lowerHex(key, length: 64) else {
                throw ConfigurationError.invalid
            }
            self.port = endpoint
            self.key = SymmetricKey(data: Data(key.utf8))
        }
    }

    private enum Phase {
        case connecting
        case challenge
        case initial(Data)
        case live
    }

    private let queue = DispatchQueue(label: "dev.apploop.runtime-stream", qos: .utility)
    private let configuration: Configuration
    private let appID: String
    private let processInstance: String
    private let pid = ProcessInfo.processInfo.processIdentifier
    private let outbox = StateOutbox()
    @MainActor private weak var runtime: RuntimeKit?

    // The network queue owns all transport state, including timers and connection generations.
    private var connection: NWConnection?
    private var generation = UUID()
    private var phase = Phase.connecting
    private var clientNonce = ""
    private var incoming = Data()
    private var timer: DispatchSourceTimer?
    private var stopped = false
    private var retryDelay = 0.1
    private var handshakeDeadline = DispatchTime.distantFuture
    private var sendDeadline = DispatchTime.distantFuture
    private var sending = false
    private var initialPending = false
    private var mainRequestPending = false
    private var requestOutstanding = false
    private var reply: Data?
    private var heartbeat: Data?
    private var tick: UInt64
    private var pingPending = false

    @MainActor
    init(configuration: Configuration, appID: String, processInstance: String, tick: UInt64, runtime: RuntimeKit) {
        self.configuration = configuration
        self.appID = appID
        self.processInstance = processInstance
        self.tick = tick
        self.runtime = runtime
    }

    deinit {
        timer?.cancel()
        connection?.cancel()
    }

    func start() {
        queue.async { [weak self] in
            guard let self, !stopped else { return }
            let timer = DispatchSource.makeTimerSource(queue: queue)
            timer.schedule(deadline: .now() + 1, repeating: 1, leeway: .milliseconds(100))
            timer.setEventHandler { [weak self] in self?.advanceClock() }
            self.timer = timer
            timer.resume()
            connect()
        }
    }

    func stop() {
        outbox.stop()
        queue.async { [self] in
            stopped = true
            timer?.cancel()
            timer = nil
            disconnect()
        }
    }

    func publishingGeneration() -> UUID? { outbox.publishingGeneration() }

    func publish(_ frame: Data, generation: UUID) {
        guard outbox.append(frame, generation: generation) else { return }
        queue.async { [weak self] in
            self?.outbox.wakeHandled()
            self?.pump()
        }
    }

    private func connect() {
        guard !outbox.isStopped else { return }
        phase = .connecting
        generation = UUID()
        clientNonce = RuntimeWire.randomID()
        handshakeDeadline = .now() + 15
        let connection = NWConnection(host: "127.0.0.1", port: configuration.port, using: .tcp)
        self.connection = connection
        connection.stateUpdateHandler = { [weak self, weak connection] state in
            guard let self, let connection, self.connection === connection else { return }
            switch state {
            case .ready:
                sendHello()
            case .waiting, .failed, .cancelled:
                disconnect()
            default:
                break
            }
        }
        connection.start(queue: queue)
    }

    private func disconnect() {
        guard let connection else { return }
        self.connection = nil
        connection.stateUpdateHandler = nil
        connection.cancel()
        outbox.clear()
        phase = .connecting
        clientNonce = ""
        incoming.removeAll()
        reply = nil
        heartbeat = nil
        sending = false
        requestOutstanding = false
        guard !stopped else { return }
        let delay = retryDelay
        retryDelay = min(retryDelay * 2, 2)
        queue.asyncAfter(deadline: .now() + delay) { [weak self] in self?.connect() }
    }

    private func sendHello() {
        guard case .connecting = phase,
              let frame = RuntimeWire.frame([
                "type": "hello", "version": 1, "platform": "ios", "appId": appID, "pid": pid,
                "processInstance": processInstance, "nonce": clientNonce
              ]) else { disconnect(); return }
        phase = .challenge
        send(frame) { [weak self] in self?.receive() }
    }

    private func receive() {
        guard let connection else { return }
        connection.receive(minimumIncompleteLength: 1, maximumLength: 8192) { [weak self, weak connection]
            data, _, finished, error in
            guard let self, let connection, self.connection === connection else { return }
            guard !finished, error == nil else { disconnect(); return }
            if let data { incoming.append(data) }
            processInput()
        }
    }

    private func processInput() {
        while connection != nil {
            let limit: Int
            switch phase {
            case .challenge:
                limit = RuntimeWire.lineLimit
            case .live:
                limit = RuntimeWire.requestLimit
            case .connecting, .initial:
                return
            }
            guard let end = incoming.firstIndex(of: 10) else {
                if incoming.count > limit {
                    disconnect()
                } else {
                    receive()
                }
                return
            }
            guard incoming.distance(from: incoming.startIndex, to: end) <= limit else {
                disconnect()
                return
            }
            let line = Data(incoming[..<end])
            incoming.removeSubrange(...end)
            switch phase {
            case .challenge:
                authenticate(line)
            case .live:
                handleRequest(line)
            case .connecting, .initial:
                return
            }
        }
    }

    private func authenticate(_ line: Data) {
        guard let challenge = RuntimeWire.object(line),
              Set(challenge.keys) == ["type", "nonce", "proof"], challenge["type"] as? String == "challenge",
              let nonce = RuntimeWire.lowerHex(challenge["nonce"], length: 32),
              let proof = RuntimeWire.lowerHex(challenge["proof"], length: 64) else {
            disconnect()
            return
        }
        let transcript = "\(clientNonce):\(nonce):\(processInstance):\(pid):ios:\(appID)"
        let key = configuration.key
        guard HMAC<SHA256>.isValidAuthenticationCode(RuntimeWire.unhex(proof),
                  authenticating: Data(("host:" + transcript).utf8), using: key) else {
            disconnect()
            return
        }
        let appProof = HMAC<SHA256>.authenticationCode(for: Data(("app:" + transcript).utf8), using: key)
        guard let auth = RuntimeWire.frame(["type": "auth", "proof": RuntimeWire.hex(appProof)]) else {
            disconnect()
            return
        }
        // Only begin receiving commands after sending auth and the first complete snapshot.
        guard incoming.isEmpty else { disconnect(); return }
        phase = .initial(auth)
        outbox.prepare(generation)
        prepareInitialState()
    }

    private func prepareInitialState() {
        guard !initialPending, connection != nil, case .initial = phase else { return }
        initialPending = true
        let generation = self.generation
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            var frame: Data?
            if outbox.permits(generation) {
                frame = runtime?.stateFrame()
                if frame != nil, !outbox.activate(generation) { frame = nil }
            }
            let initial = frame
            queue.async { [weak self] in self?.sendInitialState(initial, generation: generation) }
        }
    }

    private func sendInitialState(_ state: Data?, generation: UUID) {
        initialPending = false
        guard generation == self.generation else {
            prepareInitialState()
            return
        }
        guard connection != nil, case .initial(var auth) = phase else { return }
        guard let state else { disconnect(); return }
        auth.append(state)
        send(auth) { [weak self] in
            guard let self else { return }
            retryDelay = 0.1
            phase = .live
            processInput()
            pump()
        }
    }

    private func handleRequest(_ line: Data) {
        guard !requestOutstanding, !mainRequestPending else { disconnect(); return }
        requestOutstanding = true
        mainRequestPending = true
        let generation = self.generation
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            let reply = outbox.permits(generation) ? runtime?.handleAuthenticatedStreamRequest(line) : nil
            queue.async { [weak self] in
                guard let self else { return }
                mainRequestPending = false
                guard connection != nil, generation == self.generation else { return }
                guard let reply else { disconnect(); return }
                self.reply = reply
                pump()
            }
        }
    }

    private func advanceClock() {
        guard connection != nil else { return }
        let now = DispatchTime.now()
        if sending && now >= sendDeadline {
            disconnect()
            return
        }
        guard case .live = phase else {
            if now >= handshakeDeadline { disconnect() }
            return
        }
        heartbeat = RuntimeWire.frame(["type": "heartbeat", "tick": tick])
        pump()
        guard !pingPending else { return }
        pingPending = true
        let generation = self.generation
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            let tick = outbox.permits(generation) ? runtime?.ping() : nil
            queue.async { [weak self] in
                guard let self else { return }
                pingPending = false
                if let tick { self.tick = tick }
            }
        }
    }

    private func pump() {
        guard connection != nil, case .live = phase, !sending else { return }
        let frame: Data?
        if let reply {
            self.reply = nil
            requestOutstanding = false
            frame = reply
        } else if let heartbeat {
            self.heartbeat = nil
            frame = heartbeat
        } else {
            frame = outbox.pop()
        }
        if let frame { send(frame) { [weak self] in self?.pump() } }
    }

    private func send(_ frame: Data, done: @escaping @Sendable () -> Void) {
        guard let connection else { return }
        sending = true
        sendDeadline = .now() + 5
        connection.send(content: frame, completion: .contentProcessed { [weak self, weak connection] error in
            guard let self, let connection, self.connection === connection else { return }
            sending = false
            if error == nil {
                done()
            } else {
                disconnect()
            }
        })
    }
}
#endif
