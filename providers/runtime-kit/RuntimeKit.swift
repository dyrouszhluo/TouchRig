#if DEBUG
import Foundation

public enum RuntimeValue {
    case boolean(Bool)
    case integer(Int)
    case symbol(String)
}

public enum RuntimeField {
    case boolean
    case integer
    case symbol(Set<String>)
    case redacted

    fileprivate func project(_ value: RuntimeValue) -> Any? {
        switch (self, value) {
        case (.boolean, .boolean(let value)): return value
        case (.integer, .integer(let value)): return value
        case (.symbol(let allowed), .symbol(let value)) where allowed.contains(value): return value
        default: return nil
        }
    }
}

public enum RuntimeLoginStatus: String {
    case signedOut = "signed-out"
    case signedIn = "signed-in"
    case expired
    case unknown
}

public enum RuntimeLogLevel: String {
    case info, warning, error
}

public enum RuntimeNetworkResult {
    case response(status: Int, body: Data)
    case timeout
    case denied
}

/// App code registers safe observations and test actions, then starts the bridge on the main thread.
@MainActor
public final class RuntimeKit {
    private enum Outcome: String {
        case success, http500 = "http-500", timeout
    }

    private struct Endpoint {
        let success: Data
        let failure: Data
        var outcome: Outcome?
        var hits = 0
        var misses = 0
    }

    private struct Action {
        let arguments: [String: Set<String>]
        let perform: ([String: String]) throws -> Void
    }

    private var login: (() -> (RuntimeLoginStatus, String?))?
    private var route: (() -> String?)?
    private var storage: [String: () -> Any?] = [:]
    private var logSchemas: [String: [String: RuntimeField]] = [:]
    private var logs: [[String: Any]] = []
    private var sequence = 0
    private var endpoints: [String: Endpoint] = [:]
    private var actions: [String: Action] = [:]
    private var reset: (() -> Void)?
    private var bridge: RuntimeBridge?
    private var stream: RuntimeStream?
    private var started = false
    private lazy var processInstance = RuntimeWire.randomID()
    private var streamSequence: UInt64 = 0
    private var mainTick: UInt64 = 0
    private var mutationIDs = Set<String>()

    public init() {}

    public func observeLogin(aliases: Set<String>, read: @escaping () -> (RuntimeLoginStatus, String?)) {
        checkRegistration(aliases)
        login = {
            let (status, alias) = read()
            guard status == .signedIn || status == .expired, let alias, aliases.contains(alias) else {
                return (status, nil)
            }
            return (status, alias)
        }
    }

    public func observeRoute(identifiers: Set<String>, read: @escaping () -> String?) {
        checkRegistration(identifiers)
        route = { read().flatMap { identifiers.contains($0) ? $0 : nil } }
    }

    public func observeStorage(_ key: String, as field: RuntimeField, read: @escaping () -> RuntimeValue?) {
        checkRegistration([key])
        checkSymbols(in: field)
        storage[key] = { read().flatMap { field.project($0) } }
    }

    public func registerLog(_ event: String, fields: [String: RuntimeField] = [:]) {
        checkRegistration([event] + Array(fields.keys))
        fields.values.forEach(checkSymbols(in:))
        logSchemas[event] = fields
    }

    public func log(_ event: String, level: RuntimeLogLevel = .info, fields: [String: RuntimeValue] = [:]) {
        guard let schema = logSchemas[event] else { return }
        var projected: [String: Any] = [:]
        for (name, rule) in schema {
            if let value = fields[name] {
                projected[name] = rule.project(value) ?? "[REDACTED]"
            }
        }
        sequence += 1
        logs.append(["sequence": sequence, "level": level.rawValue, "event": event, "fields": projected])
        if logs.count > 100 { logs.removeFirst() }
        publish()
    }

    public func registerEndpoint(_ name: String, successBody: Data, failureBody: Data = Data()) {
        checkRegistration([name])
        endpoints[name] = Endpoint(success: successBody, failure: failureBody)
    }

    /// Requests go through this test transport. Denied requests never contact a backend.
    public func response(for endpoint: String) -> RuntimeNetworkResult {
        guard var registered = endpoints[endpoint] else { return .denied }
        defer {
            endpoints[endpoint] = registered
            publish()
        }
        guard let outcome = registered.outcome else {
            registered.misses += 1
            return .denied
        }
        registered.hits += 1
        switch outcome {
        case .success: return .response(status: 200, body: registered.success)
        case .http500: return .response(status: 500, body: registered.failure)
        case .timeout: return .timeout
        }
    }

    public func registerAction(
        _ name: String, arguments: [String: Set<String>] = [:], perform: @escaping ([String: String]) throws -> Void
    ) {
        checkRegistration([name] + Array(arguments.keys))
        arguments.values.forEach { checkRegistration($0) }
        actions[name] = Action(arguments: arguments, perform: perform)
    }

    public func registerReset(_ perform: @escaping () -> Void) {
        checkRegistration([])
        reset = perform
    }

    /// Keep this instance alive for the app's lifetime after starting it.
    @discardableResult
    public func startIfEnabled() throws -> Bool {
        let env = ProcessInfo.processInfo.environment
        guard env["APPLOOP_RUNTIME"] == "1" else { return false }
        if bridge != nil || stream != nil { return true }
        if let configuration = try RuntimeStream.Configuration(
            port: env["APPLOOP_STREAM_PORT"], key: env["APPLOOP_STREAM_KEY"]
        ) {
            guard let appID = Bundle.main.bundleIdentifier else {
                throw RuntimeStream.ConfigurationError.invalid
            }
            startStream(configuration, appID: appID)
        } else {
            let directory = URL.documentsDirectory.appendingPathComponent("AppLoopRuntime", isDirectory: true)
            let bridge = try RuntimeBridge(directory: directory, runtime: self)
            self.bridge = bridge
            started = true
            bridge.start()
        }
        return true
    }

    /// Send a full state after changing observed app state on the main actor.
    /// Logs, test network counters and successful runtime mutations publish automatically.
    public func publish() {
        publish(snapshot: nil)
    }

    /// Stop the active debug transport and cancel pending connection attempts.
    public func stop() {
        bridge?.stop()
        bridge = nil
        stream?.stop()
        stream = nil
    }

    func startStream(_ configuration: RuntimeStream.Configuration, appID: String) {
        precondition(bridge == nil && stream == nil)
        let stream = RuntimeStream(configuration: configuration, appID: appID,
                                   processInstance: processInstance, tick: mainTick, runtime: self)
        self.stream = stream
        started = true
        stream.start()
    }

    private func publish(snapshot: [String: Any]?) {
        guard let stream, let generation = stream.publishingGeneration() else { return }
        if let frame = stateFrame(snapshot: snapshot) {
            stream.publish(frame, generation: generation)
        }
    }

    func stateFrame(snapshot: [String: Any]? = nil) -> Data? {
        streamSequence += 1
        return RuntimeWire.frame(["type": "state", "seq": streamSequence, "snapshot": snapshot ?? self.snapshot()])
    }

    func ping() -> UInt64 {
        mainTick += 1
        return mainTick
    }

    func handleStreamRequest(_ bytes: Data) -> Data? {
        guard let object = RuntimeWire.object(bytes), let id = RuntimeWire.lowerHex(object["id"], length: 32) else {
            return nil
        }
        let result: [String: Any]
        if Set(object.keys) == ["type", "id", "action", "params"], object["type"] as? String == "request",
           let action = object["action"] as? String, let params = object["params"] as? [String: Any] {
            if ["perform", "mock", "reset"].contains(action) {
                if mutationIDs.contains(id) {
                    return RuntimeWire.errorReply(id, code: "DUPLICATE_REQUEST")
                }
                // Keep every mutation ID for the SDK lifetime, even across socket reconnects.
                guard mutationIDs.count < 65_536 else {
                    return RuntimeWire.errorReply(id, code: "MUTATION_LIMIT")
                }
                mutationIDs.insert(id)
            }
            result = handle(action: action, params: params)
        } else {
            return RuntimeWire.errorReply(id, code: "INVALID_REQUEST")
        }
        var reply: [String: Any] = ["type": "reply", "id": id, "ok": result["ok"] as? Bool == true]
        if let snapshot = result["snapshot"] {
            reply["snapshot"] = snapshot
        } else {
            reply["error"] = ["code": (result["error"] as? [String: String])?["code"] ?? "ACTION_FAILED"]
        }
        return RuntimeWire.frame(reply) ?? RuntimeWire.errorReply(id, code: "SNAPSHOT_TOO_LARGE")
    }

    fileprivate struct Failure: Error {
        let code: String
        let message: String
        static let invalidArguments = Failure(code: "INVALID_ARGUMENTS", message: "Arguments do not match the registered operation.")
    }

    func handle(action: String, params: [String: Any]) -> [String: Any] {
        do {
            switch action {
            case "inspect":
                guard params.isEmpty else { throw Failure.invalidArguments }
            case "perform":
                try perform(params)
            case "mock":
                try configureMock(params)
            case "reset":
                guard params.isEmpty else { throw Failure.invalidArguments }
                reset?()
                for key in Array(endpoints.keys) {
                    endpoints[key]?.outcome = nil
                    endpoints[key]?.hits = 0
                    endpoints[key]?.misses = 0
                }
                sequence = 0
                logs.removeAll()
            default:
                throw Failure(code: "UNKNOWN_ACTION", message: "The runtime operation is not registered.")
            }
            let state = snapshot()
            if action != "inspect" { publish(snapshot: state) }
            return ["ok": true, "snapshot": state]
        } catch let failure as Failure {
            return ["ok": false, "error": ["code": failure.code, "message": failure.message]]
        } catch {
            return ["ok": false, "error": ["code": "ACTION_FAILED", "message": "The app could not complete the test action."]]
        }
    }

    private func perform(_ params: [String: Any]) throws {
        guard Set(params.keys).isSubset(of: ["name", "args"]), let name = params["name"] as? String else {
            throw Failure.invalidArguments
        }
        guard let action = actions[name] else {
            throw Failure(code: "UNKNOWN_ACTION", message: "The test action is not registered.")
        }
        let arguments: [String: String]
        if let raw = params["args"] {
            guard let decoded = raw as? [String: String] else { throw Failure.invalidArguments }
            arguments = decoded
        } else {
            arguments = [:]
        }
        guard Set(arguments.keys) == Set(action.arguments.keys),
              arguments.allSatisfy({ action.arguments[$0.key]?.contains($0.value) == true }) else {
            throw Failure.invalidArguments
        }
        try action.perform(arguments)
    }

    private func configureMock(_ params: [String: Any]) throws {
        guard Set(params.keys) == ["endpoint", "outcome"], let name = params["endpoint"] as? String,
              let requested = params["outcome"] as? String else { throw Failure.invalidArguments }
        guard endpoints[name] != nil else {
            throw Failure(code: "UNKNOWN_ENDPOINT", message: "The endpoint is not registered.")
        }
        let outcome = Outcome(rawValue: requested)
        guard outcome != nil || requested == "clear" else { throw Failure.invalidArguments }
        endpoints[name]?.outcome = outcome
    }

    private func snapshot() -> [String: Any] {
        let (status, alias) = login?() ?? (.unknown, nil)
        return [
            "login": ["status": status.rawValue, "alias": alias as Any? ?? NSNull()],
            "route": route?() as Any? ?? NSNull(),
            "storage": storage.compactMapValues { $0() },
            "network": endpoints.mapValues {
                ["outcome": $0.outcome?.rawValue as Any? ?? NSNull(), "hits": $0.hits, "misses": $0.misses]
            },
            "logs": logs,
            "actions": actions.keys.sorted()
        ]
    }

    private func checkRegistration(_ names: some Sequence<String>) {
        precondition(!started, "Register before starting RuntimeKit.")
        precondition(names.allSatisfy { name in
            !name.isEmpty && name.utf8.count <= 64 && name.utf8.allSatisfy {
                (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || [45, 46, 95].contains($0)
            }
        }, "Register fixed identifiers of at most 64 ASCII letters, digits, dots, underscores or hyphens.")
    }

    private func checkSymbols(in field: RuntimeField) {
        if case .symbol(let values) = field { checkRegistration(values) }
    }
}
#endif
